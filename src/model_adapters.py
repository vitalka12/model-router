"""Text-only protocol shapes for offline provider fixtures."""

import json
import re
from urllib.parse import urlsplit

from src.tariff import separate_inclusive_tokens
from src.provider_adapters import AdapterConfigurationError, validate_endpoint


def build_text_request(protocol, endpoint, model, text, max_output_tokens, *, allow_local=False, stream=False):
    if type(stream) is not bool or (stream and protocol != "openai_responses"):
        raise AdapterConfigurationError("Streaming protocol unavailable")
    endpoint_protocol = "openai_compatible" if protocol == "openai_responses" else protocol
    validate_endpoint(endpoint_protocol, endpoint, allow_local=allow_local)
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", model):
        raise AdapterConfigurationError("Invalid model identifier")
    if not isinstance(text, str) or not 1 <= len(text) <= 65536:
        raise AdapterConfigurationError("Invalid model input")
    try:
        text_size = len(text.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise AdapterConfigurationError("Invalid model input") from error
    if text_size > 65536:
        raise AdapterConfigurationError("Invalid model input")
    if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= 16384:
        raise AdapterConfigurationError("Invalid output limit")
    message = {"role": "user", "content": text}
    if protocol == "openai_compatible":
        suffix = "/chat/completions"
        body = {"model": model, "messages": [message], "max_completion_tokens": max_output_tokens, "stream": False}
    elif protocol == "openai_responses":
        if max_output_tokens < 16:
            raise AdapterConfigurationError("Invalid Responses output limit")
        suffix = "/responses"
        body = {"model": model, "input": text, "max_output_tokens": max_output_tokens,
                "stream": stream, "store": False}
    elif protocol == "anthropic_messages":
        suffix = "/messages"
        body = {"model": model, "messages": [message], "max_tokens": max_output_tokens, "stream": False}
    elif protocol == "google_gemini":
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", model):
            raise AdapterConfigurationError("Invalid Gemini model identifier")
        suffix = f"/models/{model}:generateContent"
        body = {"contents": [{"role": "user", "parts": [{"text": text}]}],
                "generationConfig": {"maxOutputTokens": max_output_tokens}}
    elif protocol == "ollama":
        suffix = "/chat"
        body = {"model": model, "messages": [message], "options": {"num_predict": max_output_tokens}, "stream": False}
    else:
        raise AdapterConfigurationError("Protocol has no HTTP model adapter")
    base_path = urlsplit(endpoint).path.rstrip("/")
    if base_path and (not re.fullmatch(r"(?:/[A-Za-z0-9_.-]+)+", base_path)
                      or any(part in {".", ".."} for part in base_path.split("/"))):
        raise AdapterConfigurationError("Noncanonical provider base path")
    return {
        "method": "POST", "path": base_path + suffix,
        "body": json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
    }


def _unique_reply_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON reply field")
        result[key] = value
    return result


def _decode_reply(body):
    if not isinstance(body, bytes) or not 1 <= len(body) <= 1048576:
        raise AdapterConfigurationError("Invalid provider reply size")
    return json.loads(body.decode("utf-8"), object_pairs_hook=_unique_reply_object,
                      parse_constant=_reject_reply_constant)


def _reject_reply_constant(value):
    raise ValueError("Nonfinite provider value")


def parse_text_reply(protocol, body):
    try:
        data = _decode_reply(body)
        if protocol == "openai_compatible":
            chunks = [data["choices"][0]["message"]["content"]]
        elif protocol == "openai_responses":
            if data["status"] != "completed":
                raise ValueError("Incomplete response")
            chunks = []
            for item in data["output"]:
                if item["type"] != "message":
                    continue
                if item["status"] != "completed" or item["role"] != "assistant":
                    raise ValueError("Unexpected response message")
                for block in item["content"]:
                    if block["type"] != "output_text":
                        raise ValueError("Unexpected response content")
                    chunks.append(block["text"])
        elif protocol == "anthropic_messages":
            chunks = [block["text"] for block in data["content"] if block["type"] == "text"]
        elif protocol == "google_gemini":
            chunks = [part["text"] for part in data["candidates"][0]["content"]["parts"] if "text" in part]
        elif protocol == "ollama" and data["done"] is True:
            chunks = [data["message"]["content"]]
        else:
            raise ValueError("Unexpected reply")
        if not chunks or any(not isinstance(item, str) for item in chunks):
            raise ValueError("Missing reply text")
        text = "".join(chunks)
        text.encode("utf-8")
    except (ValueError, TypeError, KeyError, IndexError, RecursionError) as error:
        raise AdapterConfigurationError("Invalid provider reply") from error
    if not text.strip():
        raise AdapterConfigurationError("Missing reply text")
    return {"text": text, "trust": "untrusted"}


def responses_usage(body):
    """Return disjoint billing counters only for a complete, measured response."""
    try:
        data = _decode_reply(body)
        if type(data) is not dict or data["status"] != "completed" or data.get("error") is not None:
            raise ValueError("Response not complete")
        usage = data["usage"]
        input_tokens, output_tokens = usage["input_tokens"], usage["output_tokens"]
        total = usage["total_tokens"]
        details = usage["input_tokens_details"]
        counts = separate_inclusive_tokens(
            input_tokens, output_tokens, cache_read=details["cached_tokens"],
            cache_write=details["cache_write_tokens"],
            reasoning=usage["output_tokens_details"]["reasoning_tokens"],
        )
        if type(total) is not int or not 0 <= total <= 2**63 - 1 or total != input_tokens + output_tokens:
            raise ValueError("Inconsistent response token totals")
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        raise AdapterConfigurationError("Unconfirmed Responses usage") from error
    return {"tokens:" + name: value for name, value in counts.items()}


def validate_responses_request(body, endpoint, api_model_id):
    """Require the exact canonical shape constructed by the registered adapter."""
    try:
        request = _decode_reply(body)
        canonical = build_text_request(
            "openai_responses", endpoint, api_model_id, request["input"], request["max_output_tokens"],
            stream=request["stream"],
        )
        if body != canonical["body"]:
            raise ValueError("Noncanonical Responses request")
        return request
    except (ValueError, TypeError, KeyError, RecursionError) as error:
        raise AdapterConfigurationError("Invalid Responses request for configured model") from error


def synthetic_responses_reply(body):
    """Produce a local Responses protocol fixture without a network call."""
    request = _decode_reply(body)
    input_tokens = len(request["input"].encode("utf-8"))
    reply = {
        "status": "completed",
        "output": [{"type": "message", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": "Synthetic response"}]}],
        "usage": {"input_tokens": input_tokens, "output_tokens": 2, "total_tokens": input_tokens + 2,
                  "input_tokens_details": {"cached_tokens": min(1, input_tokens), "cache_write_tokens": 0},
                  "output_tokens_details": {"reasoning_tokens": 1}},
    }
    return json.dumps(reply, separators=(",", ":")).encode("utf-8")
