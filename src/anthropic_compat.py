"""Anthropic Messages-compatible façade over OpenAI-compatible providers.

This module translates requests and responses only. It never performs network
calls and never touches keys, finance or approvals; the caller supplies the
already-authorized provider exchange.

Verified surface:
- system prompt (string or text blocks)
- user/assistant messages, text and base64/URL images
- tool definitions, assistant tool_use and user tool_result
- tool_choice auto/any/tool/none
- JSON Schema via ``response_format`` (extension) and tool input schemas
- usage mapping, reasoning blocks
- streaming event translation from OpenAI SSE chunks

Not claimed: Anthropic server-side tools, prompt caching signatures, thinking
signatures, batch API, files API.
"""

from __future__ import annotations

import ipaddress
import json
import re
from urllib.parse import urlsplit
from uuid import uuid4

from src.openai_compat import (
    OpenAICompatError, build_chat_request, parse_chat_response,
)

MAX_TOKENS = 65536
_STOP_REASONS = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "refusal",
    "safety": "refusal",
}


class AnthropicCompatError(ValueError):
    pass


def _require(condition, message):
    if not condition:
        raise AnthropicCompatError(message)


def _text_blocks(content, *, where):
    _require(isinstance(content, (str, list)), "invalid " + where + " content")
    parts = []
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    _require(1 <= len(content) <= 256, "invalid " + where + " blocks")
    for block in content:
        _require(isinstance(block, dict), "invalid " + where + " block")
        kind = block.get("type")
        if kind == "text":
            _require(isinstance(block.get("text"), str), "invalid text block")
            parts.append({"type": "text", "text": block["text"]})
        elif kind in {"thinking", "redacted_thinking"}:
            continue
        else:
            raise AnthropicCompatError("unsupported " + where + " block: " + str(kind))
    return parts


def _external_image_url(value, resolver=None):
    _require(isinstance(value, str) and value.startswith("https://"),
             "invalid image url")
    _require(len(value) <= 1000000, "image url too long")
    parts = urlsplit(value)
    _require(parts.scheme == "https" and parts.hostname, "invalid image url")
    _require(not parts.username and not parts.password, "invalid image url")
    host = parts.hostname.lower().rstrip(".")
    _require(host not in {"localhost", "localhost.localdomain",
                          "metadata.google.internal"}, "image host denied")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        # The provider fetches the URL; never allow loopback, private,
        # link-local, reserved or unspecified targets (SSRF).
        _require(not (address.is_private or address.is_loopback
                      or address.is_link_local or address.is_reserved
                      or address.is_unspecified or address.is_multicast),
                 "image host denied")
    elif resolver is not None:
        # DNS-rebinding defense: resolve before sending and reject any
        # private answer. The provider may still resolve differently later;
        # callers that need pinning must use a proxy that pins the IP.
        try:
            addresses = resolver(host)
        except Exception:
            raise AnthropicCompatError("image host resolution failed") from None
        _require(isinstance(addresses, (list, tuple)) and addresses,
                 "image host resolution failed")
        for item in addresses:
            try:
                resolved = ipaddress.ip_address(str(item))
            except ValueError:
                raise AnthropicCompatError("image host resolution failed") from None
            _require(not (resolved.is_private or resolved.is_loopback
                          or resolved.is_link_local or resolved.is_reserved
                          or resolved.is_unspecified or resolved.is_multicast),
                     "image host denied")
    return value


def _image_part(block, resolver=None, allow_remote=False):
    source = block.get("source")
    _require(isinstance(source, dict), "invalid image source")
    if source.get("type") == "base64":
        _require(source.get("media_type") in {
            "image/jpeg", "image/png", "image/gif", "image/webp"},
            "unsupported image media type")
        _require(isinstance(source.get("data"), str) and source["data"],
                 "invalid image data")
        url = "data:" + source["media_type"] + ";base64," + source["data"]
    elif source.get("type") == "url":
        _require(allow_remote, "remote image URLs are disabled")
        url = _external_image_url(source.get("url"), resolver)
    else:
        raise AnthropicCompatError("unsupported image source")
    return {"type": "image_url", "image_url": {"url": url}}


def _tool_result_text(block):
    content = block.get("content")
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    _require(isinstance(content, list), "invalid tool_result content")
    parts = []
    for item in content:
        _require(isinstance(item, dict), "invalid tool_result block")
        if item.get("type") == "text":
            _require(isinstance(item.get("text"), str), "invalid tool_result text")
            parts.append(item["text"])
        elif item.get("type") == "image":
            parts.append("[image omitted from tool_result]")
        else:
            raise AnthropicCompatError("unsupported tool_result block")
    return "\n".join(parts)


