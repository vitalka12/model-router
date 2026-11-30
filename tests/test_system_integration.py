import json
import tempfile
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from src import analytics
from src.attempt_manager import AttemptManager
from src.classifier import TaskClassifier
from src.database import DatabaseManager
from src.external_integrations import (
    ExternalIntegrationService, IntegrationDenied, IntegrationRegistry, SyntheticAdapter,
)
from src.finance import FinanceController
from src.memory_adapter import MemoryAdapter
from src.memory_scheduler import MemoryRetentionScheduler
from src.model_adapters import responses_usage, synthetic_responses_reply
from src.provider_catalog import ProviderCatalog
from src.router import TaskRouter
from src.shutdown import EmergencyShutdown
from src.task_queue import TaskQueue
from src.task_transfer import TransferDenied, validate_package

GOAL = "Synthetic end-to-end task"
KEY = b"synthetic-e2e-key"


class SystemIntegrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = DatabaseManager(str(self.root / "router.sqlite3"))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        self.catalog = ProviderCatalog(self.db)
        self.catalog.add_provider("provider", "Provider", "builtin")
        self.catalog.set_verified("provider", "provider", True)
        self.catalog.set_provider_state("provider", active=True)
        self.catalog.add_model("model", "provider", "Model", "model-api", "L1",
                               context_window_tokens=2048, max_output_tokens=256)
        self.catalog.set_verified("model", "model", True)
        self.catalog.set_model_state("model", active=True)
        self.catalog.set_tariff("model", [0] * 5)
        self.finance.free_quota.configure(
            "model", "pool", pool_rules={"day": (5, 10000)},
            model_rules={"minute": (1, 2048)},
        )
        with self.db.transaction() as connection:
            day = self.db._moscow_date_from_utc(self.db._now_utc())
            connection.execute(
                """INSERT INTO tasks(task_id,user_query_hash,complexity_level,financial_date_msk)
                   VALUES (?,?,'L1',?)""",
                ("task", sha256(GOAL.encode()).hexdigest(), day),
            )
        self.assertTrue(AttemptManager(self.db).start_attempt(
            "task", "first", "model", "provider",
        )["created"])
        self.memory_dir = self.root / "memory"
        self.memory = MemoryAdapter(self.memory_dir, role="controller")
        self.memory.initialize()

    def _revision(self):
        with closing(self.db.connect()) as connection:
            return connection.execute("SELECT revision FROM catalog_revision WHERE id=1").fetchone()[0]

    def _package(self):
        return {
            "task_id": "task", "source_attempt_id": "first", "goal": GOAL,
            "complexity_level": "L1", "recommended_model_id": "model",
            "catalog_revision": self._revision(), "execution_allowed": False,
            "paid_requests_allowed": False, "trust": "untrusted",
        }

    def test_end_to_end_synthetic_pipeline(self):
        classification = TaskClassifier().classify(GOAL)
        self.assertIn(classification["complexity_level"], {"L1", "L2", "L3", "L4", "L5"})
        decision = TaskRouter(None, self.finance).recommend(
            GOAL, tokens=(100, 50, 0, 0, 0), task_id="task", complexity_level="L1",
        )
        self.assertEqual(decision["recommended_model_id"], "model")
        self.assertFalse(decision["requires_approval"])

        queue = TaskQueue(self.root / "queue", max_running=1, max_per_agent=1)
        queue.initialize()
        self.assertTrue(queue.enqueue("op1", "agent-a", "task")["queued"])
        claimed = queue.claim("agent-a")
        self.assertEqual(claimed["operation_id"], "op1")
        self.assertTrue(queue.complete("op1"))
        self.assertEqual(queue.status("op1")["state"], "done")

        body = json.dumps({
            "input": GOAL, "max_output_tokens": 64, "stream": False,
        }).encode("utf-8")
        usage = responses_usage(synthetic_responses_reply(body))
        self.assertGreater(sum(usage.values()), 0)

        accepted = validate_package(
            self._package(),
            state={"catalog_revision": self._revision(), "stopped": False, "attempt_count": 1},
        )
        self.assertTrue(accepted["transfer_allowed"])
        self.assertFalse(accepted["execution_allowed"])

        day = self.db._moscow_date_from_utc(self.db._now_utc())
        summary = analytics.summarize([{
            "source": "synthetic", "model_id": "model", "date": day,
            "cost_kopecks": 0, **{name + "_tokens": usage.get("tokens:" + name, 0) for name in (
                "input", "output", "cache_read", "cache_write", "reasoning",
            )},
        }], start_date=day, end_date=day)
        self.assertEqual(summary["totals"]["records"], 1)
        self.assertEqual(summary["totals"]["cost_kopecks"], 0)

        goal_scope = (b"task", b"first", "goal")
        self.memory.save_text_artifact(*goal_scope, "Goal version one")
        self.memory.save_text_artifact(*goal_scope, "Goal version two")
        self.memory.save_text_artifact(b"task", b"first", "result", "Result one")
        self.memory.save_text_artifact(b"task", b"first", "result", "Result two")
        scheduler = MemoryRetentionScheduler(
            self.memory, policy={"max_age_days": 0, "max_versions_per_scope": 1},
            clock=lambda: "2026-11-30T00:00:00Z",
        )
        self.assertEqual(scheduler.tick()["deleted"], 1)
        self.assertEqual(self.memory.get_text_artifact(*goal_scope, version=1)["text"],
                         "Goal version one")
        self.assertEqual(self.memory.get_text_artifact(b"task", b"first", "result")["text"],
                         "Result two")

        registry = IntegrationRegistry()
        registry.register("eva", SyntheticAdapter(key=KEY, result={"ok": True}))
        service = ExternalIntegrationService(registry)
        external = service.execute({
            "integration": "eva", "operation_id": "e2e-1",
            "task": {"goal": GOAL, "payload": {"step": "synthetic"}},
            "max_cost_kopecks": 0,
        }, agent_id="agent-a", stopped=False, budget_available_kopecks=0,
            signature_key=KEY)
        self.assertEqual(external["status"], "success")

        budget = self.finance.get_budget()
        self.assertEqual(budget["spent_kopecks"], 0)
        self.assertEqual(budget["reserved_kopecks"], 0)

        EmergencyShutdown(self.db).trigger()
        stopped = TaskRouter(None, self.finance).recommend(
            GOAL, tokens=(10, 10, 0, 0, 0), task_id="task",
        )
        self.assertEqual(stopped["reason"], "emergency_stop")
        with self.assertRaisesRegex(TransferDenied, "emergency_stop"):
            validate_package(self._package(), state={
                "catalog_revision": self._revision(), "stopped": True, "attempt_count": 1,
            })
        with self.assertRaisesRegex(IntegrationDenied, "emergency_stop"):
            service.execute({
                "integration": "eva", "operation_id": "e2e-2",
                "task": {"goal": GOAL, "payload": {}},
                "max_cost_kopecks": 0,
            }, agent_id="agent-a", stopped=True, budget_available_kopecks=0,
                signature_key=KEY)


if __name__ == "__main__":
    unittest.main()
