"""Priority-based context packing with integrity and required-data checks.

Planning only: this module never authorizes a request or changes finance state.
Every packed item keeps a SHA-256 digest; supplied digests must match the text.
"""

from __future__ import annotations

from hashlib import sha256
import json
import re

from src import token_budget

KINDS = frozenset({"goal", "constraint", "decision", "error", "artifact", "history", "optional"})
DEFAULT_REQUIRED = ("goal",)
MAX_ITEMS = 128
MAX_ITEM_BYTES = 4096
_ALLOWED = frozenset({"kind", "priority", "text", "sha256"})


class ContextError(ValueError):
    pass


class ContextOverflowError(ContextError):
    pass


class IncompleteContextError(ContextError):
    pass


class ContextIntegrityError(ContextError):
    pass


def _prepare(item, index):
    if not isinstance(item, dict) or not set(item) <= _ALLOWED:
        raise ContextError("invalid context item")
    kind = item.get("kind")
    if kind not in KINDS:
        raise ContextError("invalid context kind")
    priority = item.get("priority", 0)
    if type(priority) is not int or not 0 <= priority <= 3:
        raise ContextError("invalid context priority")
    text = item.get("text")
    if not isinstance(text, str) or not text.strip() or not " ".join(text.split()):
        raise ContextError("invalid context text")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ContextError("invalid context encoding") from error
    if size > MAX_ITEM_BYTES:
        raise ContextError("context item too large")
    digest = sha256(text.encode("utf-8")).hexdigest()
    supplied = item.get("sha256")
    if supplied is not None:
        if not isinstance(supplied, str) or not re.fullmatch(r"[0-9a-f]{64}", supplied):
            raise ContextIntegrityError("invalid context digest")
        if supplied != digest:
            raise ContextIntegrityError("context substitution")
    return {"kind": kind, "priority": priority, "text": text, "sha256": digest, "_index": index}


def _normalized(text):
    return " ".join(text.split()).casefold()


def _encode(items):
    return json.dumps({"items": items}, ensure_ascii=False, separators=(",", ":"))


def _public(item):
    return {"kind": item["kind"], "priority": item["priority"],
            "text": item["text"], "sha256": item["sha256"]}


def _bound(items, framing_tokens):
    return token_budget.estimate_text_upper_bound(
        _encode([_public(item) for item in items]), framing_tokens=framing_tokens,
    )


def pack(items, *, max_tokens, required_kinds=DEFAULT_REQUIRED,
         protocol="openai_compatible", framing_tokens=None):
    """Select context items by priority without losing required kinds.

    Items with a supplied digest are rejected on substitution. Duplicate
    normalized texts are kept once. Required kinds that do not fit raise.
    """
    if type(max_tokens) is not int or not 1 <= max_tokens <= token_budget.MAX_COUNT:
        raise ContextError("invalid token limit")
    if protocol not in token_budget.PROTOCOL_FRAMING:
        raise ContextError("unsupported protocol")
    if isinstance(required_kinds, (str, bytes)) or not isinstance(required_kinds, (tuple, list)):
        raise ContextError("invalid required kinds")
    required_kinds = tuple(required_kinds)
    if any(kind not in KINDS for kind in required_kinds):
        raise ContextError("invalid required kind")
    if not isinstance(items, (tuple, list)) or len(items) > MAX_ITEMS:
        raise ContextError("invalid context items")
    framing = token_budget.PROTOCOL_FRAMING[protocol] if framing_tokens is None else framing_tokens

    prepared_all = []
    prepared = []
    seen = set()
    for index, item in enumerate(items):
        candidate = _prepare(item, index)
        prepared_all.append(candidate)
        key = _normalized(candidate["text"])
        if key in seen:
            continue
        seen.add(key)
        prepared.append(candidate)

    present = {item["kind"] for item in prepared}
    if not set(required_kinds) <= present:
        raise IncompleteContextError("required context missing")

    ordered = sorted(prepared, key=lambda item: (
        item["kind"] not in required_kinds, -item["priority"], item["_index"],
    ))
    original_bound = _bound(prepared_all, framing)
    selected = []
    omitted = []
    for item in ordered:
        proposal = selected + [item]
        if _bound(proposal, framing) <= max_tokens:
            selected.append(item)
            continue
        if item["kind"] in required_kinds:
            raise ContextOverflowError("required context exceeds limit")
        omitted.append({"kind": item["kind"], "priority": item["priority"],
                        "sha256": item["sha256"], "reason": "token_limit"})

    clean = [{"kind": item["kind"], "priority": item["priority"],
              "text": item["text"], "sha256": item["sha256"]} for item in selected]
    packed = _encode(clean)
    packed_bound = token_budget.estimate_text_upper_bound(packed, framing_tokens=framing)
    return {
        "items": clean,
        "omitted": omitted,
        "truncated": bool(omitted),
        "required_preserved": True,
        "original_upper_bound": original_bound,
        "packed_upper_bound": packed_bound,
        "saved_tokens": original_bound - packed_bound,
        "digest": sha256(packed.encode("utf-8")).hexdigest(),
        "execution_allowed": False,
        "paid_requests_allowed": False,
    }
