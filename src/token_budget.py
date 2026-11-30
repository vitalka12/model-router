"""Conservative, integer-only token budgeting for text-only offline adapters.

No tokenizer is assumed. For UTF-8 text the number of tokens cannot exceed the
number of bytes, so byte length plus an explicit framing allowance is a safe
upper bound. Values are planning bounds only: this module never authorizes a
request, tariff change or paid execution.
"""

from __future__ import annotations

import json

MAX_TEXT_BYTES = 65536
MAX_OUTPUT_TOKENS = 16384
MAX_COUNT = 2**63 - 1
DEFAULT_FRAMING_TOKENS = 32

PROTOCOL_FRAMING = {
    "openai_compatible": DEFAULT_FRAMING_TOKENS,
    "openai_responses": DEFAULT_FRAMING_TOKENS,
    "anthropic_messages": DEFAULT_FRAMING_TOKENS,
    "google_gemini": DEFAULT_FRAMING_TOKENS,
    "ollama": DEFAULT_FRAMING_TOKENS,
}

CATEGORIES = ("input", "output", "cache_read", "cache_write", "reasoning")


class TokenBudgetError(ValueError):
    pass


def _count(value, name, *, maximum=MAX_COUNT):
    if type(value) is not int or not 0 <= value <= maximum:
        raise TokenBudgetError("invalid " + name)
    return value


def _text_size(text):
    if not isinstance(text, str):
        raise TokenBudgetError("text required")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise TokenBudgetError("invalid text encoding") from error
    if not 1 <= size <= MAX_TEXT_BYTES:
        raise TokenBudgetError("invalid text size")
    return size


def encode_packet(packet):
    """Encode a packet exactly as the handoff and synthetic paths do."""
    if not isinstance(packet, dict):
        raise TokenBudgetError("packet required")
    try:
        data = json.dumps(packet, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as error:
        raise TokenBudgetError("invalid packet") from error
    if not 1 <= len(data) <= MAX_TEXT_BYTES:
        raise TokenBudgetError("invalid packet size")
    return data


def estimate_text_upper_bound(text, *, framing_tokens=DEFAULT_FRAMING_TOKENS):
    """Return bytes + framing as a conservative upper bound on input tokens."""
    size = _text_size(text)
    framing = _count(framing_tokens, "framing tokens")
    bound = size + framing
    if bound > MAX_COUNT:
        raise TokenBudgetError("input bound overflow")
    return bound


def estimate_input_upper_bound(protocol, text, *, framing_tokens=None):
    if protocol not in PROTOCOL_FRAMING:
        raise TokenBudgetError("unsupported protocol")
    framing = PROTOCOL_FRAMING[protocol] if framing_tokens is None else framing_tokens
    return estimate_text_upper_bound(text, framing_tokens=framing)


def estimate_packet_upper_bound(packet, *, framing_tokens=DEFAULT_FRAMING_TOKENS, reserve_tokens=0):
    """Bound a serialized packet, including an explicit planning reserve."""
    size = len(encode_packet(packet))
    framing = _count(framing_tokens, "framing tokens")
    reserve = _count(reserve_tokens, "reserve tokens")
    bound = size + framing + reserve
    if bound > MAX_COUNT:
        raise TokenBudgetError("packet bound overflow")
    return bound


def disjoint_bounds(text, max_output_tokens, *, cache_read=0, cache_write=0, reasoning=0,
                    framing_tokens=DEFAULT_FRAMING_TOKENS):
    """Return disjoint conservative bounds for the five billing categories.

    input  = ordinary input + cache_read + cache_write
    output = ordinary output + reasoning
    """
    if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= MAX_OUTPUT_TOKENS:
        raise TokenBudgetError("invalid output limit")
    cache_read = _count(cache_read, "cache_read")
    cache_write = _count(cache_write, "cache_write")
    reasoning = _count(reasoning, "reasoning")
    input_total = estimate_text_upper_bound(text, framing_tokens=framing_tokens)
    if cache_read + cache_write > input_total:
        raise TokenBudgetError("cache exceeds input bound")
    if reasoning > max_output_tokens:
        raise TokenBudgetError("reasoning exceeds output bound")
    return {
        "input": input_total - cache_read - cache_write,
        "output": max_output_tokens - reasoning,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "reasoning": reasoning,
    }


def total_tokens(bounds):
    if not isinstance(bounds, dict) or set(bounds) != set(CATEGORIES):
        raise TokenBudgetError("invalid token bounds")
    total = 0
    for name in CATEGORIES:
        total += _count(bounds[name], name)
    if total > MAX_COUNT:
        raise TokenBudgetError("token total overflow")
    return total


def fits_context(bounds, context_window_tokens):
    _count(context_window_tokens, "context window")
    return total_tokens(bounds) <= context_window_tokens


def reduce_text(text, limit_bytes, *, required=()):
    """Trim only trailing characters; required substrings always survive.

    Returns the reduced text, original/reduced byte counts, saved bytes and a
    truncation flag. Required data that cannot fit raises instead of being cut.
    """
    if not isinstance(text, str):
        raise TokenBudgetError("text required")
    try:
        original = len(text.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise TokenBudgetError("invalid text encoding") from error
    _count(limit_bytes, "byte limit")
    if isinstance(required, (str, bytes)) or not isinstance(required, (tuple, list)):
        raise TokenBudgetError("invalid required text list")
    required = tuple(required)
    for item in required:
        if not isinstance(item, str) or not item or item not in text:
            raise TokenBudgetError("required text missing")
    if original <= limit_bytes:
        return {"text": text, "original_bytes": original, "reduced_bytes": original,
                "saved_bytes": 0, "truncated": False}
    end = max((text.index(item) + len(item) for item in required), default=0)
    if len(text[:end].encode("utf-8")) > limit_bytes:
        raise TokenBudgetError("required data exceeds limit")
    while end < len(text):
        if len(text[:end + 1].encode("utf-8")) > limit_bytes:
            break
        end += 1
    reduced = text[:end]
    reduced_bytes = len(reduced.encode("utf-8"))
    return {"text": reduced, "original_bytes": original, "reduced_bytes": reduced_bytes,
            "saved_bytes": original - reduced_bytes, "truncated": True}


def measure_savings(original_text, reduced_text):
    """Verifiable synthetic savings in bytes and integer parts-per-million."""
    if not isinstance(original_text, str) or not isinstance(reduced_text, str):
        raise TokenBudgetError("text required")
    try:
        original = len(original_text.encode("utf-8"))
        reduced = len(reduced_text.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise TokenBudgetError("invalid text encoding") from error
    if reduced > original:
        raise TokenBudgetError("reduction increased size")
    saved = original - reduced
    return {"original_bytes": original, "reduced_bytes": reduced,
            "saved_bytes": saved, "saved_ppm": saved * 1000000 // original if original else 0}
