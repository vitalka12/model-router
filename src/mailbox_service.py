"""Owner-facing view of the local agent task mailbox.

The service only enqueues short descriptions and cancels queued tasks. It does
not execute models, reserve money or approve spending.
"""

from pathlib import Path

from src.agent_mailbox import AgentMailbox


class MailboxService:
    def __init__(self, directory):
        self.mailbox = AgentMailbox(Path(directory))

    @staticmethod
    def _compact(task):
        result = dict(task)
        result["goal"] = task["goal"][:500]
        if task["result_summary"] is not None:
            result["result_summary"] = task["result_summary"][:500]
        if task["error"] is not None:
            result["error"] = task["error"][:500]
        return result

    def status(self):
        self.mailbox.initialize()
        return {
            "status": self.mailbox.status(),
            "tasks": [self._compact(task) for task in self.mailbox.list_tasks(limit=20)],
        }

    def assign(self, to_agent, goal):
        self.mailbox.initialize()
        return self.mailbox.assign(to_agent, goal, from_agent="panel")

    def cancel(self, task_id):
        self.mailbox.initialize()
        return self.mailbox.cancel(task_id)
