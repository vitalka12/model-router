import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from panel.auth import COOKIE_NAME, OwnerAuth, PASSWORD_HASHER
from panel.catalog_management import CatalogManagementService
from panel.server import create_app
from src.database import DatabaseManager
from src.owner_ipc import OwnerService
from src.secret_store import SecretStore

ORIGIN = "http://127.0.0.1:8765"
PROVIDER = "deepseek"


class PanelKeyTests(unittest.TestCase):
    PASSWORD = "Panel-key-test-password-123"

    @classmethod
    def setUpClass(cls):
        cls.password_hash = PASSWORD_HASHER.hash(cls.PASSWORD)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "router.sqlite3"
        DatabaseManager(str(self.db_path)).initialize(110000)
        CatalogManagementService(str(self.db_path)).create_provider(
            PROVIDER, "DeepSeek", "openai_compatible", "https://api.deepseek.com")
        password_path = self.root / "owner.hash"
        password_path.write_text(self.password_hash, encoding="ascii")
        self.auth = OwnerAuth(password_path)
        self.service = OwnerService(str(self.db_path))
        self.app = create_app(auth=self.auth,
                              owner_transport=self.service.handle_packet)
        self.client = TestClient(self.app, base_url=ORIGIN,
                                 client=("127.0.0.1", 50000))
        self.addCleanup(self.client.close)
        token, result = self.auth.login(self.PASSWORD)
        self.assertEqual(result, "success")
        self.csrf = self.auth.get_session(token).csrf_token
        self.client.cookies.set(COOKIE_NAME, token)

    def store(self):
        return SecretStore("dpapi", db=DatabaseManager(str(self.db_path)),
                           directory=self.root / "key-vault")

    def post(self, data):
        payload = {"csrf_token": self.csrf, "provider_id": PROVIDER, **data}
        return self.client.post("/providers/key", data=payload,
                                headers={"Origin": ORIGIN},
                                follow_redirects=False)

    def test_01_html_form_saves_reveals_nothing(self):
        page = self.client.get("/providers/key", params={"provider_id": PROVIDER})
        self.assertEqual(page.status_code, 200)
        for fragment in ('name="provider_id"', 'name="key"', 'name="replace"',
                         'name="confirmed"', 'value="deepseek"',
                         'Self-test хранилища: успешно', 'Vault доступен для записи: да'):
            self.assertIn(fragment, page.text)
        key = "sk-test-panel-fixture-1"
        response = self.client.post("/providers/key", data={
            "csrf_token": self.csrf, "provider_id": PROVIDER,
            "key": key, "confirmed": "1",
        }, headers={"Origin": ORIGIN}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(key, response.text)
        self.assertEqual(self.store().get_secret(PROVIDER), key)
        page = self.client.get("/providers/key", params={"provider_id": PROVIDER})
        self.assertIn("Ключ зарегистрирован", page.text)
        self.assertNotIn(key, page.text)

    def test_02_duplicate_and_replace_diagnostics(self):
        key = "sk-test-panel-fixture-2"
        self.assertEqual(self.post({"key": key, "replace": "",
                                    "confirmed": "1"}).status_code, 303)
        duplicate = self.post({"key": "sk-test-another", "replace": "",
                               "confirmed": "1"})
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn("уже сохранён", duplicate.text)
        self.assertNotIn("sk-test-another", duplicate.text)
        replaced = self.post({"key": "sk-test-replacement", "replace": "1",
                              "confirmed": "1"})
        self.assertEqual(replaced.status_code, 303)
        self.assertEqual(self.store().get_secret(PROVIDER), "sk-test-replacement")

    def test_03_invalid_key_is_reported_without_echo(self):
        bad = "sk-test-bad key"
        response = self.post({"key": bad, "replace": "", "confirmed": "1"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("пробелы", response.text)
        self.assertIn("<!DOCTYPE html>", response.text)
        self.assertNotIn(bad, response.text)
        self.assertEqual(self.store().provider_key_status(PROVIDER)["status"], "absent")

    def test_04_dpapi_unavailable_is_explicit(self):
        with patch.object(SecretStore, "is_available", return_value=False):
            response = self.post({"key": "sk-test-no-dpapi", "replace": "",
                                  "confirmed": "1"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("хранилище", response.text); self.assertIn("недоступ", response.text)
        self.assertNotIn("sk-test-no-dpapi", response.text)

    def test_05_missing_confirmation_and_provider(self):
        response = self.client.post("/providers/key", data={
            "csrf_token": self.csrf, "provider_id": PROVIDER,
            "key": "sk-test-x", "replace": "",
        }, headers={"Origin": ORIGIN})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Форма отправлена неполностью", response.text)
        response = self.client.post("/providers/key", data={
            "csrf_token": "wrong", "provider_id": PROVIDER,
            "key": "sk-test-x", "replace": "", "confirmed": "1",
        }, headers={"Origin": ORIGIN})
        self.assertEqual(response.status_code, 403)

    def test_07_dpapi_delete_round_trip(self):
        key = "sk-test-delete-roundtrip"
        self.assertEqual(self.post({"key": key, "replace": "",
                                    "confirmed": "1"}).status_code, 303)
        store = self.store()
        self.assertEqual(store.get_secret(PROVIDER), key)
        store.delete_secret(PROVIDER)
        self.assertEqual(store.provider_key_status(PROVIDER)["status"], "absent")
        self.assertEqual(list((self.root / "key-vault").glob("*.dpapi")), [])
        page = self.client.get("/providers/key", params={"provider_id": PROVIDER})
        self.assertIn("Ключ не зарегистрирован", page.text)
        self.assertNotIn(key, page.text)

    def test_06_optional_checkboxes_from_browser(self):
        response = self.client.post("/activity/employees/create", data={
            "csrf_token": self.csrf, "project_id": "cliner24",
            "agent_id": "panel_agent", "role": "director", "parent_id": "",
            "models": "", "tools": "", "budget": "0", "ttl": "",
            "confirmed": "1",
        }, headers={"Origin": ORIGIN}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        auto = self.client.post("/activity/executor/auto", data={
            "csrf_token": self.csrf, "confirmed": "1",
        }, headers={"Origin": ORIGIN}, follow_redirects=False)
        self.assertEqual(auto.status_code, 303)
        self.assertFalse(self.service.services["runner"].status()["auto_recover"])

    def test_08_form_delete_round_trip(self):
        key = "sk-test-form-delete"
        self.assertEqual(self.post({"key": key, "replace": "",
                                    "confirmed": "1"}).status_code, 303)
        response = self.client.post("/providers/key/delete", data={
            "csrf_token": self.csrf, "provider_id": PROVIDER, "confirmed": "1",
        }, headers={"Origin": ORIGIN}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.store().provider_key_status(PROVIDER)["status"], "absent")
        page = self.client.get("/providers/key", params={"provider_id": PROVIDER})
        self.assertIn("Ключ не зарегистрирован", page.text)
        self.assertNotIn("Удалить ключ из DPAPI", page.text)
        self.assertNotIn(key, page.text)

    def test_09_raw_browser_encoding_without_replace(self):
        key = "sk-test-browser-raw"
        body = urlencode({"csrf_token": self.csrf, "provider_id": PROVIDER,
                          "key": key, "confirmed": "1"}).encode("ascii")
        response = self.client.post(
            "/providers/key", content=body,
            headers={"Origin": ORIGIN,
                     "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
            follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(key, response.text)
        self.assertEqual(self.store().get_secret(PROVIDER), key)

    def test_10_plain_errors_are_panel_pages(self):
        response = self.client.post("/activity/employees/create", data={
            "csrf_token": "wrong", "project_id": "cliner24",
            "agent_id": "x", "role": "agent", "parent_id": "", "models": "",
            "tools": "", "budget": "0", "ttl": "", "confirmed": "1",
        }, headers={"Origin": ORIGIN})
        self.assertEqual(response.status_code, 403)
        self.assertIn("<!DOCTYPE html>", response.text)
        self.assertIn("Invalid CSRF token", response.text)
        self.assertIn('href="/activity/employees"', response.text)

    def test_06_key_not_in_logs_or_reports(self):
        key = "sk-test-log-private"
        self.post({"key": key, "replace": "", "confirmed": "1"})
        status = self.service.provider_key_status(PROVIDER)
        encoded = json.dumps(status)
        self.assertNotIn(key, encoded)
        self.assertNotIn("sk-", encoded)


if __name__ == "__main__":
    unittest.main()
