import tempfile
import unittest

from router_mcp.coordination_tools import resolve_agent_id
from src.agent_mailbox import AgentMailbox, MailboxError
from src.mailbox_service import MailboxService


class AgentMailboxTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        self.clock = [1000]
        self.mailbox = AgentMailbox(directory.name, clock=lambda: self.clock[0])
        self.mailbox.initialize()

    def test_01_assign_claim_complete(self):
        task = self.mailbox.assign("cline-vscode", "Вызови get_task_history", from_agent="codex")
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["from_agent"], "codex")
        claimed = self.mailbox.claim("cline-vscode")
        self.assertEqual(claimed["task_id"], task["task_id"])
        self.assertEqual(claimed["state"], "claimed")
        self.assertIsNone(self.mailbox.claim("cline-vscode"))
        done = self.mailbox.complete(task["task_id"], "cline-vscode", "ответ получен")
        self.assertEqual(done["state"], "completed")
        self.assertEqual(done["result_summary"], "ответ получен")
        self.assertEqual(self.mailbox.status()["completed"], 1)

    def test_02_other_agent_cannot_finish(self):
        task = self.mailbox.assign("cline-vscode", "goal")
        self.mailbox.claim("cline-vscode")
        with self.assertRaises(MailboxError):
            self.mailbox.complete(task["task_id"], "codex", "done")
        with self.assertRaises(MailboxError):
            self.mailbox.fail(task["task_id"], "codex", "error")

    def test_03_expired_lease_returns_to_queue(self):
        task = self.mailbox.assign("cline-vscode", "goal")
        self.mailbox.claim("cline-vscode", lease_seconds=10)
        self.clock[0] += 11
        listed = self.mailbox.list_tasks("cline-vscode")
        self.assertEqual(listed[0]["state"], "queued")
        again = self.mailbox.claim("cline-vscode")
        self.assertEqual(again["task_id"], task["task_id"])

    def test_04_validation_limits_and_missing(self):
        with self.assertRaises(MailboxError):
            self.mailbox.assign("bad id", "goal")
        with self.assertRaises(MailboxError):
            self.mailbox.assign("cline", "")
        with self.assertRaises(MailboxError):
            self.mailbox.assign("cline", "x" * 8193)
        with self.assertRaises(MailboxError):
            self.mailbox.claim("cline", lease_seconds=4)
        with self.assertRaises(MailboxError):
            self.mailbox.get("task-missing")
        with self.assertRaises(MailboxError):
            AgentMailbox(self.directory + "/missing-mailbox").list_tasks()

    def test_05_cancel_and_status(self):
        task = self.mailbox.assign("cline", "goal")
        cancelled = self.mailbox.cancel(task["task_id"])
        self.assertEqual(cancelled["state"], "cancelled")
        with self.assertRaises(MailboxError):
            self.mailbox.cancel(task["task_id"])
        self.assertEqual(self.mailbox.status()["cancelled"], 1)

    def test_06_list_filters_by_agent_and_orders(self):
        first = self.mailbox.assign("cline", "one", from_agent="codex")
        self.clock[0] += 1
        second = self.mailbox.assign("claude-code", "two", from_agent="codex")
        self.clock[0] += 1
        third = self.mailbox.assign("codex", "three", from_agent="cline")
        cline = [item["task_id"] for item in self.mailbox.list_tasks("cline")]
        self.assertIn(first["task_id"], cline)
        self.assertIn(third["task_id"], cline)
        self.assertNotIn(second["task_id"], cline)
        all_tasks = [item["task_id"] for item in self.mailbox.list_tasks(limit=10)]
        self.assertEqual(all_tasks[0], third["task_id"])

    def test_08_configured_identity_wins(self):
        self.assertEqual(resolve_agent_id("codex", "cline-vscode"), "cline-vscode")
        self.assertEqual(resolve_agent_id("codex", None), "codex")
        self.assertIsNone(resolve_agent_id(None, None))

    def test_09_panel_view_is_compact(self):
        self.mailbox.assign("cline-vscode", "x" * 4000)
        service = MailboxService(self.directory)
        view = service.status()
        self.assertEqual(len(view["tasks"]), 1)
        self.assertEqual(len(view["tasks"][0]["goal"]), 500)

    def test_07_queue_limits(self):
        for index in range(50):
            self.mailbox.assign("cline", "goal " + str(index))
        with self.assertRaises(MailboxError):
            self.mailbox.assign("cline", "overflow")
        self.mailbox.assign("codex", "other agent is fine")


if __name__ == "__main__":
    unittest.main()
