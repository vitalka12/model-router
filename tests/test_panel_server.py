import unittest

from fastapi.testclient import TestClient
from panel.server import create_app


class TestPanelServer(unittest.TestCase):

    def setUp(self):
        self.client = TestClient(
            create_app(),
            base_url="http://127.0.0.1:8765",
            client=("127.0.0.1", 50000),
        )
        self.addCleanup(self.client.close)

    def test_home(self):
        response = self.client.get("/", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/login")

        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        self.assertIn("MODEL ROUTER", response.text)

    def test_health(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["panel_status"], "running")
        self.assertFalse(data["paid_requests_allowed"])
        self.assertFalse(data["management_enabled"])

    def test_invalid_host(self):
        response = self.client.get(
            "/", headers={"Host": "example.com"}
        )
        self.assertEqual(response.status_code, 403)

    def test_external_client(self):
        with TestClient(
            create_app(),
            base_url="http://127.0.0.1:8765",
            client=("192.168.1.20", 50000),
        ) as client:
            self.assertEqual(client.get("/").status_code, 403)

    def test_invalid_origin(self):
        response = self.client.post(
            "/login", headers={"Origin": "https://example.com"}
        )
        self.assertEqual(response.status_code, 403)

    def test_write_operations_disabled(self):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            response = self.client.request(method, "/")
            self.assertEqual(response.status_code, 405)

    def test_api_docs_disabled(self):
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertEqual(
                self.client.get(path).status_code, 404
            )

    def test_security_headers(self):
        response = self.client.get("/")
        self.assertEqual(
            response.headers["X-Frame-Options"], "DENY"
        )
        self.assertEqual(
            response.headers["Cache-Control"], "no-store"
        )
        self.assertIn(
            "frame-ancestors 'none'",
            response.headers["Content-Security-Policy"],
        )

    def test_static_css(self):
        response = self.client.get("/static/css/main.css")
        self.assertEqual(response.status_code, 200)
        self.assertIn("background", response.text)


    def test_management_unavailable(self):
        for path in (
            "/finance",
            "/approvals", "/settings",
        ):
            with self.subTest(path=path):
                self.assertEqual(
                    self.client.get(
                        path, follow_redirects=False
                    ).status_code, 404
                )

        response = self.client.get(
            "/providers", follow_redirects=False
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"], "/login"
        )

        for method in ("POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                response = self.client.request(
                    method,
                    "/providers",
                    headers={
                        "Origin": "http://127.0.0.1:8765"
                    },
                )
                self.assertEqual(response.status_code, 405)

        health = self.client.get("/health").json()

        self.assertFalse(health["management_enabled"])
        self.assertFalse(health["paid_requests_allowed"])



if __name__ == "__main__":
    unittest.main()