def _tools(tools):
    if tools is None:
        return None
    _require(isinstance(tools, list) and 1 <= len(tools) <= 128, "invalid tools")
    result = []
    names = set()
    for tool in tools:
        _require(isinstance(tool, dict), "invalid tool")
        name = tool.get("name")
        _require(isinstance(name, str)
                 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]{0,63}", name),
                 "invalid tool name")
        _require(name not in names, "duplicate tool name")
        names.add(name)
        schema = tool.get("input_schema", {"type": "object"})
        _require(isinstance(schema, dict), "invalid tool schema")
        result.append({"type": "function", "function": {
            "name": name, "description": str(tool.get("description", ""))[:1024],
            "parameters": schema}})
    return result


def _tool_choice(value):
    if value is None:
        return "auto"
    _require(isinstance(value, dict), "invalid tool_choice")
    kind = value.get("type")
    if kind == "auto":
        return "auto"
    if kind == "any":
        return "required"
    if kind == "none":
        return "none"
    if kind == "tool":
        name = value.get("name")
        _require(isinstance(name, str) and name, "invalid tool_choice name")
        return {"type": "function", "function": {"name": name}}
    raise AnthropicCompatError("unsupported tool_choice")


def _response_format(payload):
    value = payload.get("response_format")
    if value is None:
        return None
    _require(isinstance(value, dict), "invalid response_format")
    kind = value.get("type")
    if kind == "json_object":
        return {"type": "json_object"}
    if kind == "json_schema":
        schema = value.get("json_schema")
        _require(isinstance(schema, dict) and isinstance(schema.get("schema"), dict),
                 "invalid json schema")
        item = {"name": str(schema.get("name", "output"))[:64],
                "schema": schema["schema"]}
        if schema.get("strict") is not None:
            item["strict"] = bool(schema["strict"])
        return {"type": "json_schema", "json_schema": item}
    raise AnthropicCompatError("unsupported response_format")


def _convert_messages(payload, resolver=None, allow_remote=False):
    messages = payload.get("messages")
    _require(isinstance(messages, list) and 1 <= len(messages) <= 256,
             "invalid messages")
    result = []
    system = payload.get("system")
    if system is not None:
        parts = _text_blocks(system, where="system")
        text = "\n".join(part["text"] for part in parts).strip()
        _require(text, "empty system prompt")
        result.append({"role": "system", "content": text})
    for message in messages:
        _require(isinstance(message, dict), "invalid message")
        role = message.get("role")
        _require(role in {"user", "assistant"}, "invalid message role")
        content = message.get("content")
        if isinstance(content, str):
            result.append({"role": role, "content": content})
            continue
        _require(isinstance(content, list) and 1 <= len(content) <= 256,
                 "invalid message content")
        text_parts, image_parts, tool_calls, tool_messages = [], [], [], []
        for block in content:
            _require(isinstance(block, dict), "invalid content block")
            kind = block.get("type")
            if kind == "text":
                _require(isinstance(block.get("text"), str), "invalid text block")
                text_parts.append({"type": "text", "text": block["text"]})
            elif kind == "image":
                _require(role == "user", "image in assistant message")
                image_parts.append(_image_part(block, resolver, allow_remote))
            elif kind == "tool_use":
                _require(role == "assistant", "tool_use outside assistant message")
                call_id = block.get("id")
                _require(isinstance(call_id, str) and call_id, "invalid tool_use id")
                name = block.get("name")
                _require(isinstance(name, str) and name, "invalid tool_use name")
                arguments = block.get("input", {})
                _require(isinstance(arguments, dict), "invalid tool_use input")
                tool_calls.append({"id": call_id, "type": "function",
                                   "function": {"name": name,
                                                "arguments": json.dumps(
                                                    arguments, ensure_ascii=False)}})
            elif kind == "tool_result":
                _require(role == "user", "tool_result outside user message")
                call_id = block.get("tool_use_id")
                _require(isinstance(call_id, str) and call_id, "invalid tool_result id")
                text = _tool_result_text(block)
                if block.get("is_error"):
                    text = "[tool error] " + text
                tool_messages.append({"role": "tool", "tool_call_id": call_id,
                                      "content": text})
            elif kind in {"thinking", "redacted_thinking"}:
                continue
            else:
                raise AnthropicCompatError("unsupported content block: " + str(kind))
        if tool_messages:
            result.extend(tool_messages)
        if role == "assistant":
            text = "".join(part["text"] for part in text_parts)
            if text or tool_calls:
                item = {"role": "assistant", "content": text}
                if tool_calls:
                    item["tool_calls"] = tool_calls
                result.append(item)
        else:
            parts = text_parts + image_parts
            if parts:
                if all(part["type"] == "text" for part in parts) and len(parts) == 1:
                    result.append({"role": "user", "content": parts[0]["text"]})
                else:
                    result.append({"role": "user", "content": parts})
    _require(result and any(item["role"] != "system" for item in result),
             "no conversational messages")
    return result


