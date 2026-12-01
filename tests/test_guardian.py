"""Owner-side anomaly checks are read-only and cannot be invoked by agents."""

import tempfile
import unittest

from src.agent_runtime import AgentRuntime
from src.guardian import Guardian, GuardianViolation


class GuardianTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = AgentRuntime(directory.name, clock=lambda: 1000)
        self.runtime.initialize()
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1",), tools=("crm",),
                                    budget_kopecks=100)
        self.guardian = Guardian(self.runtime)

    def test_01_clean_project(self):
        report = self.guardian.check("cliner24")
        self.assertTrue(report["read_only"])
        self.assertEqual(report["anomalies"], [])
        self.assertEqual(report["agents"], 1)

    def test_02_budget_and_repeat_anomalies(self):
        job = self.runtime.submit("cliner24", "anna", "one", max_attempts=1)
        self.runtime.claim("cliner24", "anna")
        self.runtime.finish("cliner24", job["job_id"], actor="anna",
                            result={"text": "x"}, cost_kopecks=95)
        for _ in range(3):
            self.runtime.submit("cliner24", "anna", "same", max_attempts=1)
        report = self.guardian.check("cliner24")
        codes = {item["code"] for item in report["anomalies"]}
        self.assertIn("budget_near_limit", codes)
        self.assertIn("repeated_goal", codes)

    def test_03_denied_job_and_non_owner_change(self):
        job = self.runtime.submit("cliner24", "anna", "x", max_attempts=1)
        self.runtime.claim("cliner24", "anna")
        self.runtime.finish("cliner24", job["job_id"], actor="anna",
                            error="tool denied")
        from contextlib import closing
        with closing(self.runtime._db()) as connection, connection:
            self.runtime._audit(connection, "cliner24", "anna",
                                "agent_update", None, "anna", 1000)
        report = self.guardian.check("cliner24")
        codes = {item["code"] for item in report["anomalies"]}
        self.assertIn("denied_or_uncertain", codes)
        self.assertIn("non_owner_agent_change", codes)
        with self.assertRaises(GuardianViolation):
            self.guardian.assert_clean("cliner24")

    def test_04_guardian_notifies_owner(self):
        job = self.runtime.submit("cliner24", "anna", "x", max_attempts=1)
        self.runtime.claim("cliner24", "anna")
        self.runtime.finish("cliner24", job["job_id"], actor="anna",
                            error="financial_uncertain")
        seen = []
        report = self.guardian.check("cliner24", notifier=seen.append)
        codes = {item["code"] for item in report["anomalies"]}
        self.assertIn("uncertain_financial_operation", codes)
        self.assertTrue(seen)
        self.assertEqual(seen[0]["level"], "critical")
        self.assertTrue(report["notifications"][0]["message"])

    def test_05_temp_agents_and_cost_spike(self):
        for index in range(6):
            self.runtime.register_agent(
                "temp%d" % index, "cliner24", "agent", actor="anna",
                parent_id="anna", models=("m1",), tools=(), budget_kopecks=1,
                scopes=["job.submit"], temporary=True, ttl_seconds=600)
        report = self.guardian.check("cliner24")
        codes = {item["code"] for item in report["anomalies"]}
        self.assertIn("excessive_temp_agents", codes)

    def test_06_guardian_has_no_write_path(self):
        before = self.runtime.get_agent("cliner24", "anna")
        self.guardian.check("cliner24")
        after = self.runtime.get_agent("cliner24", "anna")
        self.assertEqual(before["budget_kopecks"], after["budget_kopecks"])
        self.assertEqual(before["scopes"], after["scopes"])


if __name__ == "__main__":
    unittest.main()
