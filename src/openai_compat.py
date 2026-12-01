"""Production OpenAI-compatible chat adapter for DeepSeek and Timeweb.

The module builds and parses the real Chat Completions contract, including
tools, tool_calls, tool results, streaming SSE, usage, cached and reasoning
tokens. Transport is injected: production uses pinned HTTPS from
src.provider_transport, tests use a local HTTP simulator with the same adapter.
"""

from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from src.provider_adapters import AdapterConfigurationError, validate_endpoint
from src.tariff import separate_inclusive_tokens


class OpenAICompatError(AdapterConfigurationError):
    pass


class ProviderAPIError(OpenAICompatError):
    def __init__(self, status, message="", retry_after=None):
        super().__init__("Provider API error")
        self.status = status
        self.message = str(message)[:300]
        self.retry_after = retry_after


class ProviderTimeout(OpenAICompatError):
    pass


class ProviderUsageError(OpenAICompatError):
    pass


class ProviderReplyError(OpenAICompatError):
    pass


class ModelCapabilityError(OpenAICompatError):
    pass


TOOL_CAPABILITIES = frozenset({"tools", "tool_calls", "function_calling"})
STREAM_CAPABILITIES = frozenset({"streaming", "stream"})
VISION_CAPABILITIES = frozenset({"vision", "image", "images"})
JSON_CAPABILITIES = frozenset({"json", "json_schema", "structured_output"})


def supports_tools(capabilities):
    return bool(set(capabilities or ()) & TOOL_CAPABILITIES)


def supports_streaming(capabilities):
    return bool(set(capabilities or ()) & STREAM_CAPABILITIES)


def supports_vision(capabilities):
    return bool(set(capabilities or ()) & VISION_CAPABILITIES)


def supports_json(capabilities):
    return bool(set(capabilities or ()) & JSON_CAPABILITIES)


def _content(value):
    """Allow a plain string or OpenAI content parts for vision-capable routes."""
    if isinstance(value, str):
        return value
    if not isinstance(value, list) or not 1 <= len(value) <= 64:
        raise OpenAICompatError("invalid message content")
    for part in value:
        if not isinstance(part, dict) or part.get("type") not in {"text", "image_url"}:
            raise OpenAICompatError("invalid content part")
        if part["type"] == "text":
            if not isinstance(part.get("text"), str) or len(part["text"]) > 100000:
                raise OpenAICompatError("invalid text part")
        else:
            image = part.get("image_url")
            if not isinstance(image, dict) or not isinstance(image.get("url"), str):
                raise OpenAICompatError("invalid image part")
            url = image["url"]
            if not (url.startswith("data:image/") or url.startswith("https://")):
                raise OpenAICompatError("invalid image url")
            if len(url) > 1000000:
                raise OpenAICompatError("image too large")
    return value


def _response_format(value):
    if value is None:
        return None
    if not isinstance(value, dict) or value.get("type") not in {
            "text", "json_object", "json_schema"}:
        raise OpenAICompatError("invalid response format")
    if value["type"] == "json_schema":
        schema = value.get("json_schema")
        if not isinstance(schema, dict) or not isinstance(schema.get("schema"), dict):
            raise OpenAICompatError("invalid json schema")
    return value


def _json_body(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _decode(body):
    if not isinstance(body, bytes) or not 1 <= len(body) <= 1048576:
        raise ProviderReplyError("invalid reply size")
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise ProviderReplyError("invalid JSON reply") from None


def _tool_schema(tool):
    if not isinstance(tool, dict) or tool.get("type") != "function":
        raise OpenAICompatError("invalid tool schema")
    function = tool.get("function")
    if not isinstance(function, dict):
        raise OpenAICompatError("invalid tool schema")
    name = function.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]{0,63}", name):
        raise OpenAICompatError("invalid tool name")
    parameters = function.get("parameters", {"type": "object"})
    if not isinstance(parameters, dict):
        raise OpenAICompatError("invalid tool parameters")
    return {"type": "function",
            "function": {"name": name,
                         "description": str(function.get("description", ""))[:1024],
                         "parameters": parameters}}


def build_chat_request(model, messages, *, max_tokens=1024, tools=None, stream=False,
                       tool_choice="auto", response_format=None):
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", model):
        raise OpenAICompatError("invalid model identifier")
    if type(max_tokens) is not int or not 1 <= max_tokens <= 65536:
        raise OpenAICompatError("invalid max tokens")
    if type(stream) is not bool:
        raise OpenAICompatError("invalid stream flag")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 512:
        raise OpenAICompatError("invalid messages")
    normalized = []
    for message in messages:
        if (not isinstance(message, dict) or message.get("role") not in
                {"system", "user", "assistant", "tool"} or "content" not in message):
            raise OpenAICompatError("invalid message")
        item = dict(message)
        item["content"] = _content(message["content"])
        normalized.append(item)
    body = {"model": model, "messages": normalized, "max_tokens": max_tokens,
            "stream": stream}
    if tools:
        if not isinstance(tools, (list, tuple)) or len(tools) > 128:
            raise OpenAICompatError("invalid tools")
        body["tools"] = [_tool_schema(tool) for tool in tools]
        body["tool_choice"] = tool_choice
    if response_format is not None:
        body["response_format"] = _response_format(response_format)
    if stream:
        body["stream_options"] = {"include_usage": True}
    return _json_body(body)


