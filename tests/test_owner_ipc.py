import json
import os
import multiprocessing
from pathlib import Path
import tempfile
import time
import unittest
from uuid import uuid4

from src.database import DatabaseManager
from src.owner_ipc import OwnerChannelUnavailable, OwnerClient, OwnerService, owner_transport, serve_owner


class OwnerIPCTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(Path(directory.name) / "owner.sqlite")
        DatabaseManager(self.path).initialize(110000)
        self.service = OwnerService(self.path)

    def packet(self, group, method, args=(), kwargs=None):
        return json.dumps({"v": 1, "nonce": uuid4().hex, "issued": int(time.time()),
                           "group": group, "method": method, "args": args, "kwargs": kwargs or {}}).encode()

    def test_command_allowlist_and_correlation(self):
        for group, method, args in (("keys", "get_secret", ("target",)),
                                    ("finance", "reserve", (10,)),
                                    ("shutdown", "trigger", ())):
            reply = json.loads(self.service.handle_packet(self.packet(group, method, args)))
            self.assertFalse(reply["ok"])
        self.assertIsNone(self.service.handle_packet(b'{"v":1,"v":1}'))
        client = OwnerClient(lambda _: b'{"v":1,"nonce":"other","ok":true,"value":null}')
        with self.assertRaises(OwnerChannelUnavailable):
            client.group("finance").get_budget()

    def test_mutation_replay_is_denied_after_restart(self):
        packet = self.packet("shutdown", "trigger", (0,))
        first = json.loads(self.service.handle_packet(packet))
        self.assertTrue(first["ok"])
        new_process_state = OwnerService(self.path)
        repeated = json.loads(new_process_state.handle_packet(packet))
        self.assertFalse(repeated["ok"])
        self.assertEqual(repeated["value"], "CatalogConflictError")
        self.assertTrue(new_process_state.services["shutdown"].is_stopped())

    def test_limit_has_ceiling_and_expected_state(self):
        client = OwnerClient(self.service.handle_packet).group("finance")
        day = client.get_budget()["financial_date_msk"]
        self.assertEqual(client.set_daily_limit(day, 110000, 90000)["limit_kopecks"], 90000)
        with self.assertRaises(ValueError):
            client.set_daily_limit(day, 90000, 110001)
        from panel.catalog_management import CatalogConflictError
        with self.assertRaises(CatalogConflictError):
            client.set_daily_limit(day, 110000, 80000)
        self.assertEqual(client.get_budget()["limit_kopecks"], 90000)

    def test_employee_domain_errors_survive_owner_channel(self):
        from src.agent_runtime import AgentConflictError, AgentRoleError
        employees = OwnerClient(self.service.handle_packet).group("employees")
        created = employees.create("cliner24", "anna", "Главный ИИ-диспетчер CLINER24.RU",
                                   models=["deepseek-flash"], budget_kopecks=500)
        self.assertEqual(created["role"], "Главный ИИ-диспетчер CLINER24.RU")
        self.assertEqual(created["models"], ["deepseek-flash"])
        with self.assertRaises(AgentConflictError):
            employees.create("cliner24", "anna", "Повтор")
        with self.assertRaises(AgentRoleError):
            employees.create("cliner24", "other", " ")

    def test_employee_and_timeweb_owner_commands(self):
        client = OwnerClient(self.service.handle_packet)
        employees = client.group("employees")
        employees.memory_save("cliner24", "project", "shared fact")
        self.assertEqual(employees.memory_list("cliner24", "project")[0]["content"], "shared fact")
        message = employees.send_owner_message("cliner24", "group", "hello team")
        self.assertEqual(message["recipient"], "group")
        self.assertEqual(employees.chat("cliner24")[0]["body"], "hello team")
        view = employees.status("cliner24")
        self.assertIn("messages", view)
        self.assertIn("stats", view)
        timeweb = client.group("timeweb").status()
        self.assertTrue(timeweb["synthetic"])
        self.assertIn("comparison", timeweb)

    @unittest.skipUnless(os.name == "nt", "Windows named pipes")
    def test_real_owner_pipe_round_trip(self):
        import win32api
        import win32con
        import win32security

        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = win32security.ConvertSidToStringSid(
                win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            )
        finally:
            token.Close()
        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        name = "model-router-owner-" + uuid4().hex
        process = context.Process(target=serve_owner, args=(name, sid, self.path, ready),
                                  kwargs={"max_connections": 1})
        process.start()
        try:
            self.assertTrue(ready.wait(10))
            command = OwnerClient(owner_transport(name, process.sentinel)).group("finance")
            self.assertEqual(command.get_budget()["limit_kopecks"], 110000)
            process.join(5)
            self.assertEqual(process.exitcode, 0)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            process.close()

    def test_executor_and_owner_namespaces_are_distinct(self):
        from src.controller_ipc import controller_transport
        with self.assertRaises(ValueError):
            controller_transport("model-router-owner-" + "a" * 32, object())
        with self.assertRaises(ValueError):
            owner_transport("model-router-controller-" + "a" * 32, object())


    @unittest.skipUnless(os.name == "nt", "Windows named pipes")
    def test_real_owner_pipe_refuses_unlisted_sid(self):
        import pywintypes

        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        name = "model-router-owner-" + uuid4().hex
        process = context.Process(target=serve_owner, args=(name, "S-1-5-7", self.path, ready),
                                  kwargs={"max_connections": 1})
        process.start()
        try:
            self.assertTrue(ready.wait(10))
            with self.assertRaises(pywintypes.error) as caught:
                owner_transport(name, process.sentinel)(self.packet("shutdown", "trigger", (0,)))
            self.assertEqual(caught.exception.winerror, 5)
            self.assertFalse(self.service.services["shutdown"].is_stopped())
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            process.close()

    def test_synthetic_config_keeps_routing_offline(self):
        from router_mcp.config import RouterConfig
        configuration = RouterConfig.load(str(Path(__file__).resolve().parents[1] / "config" / "config.synthetic.yaml"))
        self.assertFalse(configuration.paid_requests_allowed)
        self.assertTrue(configuration.required_for_paid)
        self.assertEqual(configuration.panel_host, "127.0.0.1")
        self.assertEqual((configuration.providers, configuration.models), ([], []))


    @unittest.skipUnless(os.name == "nt", "Windows named pipes")
    def test_panel_requests_use_named_pipe_without_sqlite_client(self):
        import win32api
        import win32con
        import win32security
        from fastapi.testclient import TestClient
        from panel.auth import COOKIE_NAME, OwnerAuth, PASSWORD_HASHER
        from panel.server import create_app
        from unittest.mock import patch

        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = win32security.ConvertSidToStringSid(
                win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            )
        finally:
            token.Close()
        password = "Synthetic-owner-fixture-123"
        password_path = Path(self.path).with_name("test-owner.hash")
        password_path.write_text(PASSWORD_HASHER.hash(password), encoding="ascii")
        auth = OwnerAuth(password_path)
        session, result = auth.login(password)
        self.assertEqual(result, "success")
        csrf = auth.get_session(session).csrf_token
        origin = "http://127.0.0.1:8765"
        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        name = "model-router-owner-" + uuid4().hex
        process = context.Process(target=serve_owner, args=(name, sid, self.path, ready),
                                  kwargs={"max_connections": 3})
        process.start()
        try:
            self.assertTrue(ready.wait(10))
            day = self.service.get_budget()["financial_date_msk"]
            with patch.object(DatabaseManager, "connect", side_effect=AssertionError("panel opened SQLite")):
                app = create_app(auth=auth, owner_transport=owner_transport(name, process.sentinel))
                with TestClient(app, base_url=origin, client=("127.0.0.1", 50000)) as client:
                    client.cookies.set(COOKIE_NAME, session)
                    self.assertEqual(client.get("/activity/finance").status_code, 200)
                    form = {"csrf_token": csrf, "financial_date": day, "expected_limit": "110000",
                            "new_limit": "90000", "confirmed": "1"}
                    response = client.post("/activity/settings/limit", data=form,
                                           headers={"Origin": origin}, follow_redirects=False)
                    self.assertEqual(response.status_code, 303)
                    self.assertIn("900", client.get("/activity/settings").text)
            process.join(5)
            self.assertEqual(process.exitcode, 0)
            self.assertEqual(self.service.get_budget()["limit_kopecks"], 90000)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            process.close()

    def test_executor_protocol_rejects_owner_decision_envelope(self):
        from src.approval import ApprovalGateway
        from src.controller_service import ControllerService
        from src.ipc_protocol import ProtocolError

        executor_channel = ControllerService(ApprovalGateway(self.service.db, self.service.finance))
        with self.assertRaises(ProtocolError):
            executor_channel.handle_packet(self.packet("approvals", "decide", ("fixture", "approved")))
