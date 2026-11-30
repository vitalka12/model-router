
import unittest
from unittest.mock import Mock, patch

from src.executor_service import ExecutorService
from src.ipc_protocol import (
    decode_message,
    encode_response,
)


class ExecutorServiceTests(unittest.TestCase):

    def setUp(self):
        self.commands = []
        self.fail_command = None
        self.refuse_command = None

        self.vault = Mock()
        self.vault.get_secret.return_value = (
            "synthetic-test-key"
        )

        self.service = ExecutorService(
            self.transport,
            self.vault,
        )

        self.payload = {
            "approval_id": "approval-1",
            "task_id": "task-1",
            "attempt_id": "attempt-1",
            "provider_id": "provider-1",
            "model_id": "model-1",
            "request_base64": "eA==",
            "amount_kopecks": 1000,
        }

    def transport(self, packet):
        request = decode_message(packet)
        command = request["command"]

        self.commands.append(command)

        if command == self.fail_command:
            raise ConnectionError(
                "synthetic transport failure"
            )

        if command == self.refuse_command:
            return encode_response(
                request,
                ok=False,
                code="operation_refused",
            )

        payload = {
            "request_id": "sim-approval-1",
            "state": {
                "prepare": "reserved",
                "claim": "claimed",
                "settle": "settled",
                "release": "released",
                "uncertain": "uncertain",
            }[command],
        }

        if command == "prepare":
            payload.update({
                "provider_id": "provider-1",
                "reference_id": "a" * 32,
            })

        return encode_response(
            request,
            ok=True,
            code="ok",
            payload=payload,
        )

    def test_01_success(self):
        result = self.service.simulate(self.payload)

        self.assertEqual(
            result["status"], "simulated"
        )

        self.assertEqual(
            self.commands,
            ["prepare", "claim", "settle"],
        )

        self.assertFalse(
            result["execution_allowed"]
        )

        self.assertFalse(
            result["paid_execution_allowed"]
        )

    def test_02_invalid_request(self):
        result = self.service.simulate({})

        self.assertEqual(
            result["status"], "refused"
        )

        self.assertEqual(self.commands, [])
        self.vault.get_secret.assert_not_called()

    def test_03_prepare_refused(self):
        self.refuse_command = "prepare"

        result = self.service.simulate(self.payload)

        self.assertEqual(
            result["status"], "refused"
        )

        self.assertEqual(
            self.commands, ["prepare"]
        )

        self.vault.get_secret.assert_not_called()

    def test_04_prepare_connection_failure(self):
        self.fail_command = "prepare"

        result = self.service.simulate(self.payload)

        self.assertEqual(
            result["status"], "recovery_required"
        )

        self.assertEqual(
            self.commands, ["prepare"]
        )

    def test_05_vault_failure(self):
        self.vault.get_secret.side_effect = (
            RuntimeError("private test error")
        )

        result = self.service.simulate(self.payload)

        self.assertEqual(
            result["status"], "refused"
        )

        self.assertEqual(
            self.commands,
            ["prepare", "release"],
        )

        self.assertNotIn(
            "private test error", str(result)
        )

    def test_06_release_failure(self):
        self.vault.get_secret.side_effect = (
            RuntimeError()
        )

        self.fail_command = "release"

        result = self.service.simulate(self.payload)

        self.assertEqual(
            result["status"], "recovery_required"
        )

        self.assertEqual(
            self.commands,
            ["prepare", "release"],
        )

    def test_07_claim_refused(self):
        self.refuse_command = "claim"

        with patch.object(
            self.service, "_simulate_result"
        ) as execute:
            result = self.service.simulate(
                self.payload
            )

        execute.assert_not_called()

        self.assertEqual(
            result["status"], "recovery_required"
        )

        self.assertEqual(
            self.commands,
            ["prepare", "claim"],
        )

    def test_08_claim_connection_failure(self):
        self.fail_command = "claim"

        with patch.object(
            self.service, "_simulate_result"
        ) as execute:
            result = self.service.simulate(
                self.payload
            )

        execute.assert_not_called()

        self.assertEqual(
            result["status"], "recovery_required"
        )

        self.assertEqual(
            self.commands,
            ["prepare", "claim"],
        )

    def test_09_unknown_cost(self):
        with patch.object(
            self.service,
            "_simulate_result",
            return_value=None,
        ):
            result = self.service.simulate(
                self.payload
            )

        self.assertEqual(
            result["status"], "uncertain"
        )

        self.assertEqual(
            self.commands,
            ["prepare", "claim", "uncertain"],
        )

    def test_10_execution_exception(self):
        with patch.object(
            self.service,
            "_simulate_result",
            side_effect=RuntimeError(),
        ):
            result = self.service.simulate(
                self.payload
            )

        self.assertEqual(
            result["status"], "uncertain"
        )

        self.assertEqual(
            self.commands,
            ["prepare", "claim", "uncertain"],
        )

    def test_11_uncertain_transport_failure(self):
        self.fail_command = "uncertain"

        with patch.object(
            self.service,
            "_simulate_result",
            return_value=None,
        ):
            result = self.service.simulate(
                self.payload
            )

        self.assertEqual(
            result["status"], "recovery_required"
        )

    def test_12_settlement_failure(self):
        self.fail_command = "settle"

        with patch.object(
            self.service,
            "_simulate_result",
            return_value=0,
        ) as execute:
            result = self.service.simulate(
                self.payload
            )

        execute.assert_called_once()

        self.assertEqual(
            result["status"], "recovery_required"
        )

        self.assertEqual(
            self.commands,
            ["prepare", "claim", "settle"],
        )

    def test_13_settlement_refused(self):
        self.refuse_command = "settle"

        result = self.service.simulate(self.payload)

        self.assertEqual(
            result["status"], "recovery_required"
        )

    def test_14_no_direct_database_access(self):
        with patch(
            "sqlite3.connect",
            side_effect=AssertionError(
                "Database access forbidden"
            ),
        ):
            result = self.service.simulate(
                self.payload
            )

        self.assertEqual(
            result["status"], "simulated"
        )

    def test_15_secret_not_returned(self):
        result = self.service.simulate(self.payload)

        self.assertNotIn(
            "synthetic-test-key",
            str(result),
        )

        self.vault.get_secret.assert_called_once_with(
            "provider-1",
            "a" * 32,
        )

    def test_16_invalid_cost_types(self):
        for value in (
            True, -1, 1.5, "100", 2**63
        ):
            with self.subTest(value=value):
                self.commands.clear()

                with patch.object(
                    self.service,
                    "_simulate_result",
                    return_value=value,
                ):
                    result = self.service.simulate(
                        self.payload
                    )

                self.assertEqual(
                    result["status"], "uncertain"
                )

                self.assertNotIn(
                    "settle", self.commands
                )


if __name__ == "__main__":
    unittest.main()
