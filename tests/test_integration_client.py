"""The reference client and the gateway must use one signature format."""

import tempfile
import time
import unittest
from pathlib import Path

from clients.integration_client import IntegrationClient, canonical, signature
from src.integration_gateway import IntegrationGateway, sign
from src.integration_transport import IntegrationEndpoint


class IntegrationClientTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.gateway = IntegrationGateway(Path(directory.name))
        self.gateway.initialize()
        self.secret = "client-secret-" + "x" * 36
        self.gateway.register("cliner24", "CLINER24.RU", self.secret,
                              scopes=("task.create", "task.read"),
                              budget_kopecks=100)
        self.endpoint = IntegrationEndpoint(self.gateway)
        self.endpoint.register("POST", "/v1/tasks",
                               lambda principal, body: {"project": principal["project_id"],
                                                        "task": body["task"]})

    def test_signature_matches_gateway(self):
        now, nonce, digest = int(time.time()), "a" * 32, "b" * 64
        self.assertEqual(
            signature(self.secret, "cliner24", "POST", "/v1/tasks", now, nonce, digest),
            sign(self.secret, project_id="cliner24", method="POST", path="/v1/tasks",
                 timestamp=now, nonce=nonce, body_sha256=digest),
        )

    def test_canonical_body_is_stable(self):
        first = canonical({"b": 1, "a": {"z": 2, "y": [3, {"d": 4, "c": 5}]}})[0]
        second = canonical({"a": {"y": [3, {"c": 5, "d": 4}], "z": 2}, "b": 1})[0]
        self.assertEqual(first, second)
        self.assertEqual(first.decode("utf-8"),
                         '{"a":{"y":[3,{"c":5,"d":4}],"z":2},"b":1}')

    def test_reference_client_round_trip(self):
        client = IntegrationClient(
            "cliner24", self.secret,
            lambda envelope: (200, self.endpoint.handle(envelope)),
        )
        status, result = client.call("/v1/tasks", {"task": "synthetic"})
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"], {"project": "cliner24",
                                            "task": "synthetic"})


if __name__ == "__main__":
    unittest.main()
