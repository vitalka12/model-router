import unittest

from src.external_integrations import (
    ExternalIntegrationService, IntegrationDenied, IntegrationError,
    IntegrationRegistry, SyntheticAdapter,
)

KEY = b"synthetic-integration-key"


def request(operation="op1", integration="eva", cost=0):
    return {
        "integration": integration, "operation_id": operation,
        "task": {"goal": "synthetic goal", "payload": {"kind": "fixture"}},
        "max_cost_kopecks": cost,
    }


class ExternalIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.registry = IntegrationRegistry()
        self.adapter = SyntheticAdapter(key=KEY, result={"answer": "synthetic"})
        self.registry.register("eva", self.adapter, kind="webhook", allowed_agents=("agent-a",))
        self.service = ExternalIntegrationService(self.registry)

    def execute(self, value=None, **overrides):
        options = {"agent_id": "agent-a", "stopped": False,
                   "budget_available_kopecks": 0, "signature_key": KEY}
        options.update(overrides)
        return self.service.execute(value or request(), **options)

    def test_successful_signed_synthetic_call(self):
        result = self.execute()
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["result"], {"answer": "synthetic"})
        self.assertFalse(result["execution_allowed"])
        self.assertFalse(result["paid_execution_allowed"])
        self.assertEqual(self.service.audit[-1]["status"], "success")
        self.assertNotIn("synthetic goal", str(self.service.audit))
        self.assertEqual(self.registry.names(), ["eva"])

    def test_permissions_stop_and_finance_are_enforced(self):
        with self.assertRaisesRegex(IntegrationDenied, "agent not allowed"):
            self.execute(agent_id="agent-b")
        with self.assertRaisesRegex(IntegrationDenied, "emergency_stop"):
            self.execute(stopped=True)
        with self.assertRaisesRegex(IntegrationDenied, "budget_unavailable"):
            self.execute(request(cost=1))
        with self.assertRaisesRegex(IntegrationDenied, "paid execution disabled"):
            self.execute(request(cost=1), budget_available_kopecks=100)

    def test_replay_is_refused(self):
        self.assertEqual(self.execute()["status"], "success")
        with self.assertRaisesRegex(IntegrationDenied, "replay"):
            self.execute()

    def test_bad_signature_becomes_uncertain_and_no_retry(self):
        service = ExternalIntegrationService(self.registry)
        result = service.execute(request(), agent_id="agent-a", stopped=False,
                                 budget_available_kopecks=0, signature_key=b"other-key")
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(service.audit[-1]["status"], "uncertain")
        with self.assertRaisesRegex(IntegrationDenied, "replay"):
            service.execute(request(), agent_id="agent-a", stopped=False,
                            budget_available_kopecks=0, signature_key=b"other-key")

    def test_adapter_failure_is_uncertain(self):
        registry = IntegrationRegistry()
        registry.register("eva", SyntheticAdapter(key=KEY, fail=True))
        service = ExternalIntegrationService(registry)
        result = service.execute(request(), agent_id="agent-a", stopped=False,
                                 budget_available_kopecks=0, signature_key=KEY)
        self.assertEqual(result["status"], "uncertain")
        self.assertFalse(result["execution_allowed"])

    def test_registration_and_task_validation(self):
        with self.assertRaises(IntegrationError):
            self.registry.register("eva", self.adapter)
        with self.assertRaises(IntegrationError):
            self.registry.register("bad name", self.adapter)
        with self.assertRaises(IntegrationError):
            self.registry.register("other", object())
        with self.assertRaises(IntegrationError):
            self.registry.register("paid", self.adapter, max_cost_kopecks=1)
        with self.assertRaises(IntegrationError):
            self.registry.get("missing")
        with self.assertRaises(IntegrationError):
            self.execute({"integration": "eva"})
        with self.assertRaises(IntegrationError):
            self.execute({**request(), "task": {"goal": "g", "payload": []}})
        with self.assertRaises(IntegrationDenied):
            self.execute({**request("op-secret"), "task": {
                "goal": "Bearer synthetic-token-value", "payload": {},
            }})


if __name__ == "__main__":
    unittest.main()
