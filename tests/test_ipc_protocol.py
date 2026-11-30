
import base64
import hashlib
import json
import unittest

from src.ipc_protocol import (
    PROTOCOL_VERSION,
    MAX_PACKET_SIZE,
    MAX_REQUEST_SIZE,
    MAX_MONEY,
    ProtocolError,
    encode_message,
    decode_message,
    decode_request,
    request_digest,
)


class IPCProtocolTests(unittest.TestCase):

    def setUp(self):
        self.request = b"synthetic test request"

        self.encoded = base64.b64encode(
            self.request
        ).decode("ascii")

        self.prepare = {
            "approval_id": "approval-1",
            "task_id": "task-1",
            "attempt_id": "attempt-1",
            "provider_id": "provider-1",
            "model_id": "model-1",
            "request_base64": self.encoded,
            "amount_kopecks": 1000,
        }

    def message(self):
        return {
            "version": PROTOCOL_VERSION,
            "message_id": "a" * 32,
            "command": "prepare",
            "payload": dict(self.prepare),
        }

    def raw(self, message):
        return json.dumps(message).encode("utf-8")

    def check_command(self, command, payload):
        packet = encode_message(command, payload)
        result = decode_message(packet)

        self.assertEqual(result["command"], command)
        self.assertEqual(result["payload"], payload)
        self.assertEqual(
            result["version"], PROTOCOL_VERSION
        )

    def test_01_prepare(self):
        self.check_command("prepare", self.prepare)

    def test_02_claim(self):
        self.check_command("claim", {
            "request_id": "request-1",
            "request_base64": self.encoded,
        })

    def test_03_settle(self):
        self.check_command("settle", {
            "request_id": "request-1",
            "actual_cost_kopecks": 500,
        })

    def test_04_release(self):
        self.check_command("release", {
            "request_id": "request-1",
        })

    def test_05_uncertain(self):
        self.check_command("uncertain", {
            "request_id": "request-1",
        })

    def test_06_status(self):
        self.check_command("status", {
            "request_id": "request-1",
        })

    def test_07_wrong_version(self):
        message = self.message()
        message["version"] = 999

        with self.assertRaises(ProtocolError):
            decode_message(self.raw(message))

    def test_08_boolean_version(self):
        message = self.message()
        message["version"] = True

        with self.assertRaises(ProtocolError):
            decode_message(self.raw(message))

    def test_09_string_version(self):
        message = self.message()
        message["version"] = "1"

        with self.assertRaises(ProtocolError):
            decode_message(self.raw(message))

    def test_10_unique_message_ids(self):
        first = decode_message(
            encode_message("prepare", self.prepare)
        )
        second = decode_message(
            encode_message("prepare", self.prepare)
        )

        self.assertNotEqual(
            first["message_id"],
            second["message_id"],
        )

    def test_11_invalid_message_id(self):
        for value in ("", "A" * 32, "a" * 31, None):
            with self.subTest(value=value):
                message = self.message()
                message["message_id"] = value

                with self.assertRaises(ProtocolError):
                    decode_message(self.raw(message))

    def test_12_invalid_identifiers(self):
        for value in ("", "../task", None, "x" * 129):
            with self.subTest(value=value):
                payload = dict(self.prepare)
                payload["task_id"] = value

                with self.assertRaises(ProtocolError):
                    encode_message("prepare", payload)

    def test_13_explicit_message_id(self):
        packet = encode_message(
            "prepare",
            self.prepare,
            message_id="b" * 32,
        )

        self.assertEqual(
            decode_message(packet)["message_id"],
            "b" * 32,
        )

    def test_14_negative_money(self):
        payload = dict(self.prepare)
        payload["amount_kopecks"] = -1

        with self.assertRaises(ProtocolError):
            encode_message("prepare", payload)

    def test_15_zero_reservation(self):
        payload = dict(self.prepare)
        payload["amount_kopecks"] = 0

        with self.assertRaises(ProtocolError):
            encode_message("prepare", payload)

    def test_16_zero_actual_cost(self):
        self.check_command("settle", {
            "request_id": "request-1",
            "actual_cost_kopecks": 0,
        })

    def test_17_invalid_money_types(self):
        for value in (True, False, 1.5, "100", None):
            with self.subTest(value=value):
                payload = dict(self.prepare)
                payload["amount_kopecks"] = value

                with self.assertRaises(ProtocolError):
                    encode_message("prepare", payload)

    def test_18_money_overflow(self):
        payload = dict(self.prepare)
        payload["amount_kopecks"] = MAX_MONEY + 1

        with self.assertRaises(ProtocolError):
            encode_message("prepare", payload)

        payload["amount_kopecks"] = MAX_MONEY
        self.check_command("prepare", payload)

    def test_19_base64_roundtrip(self):
        self.assertEqual(
            decode_request(self.encoded),
            self.request,
        )

    def test_20_invalid_base64(self):
        for value in ("!!!!", "a", "", None):
            with self.subTest(value=value):
                with self.assertRaises(ProtocolError):
                    decode_request(value)

    def test_21_noncanonical_base64(self):
        with self.assertRaises(ProtocolError):
            decode_request("Zh==")

    def test_22_request_size_limit(self):
        valid = base64.b64encode(
            b"x" * MAX_REQUEST_SIZE
        ).decode("ascii")

        self.assertEqual(
            len(decode_request(valid)),
            MAX_REQUEST_SIZE,
        )

        invalid = base64.b64encode(
            b"x" * (MAX_REQUEST_SIZE + 1)
        ).decode("ascii")

        with self.assertRaises(ProtocolError):
            decode_request(invalid)

    def test_23_packet_size_limit(self):
        with self.assertRaises(ProtocolError):
            decode_message(
                b"x" * (MAX_PACKET_SIZE + 1)
            )

    def test_24_invalid_packet_encoding(self):
        for packet in (b"", b"\xff", b"{", "text", None):
            with self.subTest(packet=packet):
                with self.assertRaises(ProtocolError):
                    decode_message(packet)

    def test_25_duplicate_json_fields(self):
        packet = (
            b'{"version":1,"version":1,'
            b'"message_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
            b'"command":"status",'
            b'"payload":{"request_id":"request-1"}}'
        )

        with self.assertRaises(ProtocolError):
            decode_message(packet)

    def test_26_unknown_command(self):
        message = self.message()
        message["command"] = "execute"

        with self.assertRaises(ProtocolError):
            decode_message(self.raw(message))

    def test_27_extra_message_field(self):
        message = self.message()
        message["role"] = "owner"

        with self.assertRaises(ProtocolError):
            decode_message(self.raw(message))

    def test_28_extra_payload_field(self):
        payload = dict(self.prepare)
        payload["api_key"] = "synthetic-secret"

        with self.assertRaises(ProtocolError):
            encode_message("prepare", payload)

    def test_29_missing_payload_field(self):
        payload = dict(self.prepare)
        del payload["approval_id"]

        with self.assertRaises(ProtocolError):
            encode_message("prepare", payload)

    def test_30_invalid_json_structure(self):
        packets = (
            b"[]",
            b"null",
            b"123",
            b'{"version":NaN}',
            b'{"version":Infinity}',
            b'{"version":-Infinity}',
            b"[" * 2000 + b"]" * 2000,
        )

        for packet in packets:
            with self.subTest(packet=packet[:50]):
                with self.assertRaises(ProtocolError):
                    decode_message(packet)

    def test_31_request_digest(self):
        expected = hashlib.sha256(
            self.request
        ).hexdigest()

        self.assertEqual(
            request_digest(self.request),
            expected,
        )

        self.assertNotEqual(
            request_digest(self.request),
            request_digest(self.request + b"x"),
        )

    def test_32_invalid_digest_input(self):
        for value in (
            b"",
            "text",
            None,
            b"x" * (MAX_REQUEST_SIZE + 1),
        ):
            with self.subTest(value_type=type(value)):
                with self.assertRaises(ProtocolError):
                    request_digest(value)


if __name__ == "__main__":
    unittest.main()
