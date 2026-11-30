
"""Strict form validation for catalog mutations."""

import re

from urllib.parse import parse_qsl

from panel.catalog_management import CatalogValidationError


MAX_FORM_BYTES = 4096
MAX_SQLITE_INTEGER = 2**63 - 1

PROVIDER_FIELDS = frozenset({
    "csrf_token",
    "provider_id",
    "name",
    "protocol",
    "base_url",
    "priority",
    "allow_local",
})

PROVIDER_EDIT_FIELDS = PROVIDER_FIELDS | frozenset({
    "timeout_seconds",
    "daily_limit_rub",
    "individual_limit_rub",
    "catalog_revision",
})


class FormSizeError(ValueError):
    pass


async def read_catalog_form(request, fields, max_bytes=MAX_FORM_BYTES, optional=()):
    if type(max_bytes) is not int or not 0 < max_bytes <= 65536:
        raise ValueError("Invalid form limit")

    body = bytearray()

    async for chunk in request.stream():
        if len(body) + len(chunk) > max_bytes:
            raise FormSizeError("Request too large")

        body.extend(chunk)

    try:
        raw = body.decode("ascii")

        if re.search(r"%(?![0-9a-fA-F]{2})", raw):
            raise ValueError("Invalid encoding")

        pairs = parse_qsl(
            raw,
            keep_blank_values=True,
            strict_parsing=True,
            encoding="utf-8",
            errors="strict",
            max_num_fields=len(fields),
        )

    except (UnicodeError, ValueError):
        raise CatalogValidationError(
            "Invalid form"
        ) from None

    result = {}

    for key, value in pairs:
        if key not in fields:
            raise CatalogValidationError(
                "Unexpected field"
            )

        if key in result:
            raise CatalogValidationError(
                "Duplicate field"
            )

        result[key] = value

    optional = set(optional)
    if not optional <= set(fields):
        raise CatalogValidationError("Invalid optional fields")
    required = set(fields) - {"allow_local"} - optional

    if not required.issubset(result):
        raise CatalogValidationError(
            "Missing required field"
        )

    return result


async def read_provider_form(request):
    return await read_catalog_form(
        request,
        PROVIDER_FIELDS,
    )


async def read_provider_edit_form(request):
    return await read_catalog_form(
        request,
        PROVIDER_EDIT_FIELDS,
    )


def parse_integer(value, minimum, maximum):
    if not isinstance(value, str):
        raise CatalogValidationError(
            "Invalid integer"
        )

    if not re.fullmatch(r"[0-9]{1,19}", value):
        raise CatalogValidationError(
            "Invalid integer"
        )

    number = int(value)

    if not minimum <= number <= maximum:
        raise CatalogValidationError(
            "Integer outside allowed range"
        )

    return number


def parse_money_kopecks(value):
    if not isinstance(value, str):
        raise CatalogValidationError(
            "Invalid monetary amount"
        )

    if not re.fullmatch(
        r"[0-9]{1,17}(?:[.,][0-9]{1,2})?",
        value,
    ):
        raise CatalogValidationError(
            "Invalid monetary amount"
        )

    normalized = value.replace(",", ".")
    whole, separator, fraction = normalized.partition(".")

    kopecks = int(whole) * 100

    if separator:
        kopecks += int(fraction.ljust(2, "0"))

    if kopecks > MAX_SQLITE_INTEGER:
        raise CatalogValidationError(
            "Monetary amount exceeds allowed range"
        )

    return kopecks


def provider_arguments(form):
    priority = form["priority"]

    if not re.fullmatch(r"[0-9]{1,7}", priority):
        raise CatalogValidationError(
            "Invalid priority"
        )

    allow_local = form.get("allow_local", "0")

    if allow_local not in ("0", "1"):
        raise CatalogValidationError(
            "Invalid local access flag"
        )

    return {
        "provider_id": form["provider_id"],
        "name": form["name"],
        "protocol": form["protocol"],
        "base_url": form["base_url"] or None,
        "priority": int(priority),
        "allow_local": allow_local == "1",
    }


def provider_edit_arguments(form):
    arguments = provider_arguments(form)

    timeout = parse_integer(
        form["timeout_seconds"],
        1,
        600,
    )

    revision = parse_integer(
        form["catalog_revision"],
        0,
        MAX_SQLITE_INTEGER,
    )

    daily_limit = parse_money_kopecks(
        form["daily_limit_rub"]
    )

    individual_limit = parse_money_kopecks(
        form["individual_limit_rub"]
    )

    if individual_limit > daily_limit:
        raise CatalogValidationError(
            "Request limit exceeds daily limit"
        )

    arguments.update({
        "timeout_seconds": timeout,
        "daily_limit_kopecks": daily_limit,
        "individual_limit_kopecks": individual_limit,
        "expected_revision": revision,
    })

    return arguments
PROVIDER_TRANSITION_FIELDS = frozenset({
    "csrf_token",
    "provider_id",
    "action",
    "catalog_revision",
})


async def read_provider_transition_form(request):
    return await read_catalog_form(
        request,
        PROVIDER_TRANSITION_FIELDS,
    )


def provider_transition_arguments(form):
    action = form["action"]

    if action not in (
        "verify",
        "activate",
        "disable",
        "archive",
        "restore",
    ):
        raise CatalogValidationError(
            "Invalid provider action"
        )

    revision = parse_integer(
        form["catalog_revision"],
        0,
        MAX_SQLITE_INTEGER,
    )

    return {
        "provider_id": form["provider_id"],
        "action": action,
        "expected_revision": revision,
    }