def to_openai_request(payload, *, resolver=None, allow_remote_images=False):
    """Translate an Anthropic Messages payload into an OpenAI chat body."""
    _require(isinstance(payload, dict), "invalid request")
    model = payload.get("model")
    _require(isinstance(model, str) and model, "model is required")
    max_tokens = payload.get("max_tokens")
    _require(type(max_tokens) is int and 1 <= max_tokens <= MAX_TOKENS,
             "max_tokens is required")
    messages = _convert_messages(payload, resolver, allow_remote_images)
    tools = _tools(payload.get("tools"))
    choice = _tool_choice(payload.get("tool_choice")) if tools else None
    response_format = _response_format(payload)
    try:
        body = build_chat_request(model, messages, max_tokens=max_tokens,
                                  tools=tools, stream=bool(payload.get("stream")),
                                  tool_choice=choice or "auto",
                                  response_format=response_format)
    except OpenAICompatError as error:
        raise AnthropicCompatError(str(error)) from None
    return json.loads(body.decode("utf-8"))


def _usage(parsed):
    counters = parsed.get("usage") or {}
    try:
        input_tokens = int(counters.get("input_tokens", counters.get("prompt_tokens", 0)))
        output_tokens = int(counters.get("output_tokens", counters.get("completion_tokens", 0)))
        cache_read = int(counters.get("cache_read", 0))
        cache_write = int(counters.get("cache_write", 0))
    except (TypeError, ValueError):
        raise AnthropicCompatError("invalid usage") from None
    for value in (input_tokens, output_tokens, cache_read, cache_write):
        _require(type(value) is int and value >= 0, "invalid usage counter")
    return {"input_tokens": input_tokens, "output_tokens": output_tokens,
            "cache_creation_input_tokens": cache_write,
            "cache_read_input_tokens": cache_read}


def from_openai_response(parsed, *, model=None, message_id=None,
                         include_thinking=True):
    """Translate parse_chat_response output into an Anthropic message."""
    _require(isinstance(parsed, dict), "invalid parsed response")
    content = []
    if include_thinking and parsed.get("reasoning"):
        content.append({"type": "thinking", "thinking": parsed["reasoning"]})
    if parsed.get("text"):
        content.append({"type": "text", "text": parsed["text"]})
    for call in parsed.get("tool_calls") or ():
        _require(isinstance(call, dict), "invalid tool call")
        content.append({"type": "tool_use", "id": call.get("id") or "call-" + uuid4().hex[:12],
                        "name": call.get("name"), "input": call.get("arguments") or {}})
    _require(content, "empty assistant content")
    stop = parsed.get("finish_reason")
    if parsed.get("tool_calls"):
        stop_reason = "tool_use"
    else:
        stop_reason = _STOP_REASONS.get(stop, "end_turn")
    return {
        "id": message_id or "msg_" + uuid4().hex,
        "type": "message",
        "role": "assistant",
        "model": model or parsed.get("model") or "",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": _usage(parsed),
    }


def response_from_bytes(body, *, model=None):
    """Convenience path for a raw OpenAI JSON reply."""
    try:
        parsed = parse_chat_response(body)
    except OpenAICompatError as error:
        raise AnthropicCompatError(str(error)) from None
    return from_openai_response(parsed, model=model)


class AnthropicFacade:
    """Minimal ``messages.create``-shaped façade.

    ``complete`` receives the translated OpenAI request body (dict) and must
    return ``parse_chat_response``-shaped data. Transport, keys, finance and
    approval stay outside this class.
    """

    def __init__(self, complete, *, resolver=None, allow_remote_images=False):
        if not callable(complete):
            raise AnthropicCompatError("complete callable required")
        if resolver is not None and not callable(resolver):
            raise AnthropicCompatError("resolver must be callable")
        self.complete = complete
        self.resolver = resolver
        self.allow_remote_images = bool(allow_remote_images)

    def create(self, payload):
        request = to_openai_request(payload, resolver=self.resolver,
                                    allow_remote_images=self.allow_remote_images)
        if payload.get("stream"):
            raise AnthropicCompatError("streaming uses translate_sse_lines")
        parsed = self.complete(request)
        return from_openai_response(parsed, model=payload.get("model"))