def _usage_counts(usage):
    if not isinstance(usage, dict):
        raise ProviderUsageError("usage is required")
    try:
        prompt = usage["prompt_tokens"]
        completion = usage["completion_tokens"]
        details = usage.get("prompt_tokens_details") or {}
        completion_details = usage.get("completion_tokens_details") or {}
        cache_read = details.get("cached_tokens")
        if cache_read is None:
            cache_read = usage.get("prompt_cache_hit_tokens", 0)
        cache_write = details.get("cache_write_tokens", 0)
        reasoning = completion_details.get("reasoning_tokens", 0)
        total = usage.get("total_tokens", prompt + completion)
    except (TypeError, KeyError):
        raise ProviderUsageError("usage fields are missing") from None
    for value in (prompt, completion, cache_read, cache_write, reasoning, total):
        if type(value) is not int or not 0 <= value <= 2**63 - 1:
            raise ProviderUsageError("invalid usage counter")
    if total != prompt + completion:
        raise ProviderUsageError("inconsistent usage total")
    try:
        counts = separate_inclusive_tokens(prompt, completion, cache_read=cache_read,
                                           cache_write=cache_write, reasoning=reasoning)
    except ValueError:
        raise ProviderUsageError("usage categories exceed totals") from None
    counters = {"input_tokens": prompt, "output_tokens": completion,
                "total_tokens": total, "cache_read": cache_read,
                "cache_write": cache_write, "reasoning": reasoning}
    return counts, counters


def _parse_tool_calls(message, reply):
    calls = message.get("tool_calls")
    if calls is None and message.get("function_call"):
        legacy = message["function_call"]
        calls = [{"id": "call-0", "type": "function", "function": legacy}]
    if not calls:
        return []
    if not isinstance(calls, list) or len(calls) > 32:
        raise ProviderReplyError("invalid tool calls")
    result = []
    for index, call in enumerate(calls):
        if not isinstance(call, dict) or call.get("type", "function") != "function":
            raise ProviderReplyError("invalid tool call")
        function = call.get("function")
        if not isinstance(function, dict):
            raise ProviderReplyError("invalid tool function")
        name = function.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]{0,63}", name):
            raise ProviderReplyError("invalid tool name")
        arguments = function.get("arguments", "{}")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                raise ProviderReplyError("invalid tool arguments") from None
        if not isinstance(arguments, dict):
            raise ProviderReplyError("invalid tool arguments")
        call_id = call.get("id") or f"call-{index}"
        if not isinstance(call_id, str) or len(call_id) > 128:
            raise ProviderReplyError("invalid tool call id")
        result.append({"id": call_id, "name": name, "arguments": arguments})
    return result


def parse_chat_response(body):
    data = _decode(body)
    try:
        choice = data["choices"][0]
        message = choice["message"]
    except (KeyError, IndexError, TypeError):
        raise ProviderReplyError("invalid chat reply") from None
    if not isinstance(message, dict):
        raise ProviderReplyError("invalid chat message")
    content = message.get("content")
    if content is not None and not isinstance(content, str):
        raise ProviderReplyError("invalid chat content")
    reasoning = message.get("reasoning_content") or message.get("reasoning")
    if reasoning is not None and not isinstance(reasoning, str):
        raise ProviderReplyError("invalid reasoning content")
    finish = choice.get("finish_reason")
    if finish in {"content_filter", "safety"}:
        raise ProviderReplyError("provider refused content")
    counts, counters = _usage_counts(data.get("usage"))
    tool_calls = _parse_tool_calls(message, data)
    text = content or ""
    if not text.strip() and not tool_calls:
        raise ProviderReplyError("empty reply")
    return {"text": text, "tool_calls": tool_calls, "usage": counters,
            "tokens": counts, "finish_reason": finish,
            "reasoning": reasoning or "", "model": data.get("model")}


