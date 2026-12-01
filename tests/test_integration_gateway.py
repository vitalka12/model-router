import tempfile
import unittest
from pathlib import Path

from src.integration_gateway import GatewayDenied, GatewayError, IntegrationGateway, sign


class IntegrationGatewayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.clock = [1000]
        self.gateway = IntegrationGateway(self.directory, clock=lambda: self.clock[0])
        self.gateway.initialize()
        self.secret = "integration-secret-" + "x" * 32
        self.gateway.register(
            "cliner24", "CLINER24.RU", self.secret,
            scopes=("status.read", "task.create"),
            budget_kopecks=1000, memory_scope="cliner24:shared", tools=("crm",),
        )

    def request(self, project="cliner24", secret=None, nonce=None, timestamp=None, scope="task.create"):
        body = "a" * 64
        nonce = nonce or ("b" * 32)
        timestamp = self.clock[0] if timestamp is None else timestamp
        signature = sign(secret or self.secret, project_id=project, method="POST",
                         path="/v1/tasks", timestamp=timestamp, nonce=nonce,
                         body_sha256=body)
        return self.gateway.authorize(
            project, method="POST", path="/v1/tasks", timestamp=timestamp,
            nonce=nonce, body_sha256=body, signature=signature,
            required_scope=scope,
        )

    def test_01_valid_request_and_replay(self):
        result = self.request()
        self.assertTrue(result["allowed"])
        self.assertEqual(result["project_id"], "cliner24")
        self.assertEqual(result["memory_scope"], "cliner24:shared")
        with self.assertRaises(GatewayDenied):
            self.request()

    def test_02_signature_project_substitution_and_time(self):
        with self.assertRaises(GatewayDenied):
            self.request(secret="wrong-secret-" + "y" * 32)
        self.gateway.register("other", "Other", "other-secret-" + "z" * 32,
                              scopes=("status.read",))
        with self.assertRaises(GatewayDenied):
            self.request(project="other", nonce="c" * 32)
        with self.assertRaises(GatewayDenied):
            self.request(nonce="d" * 32, timestamp=1000 - 61)

    def test_03_scope_denied(self):
        with self.assertRaises(GatewayDenied):
            self.request(scope="analytics.read")

    def test_04_revoke_and_status(self):
        import os
        projects = self.gateway.list_projects()
        self.assertEqual(projects[0]["project_id"], "cliner24")
        suffix = ".dpapi" if os.name == "nt" else ".vault"
        vault = self.directory / "integration-vault"
        self.assertEqual(len(list(vault.glob("*" + suffix))), 1)
        self.gateway.revoke("cliner24")
        with self.assertRaises(GatewayDenied):
            self.request(nonce="e" * 32)
        self.assertEqual(list(vault.glob("*" + suffix)), [])

    def test_05_validation(self):
        with self.assertRaises(GatewayError):
            self.gateway.register("bad id", "Bad", "x" * 32)
        with self.assertRaises(GatewayError):
            self.gateway.register("ok", "Ok", "short")
        with self.assertRaises(GatewayError):
            self.gateway.register("ok", "Ok", "y" * 32, scopes=("admin",))
        with self.assertRaises(GatewayError):
            self.gateway.authorize("cliner24", method="POST", path="/v1/tasks",
                                   timestamp=1000, nonce="z", body_sha256="a" * 64,
                                   signature="b" * 64)


    def test_06_canonical_target_rejects_injection(self):
        with self.assertRaises(GatewayError):
            self.gateway.authorize("cliner24", method="POST", path="/v1/tasks\nGET",
                                   timestamp=1000, nonce="f" * 32,
                                   body_sha256="a" * 64, signature="b" * 64)
        with self.assertRaises(GatewayError):
            self.gateway.authorize("cliner24", method="DELETE", path="/v1/tasks",
                                   timestamp=1000, nonce="f" * 32,
                                   body_sha256="a" * 64, signature="b" * 64)

    def test_07_project_budget_is_enforced_and_released(self):
        status = self.gateway.budget_status("cliner24")
        self.assertEqual(status["remaining_kopecks"], 1000)
        self.gateway.reserve_budget("cliner24", 600)
        self.assertEqual(self.gateway.budget_status("cliner24")["remaining_kopecks"], 400)
        with self.assertRaises(GatewayDenied):
            self.gateway.reserve_budget("cliner24", 500)
        self.gateway.release_budget("cliner24", 600)
        self.assertEqual(self.gateway.budget_status("cliner24")["remaining_kopecks"], 1000)
    def test_08_two_projects_are_isolated(self):
        other_secret = "other-secret-" + "q" * 32
        self.gateway.register("site-b", "Site B", other_secret,
                              scopes=("status.read",), budget_kopecks=10,
                              memory_scope="site-b:private", tools=())
        with self.assertRaises(GatewayDenied):
            self.request(project="site-b", secret=other_secret,
                         nonce="1" * 32, scope="task.create")
        with self.assertRaises(GatewayDenied):
            self.gateway.reserve_budget("site-b", 11)
        first = self.request(nonce="2" * 32)
        second = self.gateway.authorize(
            "site-b", method="POST", path="/v1/tasks", timestamp=1000,
            nonce="3" * 32, body_sha256="a" * 64,
            signature=sign(other_secret, project_id="site-b", method="POST",
                           path="/v1/tasks", timestamp=1000, nonce="3" * 32,
                           body_sha256="a" * 64),
            required_scope="status.read",
        )
        self.assertNotEqual(first["memory_scope"], second["memory_scope"])
        self.assertEqual(second["tools"], ())

    def test_09_linux_file_vault_for_project_secrets(self):
        from unittest.mock import patch
        from src import integration_gateway as module

        with patch.object(module, "_IS_WINDOWS", False):
            gateway = IntegrationGateway(self.directory / "linux",
                                         clock=lambda: 1000)
            gateway.initialize()
            secret = "linux-secret-" + "z" * 32
            registered = gateway.register(
                "lin", "Linux", secret, scopes=("status.read",),
                budget_kopecks=10, memory_scope="lin:shared")
            path = gateway.vault / (registered["secret_reference"] + ".vault")
            self.assertTrue(path.is_file())
            self.assertNotIn(secret.encode(), path.read_bytes())
            authorized = gateway.authorize(
                "lin", method="POST", path="/v1/status", timestamp=1000,
                nonce="9" * 32, body_sha256="a" * 64,
                signature=sign(secret, project_id="lin", method="POST",
                               path="/v1/status", timestamp=1000,
                               nonce="9" * 32, body_sha256="a" * 64),
                required_scope="status.read")
            self.assertTrue(authorized["allowed"])
            gateway.revoke("lin")
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
