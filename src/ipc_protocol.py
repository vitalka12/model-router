
"""Strict internal IPC message protocol.

Message validation only.
Authentication and replay protection
must be enforced by the transport and controller.
"""

import base64
import binascii
import hashlib
import json
import re
from uuid import uuid4


PROTOCOL_VERSION = 1
MAX_PACKET_SIZE = 1500000
MAX_REQUEST_SIZE = 1048576
MAX_MONEY = 2**63 - 1


class ProtocolError(ValueError):
    pass


COMMAND_FIELDS = {
    "retry_after": {"request_id", "http_status", "delay_seconds"},
    "free_prepare": {"request_id", "request_base64"},
    "free_claim": {"request_id", "request_base64"},
    "free_settle": {"request_id", "actual_tokens", "actual_cost_kopecks"},
    "free_release": {"request_id"},
    "free_uncertain": {"request_id"},
    "prepare": {
        "approval_id",
        "task_id",
        "attempt_id",
        "provider_id",
        "model_id",
        "request_base64",
        "amount_kopecks",
    },
    "claim": {
        "request_id",
        "request_base64",
    },
    "settle": {
        "request_id",
        "actual_cost_kopecks",
    },
    "settle_metered": {"request_id", "tariff_version", "usage", "actual_cost_kopecks"},
    "release": {
        "request_id",
    },
    "uncertain": {
        "request_id",
    },
    "status": {
        "request_id",
    },
}


def _unique_object(pairs):
    result = {}

    for key, value in pairs:
        if key in result:
            raise ProtocolError("Duplicate field")

        result[key] = value

    return result


def _reject_constant(value):
    raise ProtocolError("Invalid numeric constant")


def validate_identifier(value):
    if not isinstance(value, str):
        raise ProtocolError("Invalid identifier")

    if not re.fullmatch(
        r"[A-Za-z0-9_.-]{1,128}", value
    ):
        raise ProtocolError("Invalid identifier")

    return value


def validate_message_id(value):
    if not isinstance(value, str):
        raise ProtocolError("Invalid message ID")

    if not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ProtocolError("Invalid message ID")

    return value


def validate_money(value, *, allow_zero=False):
    minimum = 0 if allow_zero else 1

    if type(value) is not int:
        raise ProtocolError("Invalid money type")

    if not minimum <= value <= MAX_MONEY:
        raise ProtocolError("Invalid money amount")

    return value


def decode_request(value):
    if not isinstance(value, str):
        raise ProtocolError("Invalid request")

    if not 1 <= len(value) <= 1398104:
        raise ProtocolError("Invalid request size")

    try:
        data = base64.b64decode(
            value, validate=True
        )
    except (ValueError, binascii.Error):
        raise ProtocolError(
            "Invalid request encoding"
        ) from None

    if not 1 <= len(data) <= MAX_REQUEST_SIZE:
        raise ProtocolError("Invalid request size")

    if base64.b64encode(data).decode("ascii") != value:
        raise ProtocolError("Noncanonical encoding")

    return data


def request_digest(data):
    if not isinstance(data, bytes):
        raise ProtocolError("Invalid request")

    if not 1 <= len(data) <= MAX_REQUEST_SIZE:
        raise ProtocolError("Invalid request size")

    return hashlib.sha256(data).hexdigest()


def validate_message(message):
    if type(message) is not dict:
        raise ProtocolError("Invalid message")

    required = {
        "version",
        "message_id",
        "command",
        "payload",
    }

    if set(message) != required:
        raise ProtocolError("Invalid message fields")

    if (
        type(message["version"]) is not int
        or message["version"] != PROTOCOL_VERSION
    ):
        raise ProtocolError("Unsupported version")

    validate_message_id(message["message_id"])

    command = message["command"]

    if (
        not isinstance(command, str)
        or command not in COMMAND_FIELDS
    ):
        raise ProtocolError("Unsupported command")

    payload = message["payload"]

    if type(payload) is not dict:
        raise ProtocolError("Invalid payload")

    if set(payload) != COMMAND_FIELDS[command]:
        raise ProtocolError("Invalid payload fields")

    for field, value in payload.items():
        if field == "request_base64":
            decode_request(value)

        elif field == "amount_kopecks":
            validate_money(value)

        elif field == "http_status":
            if type(value) is not int or value not in {429, 503}:
                raise ProtocolError("Unsupported cooldown status")

        elif field == "delay_seconds":
            if type(value) is not int or not 1 <= value <= 3600:
                raise ProtocolError("Invalid cooldown duration")

        elif field == "tariff_version":
            validate_money(value)

        elif field == "usage":
            if type(value) is not dict or not 1 <= len(value) <= 32:
                raise ProtocolError("Invalid usage categories")
            for category, quantity in value.items():
                if type(category) is not str or not re.fullmatch(
                    r"(?:tokens|units):[a-z][a-z0-9_]{0,47}", category
                ):
                    raise ProtocolError("Invalid usage category")
                validate_money(quantity, allow_zero=True)

        elif field in {"actual_cost_kopecks", "actual_tokens"}:
            validate_money(
                value, allow_zero=True
            )

        else:
            validate_identifier(value)

    return message