def parse_chat_stream(body):
    if not isinstance(body, bytes) or not 1 <= len(body) <= 1048576:
        raise ProviderReplyError("invalid stream size")
    try:
        text = body.decode("utf-8")
    except UnicodeError:
        raise ProviderReplyError("invalid stream encoding") from None
    content_parts, reasoning_parts = [], []
    calls = {}
    finish = None
    usage = None
    done = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not line.startswith("data:"):
            raise ProviderReplyError("unexpected stream line")
        payload = line[5:].strip()
        if payload == "[DONE]":
            done = True
            break
        try:
            event = json.loads(payload)
        except ValueError:
            raise ProviderReplyError("invalid stream event") from None
        if not isinstance(event, dict):
            raise ProviderReplyError("invalid stream event")
        if event.get("error") is not None:
            raise ProviderReplyError("stream error event")
        if "usage" in event and event["usage"] is not None:
            usage = event["usage"]
        choices = event.get("choices") or []
        if not choices:
            continue
        choice = choices[0]
        if choice.get("finish_reason"):
            finish = choice["finish_reason"]
        delta = choice.get("delta") or {}
        if not isinstance(delta, dict):
            raise ProviderReplyError("invalid stream delta")
        if isinstance(delta.get("content"), str):
            content_parts.append(delta["content"])
        reasoning = delta.get("reasoning_content")
        if isinstance(reasoning, str):
            reasoning_parts.append(reasoning)
        for item in delta.get("tool_calls") or []:
            if not isinstance(item, dict):
                raise ProviderReplyError("invalid stream tool call")
            index = item.get("index")
            if type(index) is not int or index < 0 or index > 32:
                raise ProviderReplyError("invalid tool index")
            target = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
            if isinstance(item.get("id"), str):
                target["id"] = item["id"]
            function = item.get("function") or {}
            if not isinstance(function, dict):
                raise ProviderReplyError("invalid stream tool function")
            if isinstance(function.get("name"), str):
                target["name"] += function["name"]
            if isinstance(function.get("arguments"), str):
                target["arguments"] += function["arguments"]
    if not done or usage is None:
        raise ProviderReplyError("incomplete or unmeasured stream")
    counts, counters = _usage_counts(usage)
    tool_calls = []
    for index in sorted(calls):
        item = calls[index]
        if not item["name"]:
            raise ProviderReplyError("missing stream tool name")
        try:
            arguments = json.loads(item["arguments"] or "{}")
        except ValueError:
            raise ProviderReplyError("invalid stream tool arguments") from None
        if not isinstance(arguments, dict):
            raise ProviderReplyError("invalid stream tool arguments")
        tool_calls.append({"id": item["id"] or f"call-{index}",
                           "name": item["name"], "arguments": arguments})
    text_value = "".join(content_parts)
    if finish in {"content_filter", "safety"}:
        raise ProviderReplyError("provider refused content")
    if not text_value.strip() and not tool_calls:
        raise ProviderReplyError("empty streamed reply")
    return {"text": text_value, "tool_calls": tool_calls, "usage": counters,
            "tokens": counts, "finish_reason": finish,
            "reasoning": "".join(reasoning_parts), "model": None}


class OpenAIChatClient:
    def __init__(self, api_model_id, base_url, api_key, exchange, *, capabilities=(),
                 max_tokens=1024, timeout=30):
        validate_endpoint("openai_compatible", base_url)
        if not isinstance(api_key, str) or not 1 <= len(api_key) <= 8192:
            raise OpenAICompatError("invalid api key")
        if not callable(exchange):
            raise OpenAICompatError("exchange must be callable")
        if type(max_tokens) is not int or not 1 <= max_tokens <= 65536:
            raise OpenAICompatError("invalid max tokens")
        if type(timeout) not in (int, float) or not 0 < timeout <= 30:
            raise OpenAICompatError("invalid timeout")
        self.api_model_id = api_model_id
        self.base_url = base_url
        self._api_key = api_key
        self.exchange = exchange
        self.capabilities = frozenset(capabilities)
        self.max_tokens = max_tokens
        self.timeout = timeout

    def _path(self):
        base = urlsplit(self.base_url).path.rstrip("/")
        return base + "/chat/completions"

    def complete(self, messages, *, tools=None, stream=None, tool_choice="auto",
                 max_tokens=None, response_format=None):
        if tools and not supports_tools(self.capabilities):
            raise ModelCapabilityError("model does not support tools")
        streaming = supports_streaming(self.capabilities) if stream is None else bool(stream)
        if streaming and not supports_streaming(self.capabilities):
            raise ModelCapabilityError("model does not support streaming")
        body = build_chat_request(
            self.api_model_id, messages,
            max_tokens=max_tokens or self.max_tokens, tools=tools,
            stream=streaming, tool_choice=tool_choice,
            response_format=response_format,
        )
        headers = {"Authorization": "Bearer " + self._api_key,
                   "Content-Type": "application/json",
                   "Accept": "text/event-stream" if streaming else "application/json"}
        try:
            status, response_headers, reply = self.exchange(self._path(), body, headers,
                                                             streaming, self.timeout)
        except TimeoutError:
            raise ProviderTimeout("provider timeout") from None
        if status != 200:
            retry_after = None
            if isinstance(response_headers, dict):
                value = response_headers.get("retry-after")
                if isinstance(value, str) and value.isdigit():
                    retry_after = min(3600, int(value))
            message = ""
            try:
                error = json.loads(reply.decode("utf-8")) if reply else {}
                message = str(error.get("error", {}).get("message", ""))[:300]
            except Exception:
                message = ""
            raise ProviderAPIError(status, message, retry_after)
        if streaming:
            return parse_chat_stream(reply)
        return parse_chat_response(reply)