class AnthropicStreamTranslator:
    """Translate decoded OpenAI SSE chunks into Anthropic SSE event dicts."""

    def __init__(self, *, model="", include_thinking=True):
        self.model = model
        self.include_thinking = include_thinking
        self.started = False
        self.finished = False
        self._index = -1
        self._open = None
        self._tools = {}
        self._stop_reason = "end_turn"
        self._usage = {"input_tokens": 0, "output_tokens": 0,
                       "cache_creation_input_tokens": 0,
                       "cache_read_input_tokens": 0}

    def _start(self):
        return {"type": "message_start", "message": {
            "id": "msg_" + uuid4().hex, "type": "message", "role": "assistant",
            "model": self.model, "content": [], "stop_reason": None,
            "stop_sequence": None, "usage": dict(self._usage)}}

    def _close_block(self):
        if self._open is None:
            return []
        block = self._open
        self._open = None
        return [{"type": "content_block_stop", "index": block["index"]}]

    def feed(self, chunk):
        """Return Anthropic events for one OpenAI chunk (decoded dict)."""
        _require(isinstance(chunk, dict), "invalid stream chunk")
        _require(not self.finished, "stream already finished")
        events = []
        if not self.started:
            self.started = True
            events.append(self._start())
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            prompt = usage.get("prompt_tokens", usage.get("input_tokens", 0))
            completion = usage.get("completion_tokens", usage.get("output_tokens", 0))
            details = usage.get("prompt_tokens_details") or {}
            if type(prompt) is int and prompt >= 0:
                self._usage["input_tokens"] = prompt
            if type(completion) is int and completion >= 0:
                self._usage["output_tokens"] = completion
            cached = details.get("cached_tokens")
            if type(cached) is int and cached >= 0:
                self._usage["cache_read_input_tokens"] = cached
        choices = chunk.get("choices") or []
        if not choices:
            return events
        choice = choices[0]
        finish = choice.get("finish_reason")
        if finish:
            self._stop_reason = _STOP_REASONS.get(finish, "end_turn")
        delta = choice.get("delta") or {}
        reasoning = delta.get("reasoning_content")
        if self.include_thinking and isinstance(reasoning, str) and reasoning:
            events.extend(self._append("thinking", reasoning))
        content = delta.get("content")
        if isinstance(content, str) and content:
            events.extend(self._append("text", content))
        for item in delta.get("tool_calls") or []:
            _require(isinstance(item, dict), "invalid stream tool call")
            index = item.get("index")
            _require(type(index) is int and index >= 0, "invalid tool index")
            function = item.get("function") or {}
            name = function.get("name")
            arguments = function.get("arguments")
            if index not in self._tools:
                if not isinstance(name, str) or not name:
                    raise AnthropicCompatError("missing streamed tool name")
                events.extend(self._close_block())
                self._index += 1
                call_id = item.get("id") or "toolu_" + uuid4().hex[:16]
                self._tools[index] = {"index": self._index, "id": call_id,
                                      "name": name}
                self._open = {"type": "tool_use", "index": self._index}
                events.append({"type": "content_block_start", "index": self._index,
                               "content_block": {"type": "tool_use", "id": call_id,
                                                 "name": name, "input": {}}})
            tool = self._tools[index]
            if isinstance(arguments, str) and arguments:
                events.append({"type": "content_block_delta", "index": tool["index"],
                               "delta": {"type": "input_json_delta",
                                         "partial_json": arguments}})
        if finish:
            events.extend(self._finish())
        return events

    def _append(self, kind, text):
        events = []
        if self._open is None or self._open["type"] != kind:
            events.extend(self._close_block())
            self._index += 1
            self._open = {"type": kind, "index": self._index}
            events.append({"type": "content_block_start", "index": self._index,
                           "content_block": {"type": kind, kind: ""}})
        delta_type = "thinking_delta" if kind == "thinking" else "text_delta"
        events.append({"type": "content_block_delta", "index": self._open["index"],
                       "delta": {"type": delta_type, (kind if kind == "thinking"
                                                      else "text"): text}})
        return events

    def _finish(self):
        if self.finished:
            return []
        events = self._close_block()
        self.finished = True
        events.append({"type": "message_delta", "delta": {
            "stop_reason": self._stop_reason, "stop_sequence": None},
            "usage": dict(self._usage)})
        events.append({"type": "message_stop"})
        return events

    def close(self):
        """Terminate a stream that ended without an explicit finish reason."""
        if self.finished or not self.started:
            return []
        return self._finish()


def translate_sse_lines(lines, *, model="", include_thinking=True):
    """Translate raw OpenAI SSE lines into a list of Anthropic event dicts."""
    translator = AnthropicStreamTranslator(model=model,
                                           include_thinking=include_thinking)
    events = []
    for raw in lines:
        line = raw.strip()
        if not line or not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        try:
            chunk = json.loads(payload)
        except ValueError:
            raise AnthropicCompatError("invalid stream event") from None
        if not isinstance(chunk, dict):
            raise AnthropicCompatError("invalid stream event")
        if chunk.get("error") is not None:
            raise AnthropicCompatError("stream error event")
        events.extend(translator.feed(chunk))
    events.extend(translator.close())
    return events
