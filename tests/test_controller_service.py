
import base64
import unittest
from unittest.mock import ANY, Mock, patch

from src.controller_service import ControllerService
from src.ipc_protocol import (
    ProtocolError,
    encode_message,
    decode_message,
    decode_response,
)


class ControllerServiceTests(unittest.TestCase):

    def setUp(self):
        self.gateway = Mock()
        self.finance = self.gateway.finance
        self.service = ControllerService(
            self.gateway
        )

        self.reference = "a" * 32

        self.prepare = {
            "approval_id": "approval-1",
            "task_id": "task-1",
            "attempt_id": "attempt-1",
            "provider_id": "provider-1",
            "model_id": "model-1",
            "request_base64": base64.b64encode(
                b"synthetic request"
            ).decode("ascii"),
            "amount_kopecks": 1000,
        }

        self.operation = {
            "request_id": "sim-approval-1",
            "reservation_id": "reservation-1",
            "approval_id": "approval-1",
        }

    def call(self, command, payload):
        packet = encode_message(command, payload)
        request = decode_message(packet)

        response = self.service.handle_packet(
            packet
        )

        return decode_response(response, request)

    def test_01_prepare(self):
        self.gateway.reserve_simulation.return_value = {
            "reserved": True,
            "request_id": "sim-approval-1",
            "reservation_id": "reservation-1",
            "reference_id": self.reference,
        }

        with patch.object(
            self.service,
            "_key_reference",
            return_value=self.reference,
        ):
            result = self.call(
                "prepare", self.prepare
            )

        self.assertTrue(result["ok"])
        self.assertEqual(
            result["payload"]["state"],
            "reserved",
        )

        self.gateway.reserve_simulation.assert_called_once_with(
            "approval-1",
            task_id="task-1",
            attempt_id="attempt-1",
            provider_id="provider-1",
            model_id="model-1",
            request_bytes=b"synthetic request",
            amount_kopecks=1000,
            key_reference_lookup=ANY,
        )

    def test_02_missing_key(self):
        self.gateway.reserve_simulation.return_value = {"reserved": False, "reason": "key_unavailable"}
        self.assertFalse(self.call("prepare", self.prepare)["ok"])
        self.finance._finish_simulation.assert_not_called()

    def test_03_reservation_refused(self):
        self.gateway.reserve_simulation.return_value = {
            "reserved": False,
        }

        with patch.object(
            self.service,
            "_key_reference",
            return_value=self.reference,
        ):
            result = self.call(
                "prepare", self.prepare
            )

        self.assertFalse(result["ok"])

    def test_04_foreign_operation_is_refused_before_finance(self):
        self.service = ControllerService(self.gateway, approval_scope="another")
        self.assertFalse(self.call("prepare", self.prepare)["ok"])
        self.assertFalse(self.call("status", {"request_id": "sim-approval-1"})["ok"])
        self.gateway.reserve_simulation.assert_not_called()
        self.gateway.db.connect.assert_not_called()

    def test_05_claim(self):
        self.finance._claim_simulation.return_value = True

        result = self.call(
            "claim",
            {
                "request_id": "sim-approval-1",
                "request_base64": "eA==",
            },
        )

        self.assertTrue(result["ok"])

        self.finance._claim_simulation.assert_called_once_with(
            "sim-approval-1", b"x"
        )

    def test_06_claim_refused(self):
        self.finance._claim_simulation.return_value = False

        result = self.call(
            "claim",
            {
                "request_id": "sim-approval-1",
                "request_base64": "eA==",
            },
        )

        self.assertFalse(result["ok"])

    def test_07_settle(self):
        self.finance._finish_simulation.return_value = {
            "settled": True,
        }

        with patch.object(
            self.service,
            "_operation",
            return_value=self.operation,
        ):
            result = self.call(
                "settle",
                {
                    "request_id": "sim-approval-1",
                    "actual_cost_kopecks": 500,
                },
            )

        self.assertTrue(result["ok"])

        self.finance._finish_simulation.assert_called_once_with(
            "settle",
            "reservation-1",
            "approval-1",
            cost=500,
        )

    def test_08_release(self):
        self.finance._finish_simulation.return_value = {
            "released": True,
        }

        with patch.object(
            self.service,
            "_operation",
            return_value=self.operation,
        ):
            result = self.call(
                "release",
                {
                    "request_id": "sim-approval-1",
                },
            )

        self.assertTrue(result["ok"])

        self.finance._finish_simulation.assert_called_once_with(
            "release",
            "reservation-1",
            "approval-1",
            cost=None,
        )

    def test_09_uncertain(self):
        self.finance._finish_simulation.return_value = {
            "uncertain": True,
        }

        with patch.object(
            self.service,
            "_operation",
            return_value=self.operation,
        ):
            result = self.call(
                "uncertain",
                {
                    "request_id": "sim-approval-1",
                },
            )

        self.assertTrue(result["ok"])

        self.finance._finish_simulation.assert_called_once_with(
            "mark_uncertain",
            "reservation-1",
            "approval-1",
            cost=None,
        )

    def test_10_unknown_operation(self):
        with patch.object(
            self.service,
            "_operation",
            return_value=None,
        ):
            result = self.call(
                "release",
                {
                    "request_id": "unknown",
                },
            )

        self.assertEqual(
            result["code"],
            "operation_not_found",
        )

        self.finance._finish_simulation.assert_not_called()

    def test_11_controller_unavailable(self):
        self.finance._claim_simulation.side_effect = (
            RuntimeError("synthetic-private-data")
        )

        result = self.call(
            "claim",
            {
                "request_id": "sim-approval-1",
                "request_base64": "eA==",
            },
        )

        self.assertFalse(result["ok"])

        self.assertEqual(
            result["code"],
            "controller_unavailable",
        )

        self.assertNotIn(
            "synthetic-private-data",
            str(result),
        )

    def test_12_invalid_packet(self):
        with self.assertRaises(ProtocolError):
            self.service.handle_packet(
                b"invalid packet"
            )

        self.gateway.reserve_simulation.assert_not_called()
        self.finance._claim_simulation.assert_not_called()
        self.finance._finish_simulation.assert_not_called()


if __name__ == "__main__":
    unittest.main()
