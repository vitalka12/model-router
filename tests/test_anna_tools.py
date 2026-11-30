import tempfile
import unittest
from src.agent_runtime import AgentRuntime
from src.anna_tools import AnnaTools


class AnnaToolsTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.runtime = AgentRuntime(d.name, clock=lambda: 1000)
        self.runtime.initialize()
        self.runtime.register_agent("anna", "cliner24", "director",
                                    models=("m1",), tools=("crm",), budget_kopecks=1000)
        self.runtime.register_agent("worker", "cliner24", "agent", actor="anna", parent_id="anna",
                                    models=("m1",), tools=("crm",), budget_kopecks=200)
        self.anna = AnnaTools(self.runtime)

    def test_01_assign_status_and_report(self):
        job = self.anna.assign_task("cliner24", "worker", "find clients")
        self.assertEqual(self.anna.get_task_status("cliner24", job["job_id"])["state"], "queued")
        self.assertEqual(self.anna.select_model("cliner24", "worker"), "m1")
        self.assertEqual(self.anna.report_owner("cliner24")["agents"], 2)
        self.anna.cancel_task("cliner24", job["job_id"])

    def test_02_temp_agent_scope(self):
        temp = self.anna.create_temp_agent("cliner24", "temp", "assistant",
                                           models=("m1",), tools=("crm",), budget_kopecks=50)
        self.assertTrue(temp["temporary"])
        with self.assertRaises(Exception):
            self.runtime.register_agent("bad", "cliner24", "agent", actor="worker", parent_id="anna",
                                        models=("m2",), tools=("crm",))

    def test_03_project_isolation(self):
        with self.assertRaises(Exception):
            self.anna.assign_task("other", "worker", "x")
