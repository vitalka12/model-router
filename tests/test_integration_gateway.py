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
        projects = self.gateway.list_projects()
        self.assertEqual(projects[0]["project_id"], "cliner24")
        secret_files = list((self.directory / "integration-vault").glob("*.dpapi"))
        self.assertEqual(len(secret_files), 1)
        self.gateway.revoke("cliner24")
        with self.assertRaises(GatewayDenied):
            self.request(nonce="e" * 32)
        self.assertEqual(list((self.directory / "integration-vault").glob("*.dpapi")), [])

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


if __name__ == "__main__":
    unittest.main()
