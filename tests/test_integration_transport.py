import json
import tempfile
import unittest
from pathlib import Path

from src.integration_gateway import GatewayDenied, IntegrationGateway, sign
from src.integration_transport import IntegrationEndpoint, canonical_body, make_http_process


class TransportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.clock = [1000]
        self.gateway = IntegrationGateway(directory.name, clock=lambda: self.clock[0])
        self.gateway.initialize()
        self.secret = "transport-secret-" + "x" * 32
        self.gateway.register("alpha", "Alpha", self.secret,
                              scopes=("status.read", "task.create"),
                              budget_kopecks=500, memory_scope="alpha:private")
        self.endpoint = IntegrationEndpoint(self.gateway, clock=lambda: self.clock[0],
                                            rate_limit=2)

    def envelope(self, body=None, nonce=None, secret=None, version=1):
        body = body if body is not None else {"task": "synthetic"}
        _data, digest = canonical_body(body)
        nonce = nonce or ("a" * 32)
        signature = sign(secret or self.secret, project_id="alpha", method="POST",
                         path="/v1/tasks", timestamp=1000, nonce=nonce,
                         body_sha256=digest)
        return {"version": version, "project_id": "alpha", "method": "POST",
                "path": "/v1/tasks", "timestamp": 1000, "nonce": nonce,
                "body": body, "body_sha256": digest, "signature": signature}

    def test_01_handle_and_handler(self):
        seen = []
        def handler(principal, body):
            seen.append((principal["project_id"], principal["memory_scope"]))
            return {"accepted": True}
        self.endpoint.register("POST", "/v1/tasks", handler)
        result = self.endpoint.handle(self.envelope())
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"], {"accepted": True})
        self.assertEqual(seen, [("alpha", "alpha:private")])

    def test_02_replay_rate_limit_and_version(self):
        self.endpoint.handle(self.envelope(nonce="b" * 32))
        with self.assertRaises(GatewayDenied):
            self.endpoint.handle(self.envelope(nonce="b" * 32))
        self.endpoint.handle(self.envelope(nonce="c" * 32))
        with self.assertRaises(GatewayDenied):
            self.endpoint.handle(self.envelope(nonce="d" * 32))
        with self.assertRaises(GatewayDenied):
            self.endpoint.handle(self.envelope(nonce="e" * 32, version=2))

    def test_03_scope_target_and_bad_signature(self):
        wrong = self.envelope(nonce="f" * 32)
        wrong["path"] = "/v1/status"
        with self.assertRaises(GatewayDenied):
            self.endpoint.handle(wrong)
        bad = self.envelope(nonce="1" * 32, secret="wrong-" + "z" * 32)
        with self.assertRaises(GatewayDenied):
            self.endpoint.handle(bad)

    def test_04_deadline_and_http_headers(self):
        expired = self.envelope(nonce="2" * 32)
        expired["deadline"] = 999
        with self.assertRaises(GatewayDenied):
            self.endpoint.handle(expired)
        process = make_http_process(self.endpoint)
        envelope = self.envelope(nonce="3" * 32)
        headers = {"x-project-id": "alpha", "x-timestamp": "1000",
                   "x-nonce": envelope["nonce"], "x-signature": envelope["signature"],
                   "x-body-sha256": envelope["body_sha256"]}
        status, payload = process(headers, json.dumps(envelope).encode())
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        status, _ = process({}, b"{bad")
        self.assertEqual(status, 400)