def encode_message(command, payload, *, message_id=None):
    message = {
        "version": PROTOCOL_VERSION,
        "message_id": (
            uuid4().hex
            if message_id is None
            else message_id
        ),
        "command": command,
        "payload": payload,
    }

    validate_message(message)

    try:
        packet = json.dumps(
            message,
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")

    except (ValueError, TypeError, UnicodeError):
        raise ProtocolError(
            "Message encoding failed"
        ) from None

    if not 1 <= len(packet) <= MAX_PACKET_SIZE:
        raise ProtocolError("Invalid packet size")

    return packet


def decode_message(packet):
    if type(packet) is not bytes:
        raise ProtocolError("Invalid packet type")

    if not 1 <= len(packet) <= MAX_PACKET_SIZE:
        raise ProtocolError("Invalid packet size")

    try:
        message = json.loads(
            packet.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )

        return validate_message(message)

    except ProtocolError:
        raise

    except (
        ValueError,
        TypeError,
        UnicodeError,
        RecursionError,
    ):
        raise ProtocolError(
            "Invalid packet"
        ) from None

RESPONSE_FIELDS = {
    "version",
    "message_id",
    "command",
    "ok",
    "code",
    "payload",
}

RESPONSE_CODES = {
    "ok",
    "invalid_request",
    "unauthorized",
    "controller_unavailable",
    "approval_required",
    "operation_refused",
    "operation_not_found",
    "internal_error",
}

OPERATION_STATES = {
    "reserved",
    "claimed",
    "settled",
    "released",
    "uncertain",
}


def validate_response(response):
    if type(response) is not dict:
        raise ProtocolError("Invalid response")

    if set(response) != RESPONSE_FIELDS:
        raise ProtocolError("Invalid response fields")

    if (
        type(response["version"]) is not int
        or response["version"] != PROTOCOL_VERSION
    ):
        raise ProtocolError("Unsupported version")

    validate_message_id(response["message_id"])

    command = response["command"]

    if (
        not isinstance(command, str)
        or command not in COMMAND_FIELDS
    ):
        raise ProtocolError("Invalid response command")

    if type(response["ok"]) is not bool:
        raise ProtocolError("Invalid response status")

    code = response["code"]

    if (
        not isinstance(code, str)
        or code not in RESPONSE_CODES
    ):
        raise ProtocolError("Invalid response code")

    if response["ok"] != (code == "ok"):
        raise ProtocolError("Inconsistent response")

    payload = response["payload"]

    if type(payload) is not dict:
        raise ProtocolError("Invalid response payload")

    if not response["ok"]:
        if payload:
            raise ProtocolError("Unexpected error payload")

        return response

    expected_fields = {
        "request_id",
        "state",
    }

    if command == "prepare":
        expected_fields.update({
            "provider_id",
            "reference_id",
        })

    if command in {"free_prepare", "free_claim"}:
        expected_fields.add("adapter")

    if set(payload) != expected_fields:
        raise ProtocolError("Invalid result fields")

    validate_identifier(payload["request_id"])
    if command in {"free_prepare", "free_claim"} and payload["adapter"] not in {"builtin", "openai_responses"}:
        raise ProtocolError("Invalid synthetic adapter")

    state = payload["state"]

    if (
        not isinstance(state, str)
        or state not in OPERATION_STATES
    ):
        raise ProtocolError("Invalid operation state")

    expected_states = {
        "retry_after": "uncertain",
        "free_prepare": "reserved",
        "free_claim": "claimed",
        "free_release": "released",
        "free_uncertain": "uncertain",
        "prepare": "reserved",
        "claim": "claimed",
        "settle": "settled",
        "release": "released",
        "uncertain": "uncertain",
    }

    if (
        command in expected_states
        and state != expected_states[command]
    ):
        raise ProtocolError("Unexpected operation state")

    if command in {"settle_metered", "free_settle"} and state not in {"settled", "uncertain"}:
        raise ProtocolError("Unexpected metered operation state")

    if command == "prepare":
        validate_identifier(payload["provider_id"])
        validate_message_id(payload["reference_id"])

    return response


def encode_response(
    request,
    *,
    ok,
    code,
    payload=None,
):
    validate_message(request)

    response = {
        "version": PROTOCOL_VERSION,
        "message_id": request["message_id"],
        "command": request["command"],
        "ok": ok,
        "code": code,
        "payload": {} if payload is None else payload,
    }

    validate_response(response)

    packet = json.dumps(
        response,
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")

    if not 1 <= len(packet) <= 4096:
        raise ProtocolError("Invalid response size")

    return packet


def decode_response(packet, request):
    validate_message(request)

    if type(packet) is not bytes:
        raise ProtocolError("Invalid response type")

    if not 1 <= len(packet) <= 4096:
        raise ProtocolError("Invalid response size")

    try:
        response = json.loads(
            packet.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )

        validate_response(response)

    except ProtocolError:
        raise

    except (
        ValueError,
        TypeError,
        UnicodeError,
        RecursionError,
    ):
        raise ProtocolError(
            "Invalid response"
        ) from None

    if response["message_id"] != request["message_id"]:
        raise ProtocolError("Response ID mismatch")

    if response["command"] != request["command"]:
        raise ProtocolError("Response command mismatch")

    if response["ok"]:
        payload = response["payload"]
        original = request["payload"]

        if "request_id" in original:
            if payload["request_id"] != original["request_id"]:
                raise ProtocolError("Operation mismatch")

        if request["command"] == "prepare":
            if payload["provider_id"] != original["provider_id"]:
                raise ProtocolError("Provider mismatch")

    return response
