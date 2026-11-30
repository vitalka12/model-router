import json
import os
import tempfile
import unittest
from pathlib import Path

from src.integration_gateway import GatewayDenied, IntegrationGateway, sign
from src.integration_transport import (
    IntegrationEndpoint, canonical_body, make_http_process, serve_named_pipe,
)


def _pipe_server(name, sid, directory, ready):
    gateway = IntegrationGateway(directory, clock=lambda: 1000)
    gateway.initialize()
    endpoint = IntegrationEndpoint(gateway, clock=lambda: 1000, rate_limit=10)
    serve_named_pipe(endpoint, name, sid, max_connections=1, ready=ready)


class TransportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory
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

    def test_05_real_http_loopback(self):
        import http.client
        import threading
        from src.integration_transport import serve_http

        server = serve_http(self.endpoint, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            self.assertEqual(server.server_address[0], "127.0.0.1")
            envelope = self.envelope(nonce="7" * 32)
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request("POST", "/v1/tasks", body=json.dumps(envelope),
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                payload = json.loads(response.read())
            finally:
                connection.close()
            self.assertEqual(response.status, 200)
            self.assertTrue(payload["ok"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    @unittest.skipUnless(os.name == "nt", "Windows named pipe required")
    def test_06_real_named_pipe_round_trip(self):
        import multiprocessing
        from uuid import uuid4

        import win32api
        import win32con
        import win32file
        import win32security

        from src.executor_ipc import _PIPE_CLIENT_ACCESS, _pipe_io

        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(),
                                               win32con.TOKEN_QUERY)
        try:
            sid = win32security.ConvertSidToStringSid(
                win32security.GetTokenInformation(token, win32security.TokenUser)[0])
        finally:
            token.Close()
        name = "model-router-owner-" + uuid4().hex
        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        process = context.Process(target=_pipe_server,
                                  args=(name, sid, self.directory.name, ready))
        process.start()
        try:
            self.assertTrue(ready.wait(10))
            client = win32file.CreateFile(
                "\\\\.\\pipe\\" + name, _PIPE_CLIENT_ACCESS, 0, None, 3, 0x40110000, None)
            try:
                envelope = self.envelope(nonce="9" * 32)
                _pipe_io(client, json.dumps(envelope).encode(), 5000, reading=False)
                response = _pipe_io(client, 65536, 5000, reading=True)
            finally:
                client.Close()
            payload = json.loads(response)
            self.assertEqual(payload["status"], 200)
            self.assertTrue(payload["ok"])
            process.join(10)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            process.close()
