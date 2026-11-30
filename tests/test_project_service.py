import tempfile
import unittest
from pathlib import Path

from src.integration_gateway import GatewayError
from src.project_service import ProjectService


class ProjectServiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.service = ProjectService(directory.name)

    def test_01_create_list_rotate_revoke(self):
        created = self.service.create(
            "site-a", "Site A", scopes=("status.read", "task.create"),
            tools=("crm",), models=("model-a",), agents=("agent-a",),
            budget_kopecks=500, memory_scope="site-a:private",
        )
        self.assertEqual(len(created["secret"]), 43)
        rows = self.service.status()["projects"]
        self.assertEqual(rows[0]["project_id"], "site-a")
        self.assertEqual(rows[0]["models"], ["model-a"])
        self.assertNotIn("secret", rows[0])
        rotated = self.service.rotate("site-a")
        self.assertNotEqual(rotated["secret"], created["secret"])
        self.assertEqual(self.service.check("site-a")["connected"], True)
        self.assertTrue(self.service.set_active("site-a", False)["active"] is False)
        self.service.revoke("site-a")
        self.assertFalse(self.service.status()["projects"][0]["active"])

    def test_02_validation(self):
        with self.assertRaises(GatewayError):
            self.service.create("Bad Id", "Bad")
        with self.assertRaises(GatewayError):
            self.service.rotate("missing")
