import tempfile
import unittest

from src.agent_registry import AgentRegistry, RegistryError


class AgentRegistryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = temp.name
        self.clock = [1000]
        self.registry = AgentRegistry(self.directory, clock=lambda: self.clock[0])
        self.registry.initialize()

    def test_register_list_heartbeat_and_expiry(self):
        value = self.registry.register(
            "cline-1", "cline", "ide", capabilities=("review", "execute"),
            pid=123, transport="stdio", db_path="C:/db/router.sqlite3", ttl_seconds=30,
        )
        self.assertTrue(value["online"])
        self.assertEqual(value["capabilities"], ("execute", "review"))
        self.assertEqual(self.registry.summary(), {"total": 1, "online": 1, "offline": 0})
        self.clock[0] += 10
        self.assertEqual(self.registry.heartbeat("cline-1")["age_seconds"], 0)
        self.clock[0] += 31
        self.assertFalse(self.registry.list_agents()[0]["online"])
        self.assertEqual(self.registry.summary(), {"total": 1, "online": 0, "offline": 1})
        self.assertTrue(self.registry.unregister("cline-1"))
        self.assertFalse(self.registry.unregister("cline-1"))
        self.assertEqual(self.registry.list_agents(), [])

    def test_reregister_updates_metadata(self):
        self.registry.register("agent-1", "agent", "agent", ttl_seconds=10)
        value = self.registry.register(
            "agent-1", "codex", "cli", capabilities=("code",), pid=9, ttl_seconds=20,
        )
        self.assertEqual(value["role"], "codex")
        self.assertEqual(value["kind"], "cli")
        self.assertEqual(value["capabilities"], ("code",))
        self.assertEqual(value["ttl_seconds"], 20)

    def test_validation_and_missing(self):
        cases = (
            ("bad id", "cline", "ide", {}),
            ("ok", "unknown", "ide", {}),
            ("ok", "cline", "unknown", {}),
            ("ok", "cline", "ide", {"capabilities": "execute"}),
            ("ok", "cline", "ide", {"capabilities": ("bad capability",)}),
            ("ok", "cline", "ide", {"pid": 0}),
            ("ok", "cline", "ide", {"ttl_seconds": 4}),
            ("ok", "cline", "ide", {"ttl_seconds": 86401}),
            ("ok", "cline", "ide", {"db_path": "x" * 1025}),
        )
        for agent_id, role, kind, options in cases:
            with self.subTest(agent_id=agent_id, role=role, kind=kind, options=options):
                with self.assertRaises(RegistryError):
                    self.registry.register(agent_id, role, kind, **options)
        with self.assertRaises(RegistryError):
            self.registry.get("missing")
        with self.assertRaises(RegistryError):
            self.registry.heartbeat("missing")

    def test_uninitialized_registry_is_refused(self):
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaisesRegex(RegistryError, "not initialized"):
                AgentRegistry(empty).list_agents()


if __name__ == "__main__":
    unittest.main()
