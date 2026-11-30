
import base64
import tempfile
import unittest

from pathlib import Path
from unittest.mock import Mock, patch
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.finance import FinanceController
from src.provider_catalog import ProviderCatalog
from src.controller_service import ControllerService
from src.executor_service import ExecutorService
from src.shutdown import EmergencyShutdown

from src.ipc_protocol import (
    encode_message,
    decode_message,
    decode_response,
)


def _claim_and_wait(name, controller_pid, payload, claimed):
    import threading
    import win32api
    from src.controller_ipc import controller_transport

    process = win32api.OpenProcess(0x00101000, False, controller_pid)
    try:
        send = controller_transport(name, process)
        packet = encode_message("prepare", payload)
        prepared = decode_response(send(packet), decode_message(packet))
        packet = encode_message("claim", {"request_id": prepared["payload"]["request_id"],
                                          "request_base64": payload["request_base64"]})
        if decode_response(send(packet), decode_message(packet))["ok"]:
            claimed.set()
            threading.Event().wait()
    finally:
        process.Close()


class ControllerExecutorIntegrationTests(
    unittest.TestCase
):

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)

        self.db = DatabaseManager(
            str(Path(temporary.name) / "test.sqlite")
        )

        self.db.initialize(110000)

        self.finance = FinanceController(
            self.db, 110000
        )
        self.finance.set_paid_requests(True, 0)

        self.gateway = ApprovalGateway(
            self.db,
            self.finance,
            ttl_seconds=300,
        )

        self.catalog = ProviderCatalog(self.db)

        self.catalog.add_provider(
            "provider",
            "Provider",
            "builtin",
        )

        self.catalog.set_verified(
            "provider", "provider", True
        )

        self.catalog.set_provider_state(
            "provider", active=True
        )

        self.catalog.add_model(
            "model",
            "provider",
            "Model",
            "api",
            "L1",
            context_window_tokens=256,
            max_output_tokens=64,
        )

        self.catalog.set_verified(
            "model", "model", True
        )

        self.catalog.set_model_state(
            "model", active=True
        )

        self.controller = ControllerService(
            self.gateway
        )

        # Synthetic reference only.
        # No real DPAPI vault is accessed.
        reference_patch = patch.object(
            self.controller,
            "_key_reference",
            return_value="a" * 32,
        )

        reference_patch.start()
        self.addCleanup(reference_patch.stop)

        self.vault = Mock()

        self.vault.get_secret.return_value = (
            "synthetic-test-key"
        )

        self.executor = ExecutorService(
            self.controller.handle_packet,
            self.vault,
        )

    def fixture(
        self,
        ident="task-1",
        cost=60000,
        approved=True,
        request_bytes=b"exact request",
        estimated_usage=None,
    ):
        attempt = ident + "-attempt"

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO tasks(
                    task_id,
                    user_query_hash,
                    financial_date_msk
                )
                VALUES (?, 'fixture', ?)
                """,
                (
                    ident,
                    self.db._moscow_date_from_utc(
                        self.db._now_utc()
                    ),
                ),
            )

            conn.execute(
                """
                INSERT INTO task_attempts(
                    attempt_id,
                    task_id,
                    model_id,
                    provider_id
                )
                VALUES (?, ?, 'model', 'provider')
                """,
                (attempt, ident),
            )

        approval = self.gateway.create(
            task_id=ident,
            attempt_id=attempt,
            provider_id="provider",
            model_id="model",
            request_bytes=request_bytes,
            max_cost_kopecks=cost,
            estimated_usage=estimated_usage,
        )

        if approved:
            self.assertEqual(
                self.gateway.submit(approval),
                "pending",
            )

            self.assertEqual(
                self.gateway.decide(
                    approval, "approved"
                ),
                "approved",
            )

        return {
            "approval_id": approval,
            "task_id": ident,
            "attempt_id": attempt,
            "provider_id": "provider",
            "model_id": "model",
            "request_base64": base64.b64encode(
                request_bytes
            ).decode("ascii"),
            "amount_kopecks": cost,
        }

    def call(self, command, payload):
        packet = encode_message(command, payload)

        return decode_response(
            self.controller.handle_packet(packet),
            decode_message(packet),
        )

    def budget(self):
        return self.finance.get_budget()

    def test_metered_evidence_crosses_scoped_protocol_and_replay_is_idempotent(self):
        usage = {"tokens:input": 3, "tokens:output": 2, "tokens:cache_read": 1,
                 "tokens:reasoning": 1, "units:compute": 3}
        version = self.catalog.set_metered_tariff("model", {key: (1, 1) for key in usage})
        payload = self.fixture(cost=10, estimated_usage=usage)
        self.controller.approval_scope = payload["approval_id"]
        evidence = {"tariff_version": version, "usage": usage, "actual_cost_kopecks": 10}
        with patch.object(self.executor, "_simulate_result", return_value=evidence):
            result = self.executor.simulate(payload)
        self.assertEqual(result["status"], "simulated")
        settlement = {"request_id": result["request_id"], **evidence}
        self.assertTrue(self.call("settle_metered", settlement)["ok"])
        altered = {**settlement, "usage": {**usage, "tokens:input": 4, "units:compute": 2}}
        self.assertFalse(self.call("settle_metered", altered)["ok"])
        self.assertFalse(self.call("settle_metered", {**settlement, "request_id": "sim-other"})["ok"])
        self.assertEqual(self.budget()["spent_kopecks"], 10)

    def test_wrong_metered_tariff_version_keeps_reservation_uncertain(self):
        usage = {"tokens:input": 10}
        version = self.catalog.set_metered_tariff("model", {"tokens:input": (1, 1)})
        payload = self.fixture(cost=10, estimated_usage=usage)
        with patch.object(self.executor, "_simulate_result", return_value={
            "tariff_version": version + 1, "usage": usage, "actual_cost_kopecks": 10,
        }):
            result = self.executor.simulate(payload)
        self.assertEqual(result["status"], "uncertain")
        self.assertEqual(self.budget()["reserved_kopecks"], 10)
        self.assertEqual(self.budget()["spent_kopecks"], 0)

    def test_metered_ipc_rejects_invalid_usage_shapes(self):
        from src.ipc_protocol import ProtocolError

        for usage in ({"tokens:input": True}, {"tokens:input": -1}, {"input": 1},
                      {"tokens:item_" + str(i): 1 for i in range(33)}):
            with self.subTest(usage=usage), self.assertRaises(ProtocolError):
                encode_message("settle_metered", {
                    "request_id": "sim-test", "tariff_version": 1,
                    "usage": usage, "actual_cost_kopecks": 1,
                })

    def free_fixture(self, *, responses=False):
        policy = {
            "task_agents": {"free-task": "trusted-agent"},
            "agent_limits": {"trusted-agent": {"daily": 100}},
            "free_agent_limits": {"trusted-agent": {"day": (2, 256)}},
            "per_request_limit": 100,
            "provider_daily_limits": {},
            "model_daily_limits": {},
        }
        self.finance = FinanceController(self.db, financial_policy=policy)
        self.gateway = ApprovalGateway(self.db, self.finance)
        if responses:
            self.catalog.update_provider(
                "provider", name="Provider", protocol="openai_responses",
                base_url="https://example.com/v1",
            )
            self.catalog.set_verified("provider", "provider", True)
            self.catalog.set_verified("model", "model", True)
        self.catalog.set_tariff("model", [0] * 5)
        self.finance.free_quota.configure("model", "fixture", pool_rules={"minute": (1, 256)},
                                          model_rules={"day": (2, 256)})
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES ('free-task','fixture',?)",
                         (self.db._moscow_date_from_utc(self.db._now_utc()),))
            conn.execute("""INSERT INTO task_attempts(attempt_id,task_id,model_id,provider_id)
                            VALUES ('free-attempt','free-task','model','provider')""")
        return policy

    def issue_free_fixture(self, *, responses=False, stream=False):
        policy = self.free_fixture(responses=responses)
        self.controller = ControllerService(self.gateway, free_scope=True)
        from src.router import TaskRouter
        recommendation = TaskRouter(None, self.finance).recommend(
            "Synthetic task", task_id="free-task", tokens=(8, 8, 0, 0, 0), complexity_level="L1", streaming=stream,
        )
        self.assertEqual(recommendation["recommended_model_id"], "model")
        body, limit = b"synthetic", 16
        if responses:
            from src.model_adapters import build_text_request
            self.assertEqual(recommendation["protocol"], "openai_responses")
            body = build_text_request(recommendation["protocol"], "https://example.com/v1",
                                      "api", "synthetic", 16, stream=stream)["body"]
            limit = 192
        permit = self.controller.free.issue(task_id="free-task", attempt_id="free-attempt",
                                            model_id=recommendation["recommended_model_id"],
                                            provider_id="provider", request_bytes=body, token_limit=limit,
                                            expected_tariff_version=recommendation["tariff_version"])
        self.controller.approval_scope = permit
        fixture = {"request_id": "free-" + permit,
                   "request_base64": base64.b64encode(body).decode("ascii")}
        return policy, permit, fixture

    def test_free_scope_binds_exact_request_and_preserves_uncertain_usage(self):
        _, permit, fixture = self.issue_free_fixture()
        scope = fixture["request_id"]
        self.assertFalse(self.finance.free_quota.claim(scope))
        self.assertFalse(self.finance.free_quota.finish(scope, release=True))
        self.assertFalse(self.call("free_prepare", {**fixture, "request_id": "free-other"})["ok"])
        other = base64.b64encode(b"altered").decode("ascii")
        self.assertFalse(self.call("free_prepare", {**fixture, "request_base64": other})["ok"])
        self.assertTrue(self.call("free_prepare", fixture)["ok"])
        self.assertFalse(self.call("free_prepare", fixture)["ok"])
        self.assertTrue(self.call("free_claim", fixture)["ok"])
        self.assertFalse(self.call("free_claim", fixture)["ok"])
        self.assertFalse(self.call("free_release", {"request_id": scope})["ok"])
        self.controller.free.recover(permit)
        self.assertFalse(self.finance.free_quota.available("model", 1))
        evidence = {"request_id": scope, "actual_tokens": 9, "actual_cost_kopecks": 0}
        self.assertTrue(self.call("free_settle", evidence)["ok"])
        self.assertTrue(self.call("free_settle", evidence)["ok"])
        self.assertFalse(self.call("free_settle", {**evidence, "actual_tokens": 8})["ok"])
        self.assertEqual(self.budget()["spent_kopecks"], 0)

    def test_free_scope_refuses_changed_tariff_before_claim(self):
        _, permit, fixture = self.issue_free_fixture()
        self.assertTrue(self.call("free_prepare", fixture)["ok"])
        self.catalog.set_metered_tariff("model", {"tokens:input": (1, 1)})
        self.assertFalse(self.call("free_claim", fixture)["ok"])
        self.controller.free.recover(permit)
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT state FROM free_quota_operations").fetchone()[0], "released")

    def test_free_lost_claim_reply_never_runs_and_recovery_preserves_hold(self):
        _, permit, fixture = self.issue_free_fixture()

        def lose_claim(packet):
            response = self.controller.handle_packet(packet)
            if decode_message(packet)["command"] == "free_claim":
                raise OSError("Synthetic IPC disconnect")
            return response

        executor = ExecutorService(lose_claim, self.vault)
        with patch.object(executor, "_simulate_free_usage") as simulate:
            self.assertEqual(executor.simulate_free(fixture)["status"], "recovery_required")
            simulate.assert_not_called()
        self.controller.free.recover(permit)
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT state FROM free_quota_operations").fetchone()[0], "uncertain")

    def test_free_agent_quota_is_checked_before_atomic_hold(self):
        from src.approval import ApprovalConflict
        from src.free_execution import FreeExecution

        policy = self.free_fixture()
        policy["free_agent_limits"]["trusted-agent"] = {"minute": (1, 15)}
        finance = FinanceController(self.db, financial_policy=policy)
        free = FreeExecution(ApprovalGateway(self.db, finance))
        with self.assertRaises(ApprovalConflict):
            free.issue(task_id="free-task", attempt_id="free-attempt", model_id="model",
                       provider_id="provider", request_bytes=b"synthetic", token_limit=16)
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM free_quota_operations").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM free_permits").fetchone()[0], 0)

    def test_free_execution_crosses_windows_pipe_and_spends_no_money(self):
        self._assert_free_windows_pipe(responses=False)

    def test_free_cancel_before_claim_releases_quota(self):
        from threading import Event
        _, _, fixture = self.issue_free_fixture(responses=True, stream=True)
        cancel = Event()
        cancel.set()
        executor = ExecutorService(self.controller.handle_packet, self.vault)
        self.assertEqual(executor.simulate_free(fixture, cancel=cancel)["reason"], "cancelled")
        self.assertTrue(self.finance.free_quota.available("model", 1))

    def test_free_cancel_after_claim_holds_quota(self):
        from threading import Event
        _, _, fixture = self.issue_free_fixture(responses=True, stream=True)
        cancel = Event()

        def cancel_after_dispatch(packet):
            response = self.controller.handle_packet(packet)
            if decode_message(packet)["command"] == "free_claim":
                cancel.set()
            return response

        executor = ExecutorService(cancel_after_dispatch, self.vault)
        self.assertEqual(executor.simulate_free(fixture, cancel=cancel)["status"], "uncertain")
        self.assertFalse(self.finance.free_quota.available("model", 1))

    def test_scoped_transport_retry_after_persists_and_cannot_be_replayed(self):
        from datetime import timedelta
        from src.model_adapters import build_text_request
        from src.provider_transport import exchange_pinned
        from src.router import TaskRouter

        _, permit, fixture = self.issue_free_fixture(responses=True)
        operation = fixture["request_id"]
        event = {"request_id": operation, "http_status": 429, "delay_seconds": 20}
        self.assertFalse(self.call("retry_after", event)["ok"])
        self.assertFalse(self.call("retry_after", {**event, "request_id": "free-other"})["ok"])

        def synthetic_transport(_):
            endpoint = "https://example.com/v1"
            request = build_text_request("openai_responses", endpoint, "api", "synthetic", 16)
            return exchange_pinned("openai_responses", endpoint, request, lambda *_: ["8.8.8.8"])

        executor = ExecutorService(self.controller.handle_packet, self.vault)
        with patch("src.model_adapters.synthetic_responses_reply", side_effect=synthetic_transport), patch(
            "src.provider_transport.HTTPConnection.request"
        ) as send, patch("src.provider_transport.HTTPConnection.getresponse", return_value=Mock(
            status=429, getheader=Mock(return_value="20")
        )):
            self.assertEqual(executor.simulate_free(fixture)["reason"], "provider_cooldown")
            self.assertEqual(executor.simulate_free(fixture)["status"], "refused")
            send.assert_called_once()

        reloaded = DatabaseManager(self.db.db_path, time_source=self.db._time_source)
        with reloaded.transaction() as conn:
            until = conn.execute("SELECT until_utc FROM provider_cooldowns").fetchone()[0]
            self.assertEqual(conn.execute("SELECT state FROM free_quota_operations").fetchone()[0], "uncertain")
        self.assertFalse(self.call("retry_after", {**event, "delay_seconds": 3600})["ok"])
        with reloaded.transaction() as conn:
            self.assertEqual(conn.execute("SELECT until_utc FROM provider_cooldowns").fetchone()[0], until)
        router = TaskRouter(None, FinanceController(reloaded))
        bounds = {"tokens": (8, 8, 0, 0, 0), "complexity_level": "L1"}
        self.assertEqual(router.recommend("Synthetic task", **bounds)["excluded_candidates"][0]["reason"],
                         "provider_cooldown")
        with patch.object(self.db._time_source, "now_utc", return_value=self.db._now_utc() + timedelta(seconds=21)):
            self.assertEqual(router.recommend("Synthetic task", **bounds)["excluded_candidates"][0]["reason"],
                             "free_quota_unavailable")
        self.assertEqual(self.budget()["spent_kopecks"], 0)

    def test_responses_missing_evidence_retains_free_quota(self):
        _, _, fixture = self.issue_free_fixture(responses=True)
        executor = ExecutorService(self.controller.handle_packet, self.vault)
        with patch("src.model_adapters.synthetic_responses_reply", return_value=b'{"status":"completed"}'):
            self.assertEqual(executor.simulate_free(fixture)["status"], "uncertain")
        self.assertFalse(self.finance.free_quota.available("model", 1))
        self.assertEqual(self.budget()["spent_kopecks"], 0)

    def test_responses_adapter_substitution_is_not_executed(self):
        import json
        _, _, fixture = self.issue_free_fixture(responses=True)

        def change_adapter(packet):
            response = self.controller.handle_packet(packet)
            if decode_message(packet)["command"] == "free_claim":
                document = json.loads(response)
                document["payload"]["adapter"] = "builtin"
                return json.dumps(document).encode()
            return response

        executor = ExecutorService(change_adapter, self.vault)
        with patch.object(executor, "_simulate_free_usage") as builtin:
            self.assertEqual(executor.simulate_free(fixture)["status"], "uncertain")
            builtin.assert_not_called()

    def test_responses_free_execution_uses_registered_adapter_over_windows_pipe(self):
        self._assert_free_windows_pipe(responses=True)

    def test_distinct_trusted_agents_compete_for_one_free_pool_slot(self):
        from src.approval import ApprovalConflict
        policy = self.free_fixture()
        policy["task_agents"]["second-task"] = "second-agent"
        policy["agent_limits"]["second-agent"] = {"daily": 100}
        policy["free_agent_limits"]["second-agent"] = {"day": (2, 256)}
        finance = FinanceController(self.db, financial_policy=policy)
        service = ControllerService(ApprovalGateway(self.db, finance))
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES ('second-task','fixture',?)",
                         (self.db._moscow_date_from_utc(self.db._now_utc()),))
            conn.execute("""INSERT INTO task_attempts(attempt_id,task_id,model_id,provider_id)
                            VALUES ('second-attempt','second-task','model','provider')""")
        start = Barrier(2)

        def issue(job):
            start.wait(5)
            try:
                return service.free.issue(task_id=job[0], attempt_id=job[1], model_id="model",
                                          provider_id="provider", request_bytes=b"synthetic", token_limit=16)
            except ApprovalConflict:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            permits = list(workers.map(issue, (("free-task", "free-attempt"), ("second-task", "second-attempt"))))
        self.assertEqual(sum(permit is not None for permit in permits), 1)
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM free_quota_operations").fetchone()[0], 1)
            winner = conn.execute("SELECT agent_id FROM free_permits").fetchone()[0]
        self.assertEqual(winner, "trusted-agent" if permits[0] else "second-agent")

    def test_model_unavailable_after_route_never_reserves_quota(self):
        from src.approval import ApprovalConflict
        from src.router import TaskRouter
        self.free_fixture()
        quote = TaskRouter(None, self.finance).recommend(
            "Synthetic", task_id="free-task", tokens=(8, 8, 0, 0, 0), complexity_level="L1",
        )
        self.assertEqual(quote["recommended_model_id"], "model")
        self.catalog.set_model_state("model", active=False)
        with self.assertRaises(ApprovalConflict):
            ControllerService(self.gateway).free.issue(
                task_id="free-task", attempt_id="free-attempt", model_id=quote["recommended_model_id"],
                provider_id="provider", request_bytes=b"synthetic", token_limit=16,
                expected_tariff_version=quote["tariff_version"],
            )
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM free_quota_operations").fetchone()[0], 0)

    def test_concurrent_routing_decision_replay_and_stale_tariff(self):
        from src.approval import ApprovalConflict
        self.free_fixture()
        service = ControllerService(self.gateway)
        params = {"task_id": "free-task", "decision_id": "b" * 32, "tokens": (8, 8, 0, 0, 0),
                  "complexity_level": "L1"}
        barrier = Barrier(2)
        def recommend(_):
            barrier.wait(5)
            return service.recommend_trusted("synthetic fixture", **params)
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.map(recommend, range(2))
        self.assertEqual(first, second)
        self.catalog.set_metered_tariff("model", {"tokens:input": (0, 1)})
        with self.assertRaisesRegex(ApprovalConflict, "Tariff version changed"):
            service.free.issue(task_id="free-task", attempt_id="free-attempt", model_id="model",
                               provider_id="provider", request_bytes=b"synthetic", token_limit=16,
                               decision_id=params["decision_id"])
        denied = service.recommend_trusted("fixture", **{**params, "decision_id": "c" * 32})
        self.assertIsNone(denied["recommended_model_id"])
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM routing_decisions").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM free_quota_operations").fetchone()[0], 0)

    def test_trusted_routing_history_restarts_binds_permit_and_omits_prompt(self):
        import json
        import sqlite3
        from src.ipc_protocol import ProtocolError

        policy = self.free_fixture()
        first = ControllerService(self.gateway)
        decision_id = "a" * 32
        params = {"task_id": "free-task", "decision_id": decision_id, "tokens": (8, 8, 0, 0, 0),
                  "complexity_level": "L1"}
        decision = first.recommend_trusted("private fixture prompt", **params)
        restored = DatabaseManager(self.db.db_path, time_source=self.db._time_source)
        reloaded = ControllerService(ApprovalGateway(restored, FinanceController(restored, financial_policy=policy)))
        self.assertEqual(decision, reloaded.recommend_trusted("another prompt", **params))
        self.assertEqual(reloaded.finance.get_budget()["reserved_kopecks"], 0)
        with self.assertRaises(ProtocolError):
            encode_message("recommend_trusted", {"decision_id": decision_id})
        permit = reloaded.free.issue(task_id="free-task", attempt_id="free-attempt", model_id="model",
                                     provider_id="provider", request_bytes=b"synthetic", token_limit=16,
                                     decision_id=decision_id)
        with restored.transaction() as conn:
            row = conn.execute("SELECT agent_id,details FROM routing_decisions").fetchone()
            self.assertEqual(row["agent_id"], "trusted-agent")
            self.assertNotIn("private fixture prompt", row["details"])
            self.assertEqual(json.loads(row["details"])["recommended_model_id"], "model")
            link = conn.execute("SELECT operation_id FROM routing_decision_links").fetchone()[0]
            self.assertEqual(link, "free-" + permit)
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE routing_decisions SET agent_id='forged'")

    def test_stale_zero_tariff_quote_cannot_create_free_permit(self):
        from src.approval import ApprovalConflict
        from src.router import TaskRouter
        self.free_fixture()
        quote = TaskRouter(None, self.finance).recommend(
            "Synthetic", task_id="free-task", tokens=(8, 8, 0, 0, 0), complexity_level="L1",
        )
        self.catalog.set_metered_tariff("model", {"tokens:input": (0, 1)})
        with self.assertRaisesRegex(ApprovalConflict, "Tariff version changed"):
            ControllerService(self.gateway).free.issue(
                task_id="free-task", attempt_id="free-attempt", model_id="model", provider_id="provider",
                request_bytes=b"synthetic", token_limit=16, expected_tariff_version=quote["tariff_version"],
            )
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM free_quota_operations").fetchone()[0], 0)

    def test_sqlite_snapshot_restores_unsettled_quota_and_one_shot_permit(self):
        import sqlite3
        from contextlib import closing
        _, permit, fixture = self.issue_free_fixture(responses=True, stream=True)
        self.assertTrue(self.call("free_prepare", fixture)["ok"])
        self.assertTrue(self.call("free_claim", fixture)["ok"])
        restored_path = Path(self.db.db_path).with_name("restored.sqlite")
        with closing(self.db.connect()) as source, closing(sqlite3.connect(restored_path)) as snapshot:
            source.backup(snapshot)
        restored = DatabaseManager(str(restored_path))
        self.assertTrue(restored.check_integrity())
        self.assertEqual(restored.get_schema_version(), 9)
        finance = FinanceController(restored)
        controller = ControllerService(ApprovalGateway(restored, finance), approval_scope=permit, free_scope=True)
        controller.free.recover(permit)
        replay = ExecutorService(controller.handle_packet, self.vault).simulate_free(fixture)
        self.assertEqual(replay["status"], "refused")
        with restored.transaction() as conn:
            self.assertEqual(conn.execute("SELECT state FROM free_quota_operations").fetchone()[0], "uncertain")
        self.assertEqual(finance.get_budget()["spent_kopecks"], 0)

    def test_responses_sse_uses_protected_free_cycle(self):
        self._assert_free_windows_pipe(responses=True, stream=True)

    def test_sse_deadline_propagates_to_protected_quota_state(self):
        _, _, fixture = self.issue_free_fixture(responses=True, stream=True)
        executor = ExecutorService(self.controller.handle_packet, self.vault)
        with patch("time.monotonic", side_effect=[10, 10, 16]):
            self.assertEqual(executor.simulate_free(fixture)["status"], "uncertain")
        self.assertEqual(executor.simulate_free(fixture)["status"], "refused")
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT state FROM free_quota_operations").fetchone()[0], "uncertain")
        self.assertFalse(self.finance.free_quota.available("model", 1))

    def test_incomplete_responses_sse_holds_reserve_and_refuses_replay(self):
        _, _, fixture = self.issue_free_fixture(responses=True, stream=True)
        executor = ExecutorService(self.controller.handle_packet, self.vault)
        with patch("src.model_adapters.synthetic_responses_reply", return_value=b'{"status":"incomplete"}') as reply:
            self.assertEqual(executor.simulate_free(fixture)["status"], "uncertain")
            self.assertEqual(executor.simulate_free(fixture)["status"], "refused")
            reply.assert_called_once()
        self.assertFalse(self.finance.free_quota.available("model", 1))
        self.assertEqual(self.budget()["spent_kopecks"], 0)

    def _assert_free_windows_pipe(self, *, responses, stream=False):
        import multiprocessing
        import os
        from uuid import uuid4
        if os.name != "nt":
            self.skipTest("Windows named pipes required")
        import win32api
        import win32con
        import win32security
        from src.controller_ipc import controller_transport, serve_controller

        policy, permit, fixture = self.issue_free_fixture(responses=responses, stream=stream)
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
        finally:
            token.Close()
        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        name = "model-router-controller-" + uuid4().hex
        process = context.Process(target=serve_controller, args=(name, sid, self.db.db_path, ready),
                                  kwargs={"max_connections": 4, "approval_scope": permit,
                                          "free_scope": True, "financial_policy": policy})
        process.start()
        try:
            self.assertTrue(ready.wait(10))
            executor = ExecutorService(controller_transport(name, process.sentinel), self.vault)
            self.assertEqual(executor.simulate_free(fixture)["status"], "simulated")
            self.assertEqual(executor.simulate_free(fixture)["status"], "refused")
            self.vault.get_secret.assert_not_called()
            with self.db.transaction() as conn:
                row = conn.execute("SELECT state,actual_tokens FROM free_quota_operations").fetchone()
                self.assertEqual(tuple(row), ("used", 11 if responses else 9))
            self.assertEqual(self.budget()["spent_kopecks"], 0)
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            process.close()

    def test_01_full_zero_cost_cycle(self):
        payload = self.fixture()

        result = self.executor.simulate(payload)

        self.assertEqual(
            result["status"], "simulated"
        )

        self.assertEqual(
            self.budget()["spent_kopecks"], 0
        )

        self.assertEqual(
            self.budget()["reserved_kopecks"], 0
        )

        self.assertFalse(
            result["paid_execution_allowed"]
        )

    def test_02_known_synthetic_cost(self):
        payload = self.fixture()

        with patch.object(
            self.executor,
            "_simulate_result",
            return_value=15000,
        ):
            result = self.executor.simulate(payload)

        self.assertEqual(
            result["status"], "simulated"
        )

        self.assertEqual(
            self.budget()["spent_kopecks"], 15000
        )

        self.assertEqual(
            self.budget()["reserved_kopecks"], 0
        )

    def test_03_unapproved_request(self):
        payload = self.fixture(approved=False)

        result = self.executor.simulate(payload)

        self.assertEqual(
            result["status"], "refused"
        )

        self.assertEqual(
            self.budget()["reserved_kopecks"], 0
        )

        self.vault.get_secret.assert_not_called()

    def test_substituted_model_never_reserves_through_controller(self):
        payload = self.fixture()
        self.controller.approval_scope = payload["approval_id"]
        self.assertFalse(self.call("prepare", {**payload, "model_id": "other-model"})["ok"])
        self.assertEqual(self.budget()["reserved_kopecks"], 0)
        self.assertEqual(self.executor.simulate(payload)["status"], "simulated")

    def test_04_modified_request(self):
        payload = self.fixture()

        payload["request_base64"] = "eA=="

        result = self.executor.simulate(payload)

        self.assertEqual(
            result["status"], "refused"
        )

        self.assertEqual(
            self.budget()["reserved_kopecks"], 0
        )

    def test_05_approval_replay(self):
        payload = self.fixture()

        with patch.object(
            self.executor,
            "_simulate_result",
            return_value=10000,
        ) as execute:
            first = self.executor.simulate(payload)
            second = self.executor.simulate(payload)

        self.assertEqual(
            first["status"], "simulated"
        )

        self.assertNotEqual(
            second["status"], "simulated"
        )

        execute.assert_called_once()

        self.assertEqual(
            self.budget()["spent_kopecks"], 10000
        )

    def test_06_vault_failure_releases(self):
        payload = self.fixture()

        self.vault.get_secret.side_effect = (
            RuntimeError("synthetic failure")
        )

        result = self.executor.simulate(payload)

        self.assertEqual(
            result["status"], "refused"
        )

        self.assertEqual(
            self.budget()["reserved_kopecks"], 0
        )

        self.assertEqual(
            self.budget()["spent_kopecks"], 0
        )

    def test_07_unknown_cost_preserves_hold(self):
        payload = self.fixture()

        with patch.object(
            self.executor,
            "_simulate_result",
            return_value=None,
        ):
            result = self.executor.simulate(payload)

        self.assertEqual(
            result["status"], "uncertain"
        )

        self.assertEqual(
            self.budget()["reserved_kopecks"], 60000
        )

        self.assertTrue(
            self.budget()["financial_lock_active"]
        )

    def test_08_emergency_stop(self):
        payload = self.fixture()

        EmergencyShutdown(self.db).trigger()

        result = self.executor.simulate(payload)

        self.assertEqual(
            result["status"], "refused"
        )

        self.assertEqual(
            self.budget()["reserved_kopecks"], 0
        )

    def test_09_parallel_reservations(self):
        jobs = [
            self.fixture("first"),
            self.fixture("second"),
        ]

        barrier = Barrier(2)

        def prepare(payload):
            barrier.wait(timeout=5)

            return self.call(
                "prepare", payload
            )

        with ThreadPoolExecutor(
            max_workers=2
        ) as pool:
            results = list(
                pool.map(prepare, jobs)
            )

        self.assertEqual(
            sum(result["ok"] for result in results),
            1,
        )

        self.assertEqual(
            self.budget()["reserved_kopecks"], 60000
        )

    def test_10_duplicate_claim(self):
        payload = self.fixture()

        prepared = self.call("prepare", payload)

        self.assertTrue(prepared["ok"])

        claim = {
            "request_id": prepared["payload"][
                "request_id"
            ],
            "request_base64": payload[
                "request_base64"
            ],
        }

        first = self.call("claim", claim)
        second = self.call("claim", claim)

        self.assertTrue(first["ok"])
        self.assertFalse(second["ok"])

    def test_11_recovery_before_claim(self):
        payload = self.fixture()

        prepared = self.call("prepare", payload)

        self.assertTrue(prepared["ok"])

        self.finance.recover_simulations()

        self.assertEqual(
            self.budget()["reserved_kopecks"], 0
        )

        self.assertEqual(
            self.budget()["spent_kopecks"], 0
        )

    def test_12_recovery_after_claim(self):
        payload = self.fixture()

        prepared = self.call("prepare", payload)

        self.assertTrue(prepared["ok"])

        claimed = self.call(
            "claim",
            {
                "request_id": prepared["payload"][
                    "request_id"
                ],
                "request_base64": payload[
                    "request_base64"
                ],
            },
        )

        self.assertTrue(claimed["ok"])

        self.finance.recover_simulations()

        self.assertEqual(
            self.budget()["reserved_kopecks"], 60000
        )

        self.assertTrue(
            self.budget()["financial_lock_active"]
        )

    def test_13_settlement_replay(self):
        payload = self.fixture()

        prepared = self.call("prepare", payload)

        self.assertTrue(prepared["ok"])

        request_id = prepared["payload"][
            "request_id"
        ]

        claimed = self.call(
            "claim",
            {
                "request_id": request_id,
                "request_base64": payload[
                    "request_base64"
                ],
            },
        )

        self.assertTrue(claimed["ok"])

        settlement = {
            "request_id": request_id,
            "actual_cost_kopecks": 15000,
        }

        first = self.call("settle", settlement)

        self.assertTrue(first["ok"])

        self.call("settle", settlement)

        self.assertEqual(
            self.budget()["spent_kopecks"], 15000
        )

        self.assertEqual(
            self.budget()["reserved_kopecks"], 0
        )

    def test_14_operation_status(self):
        payload = self.fixture()

        prepared = self.call("prepare", payload)

        self.assertTrue(prepared["ok"])

        request_id = prepared["payload"][
            "request_id"
        ]

        status = self.call(
            "status",
            {"request_id": request_id},
        )

        self.assertTrue(status["ok"])

        self.assertEqual(
            status["payload"]["state"],
            "reserved",
        )

        claimed = self.call(
            "claim",
            {
                "request_id": request_id,
                "request_base64": payload[
                    "request_base64"
                ],
            },
        )

        self.assertTrue(claimed["ok"])

        status = self.call(
            "status",
            {"request_id": request_id},
        )

        self.assertTrue(status["ok"])

        self.assertEqual(
            status["payload"]["state"],
            "claimed",
        )

        settled = self.call(
            "settle",
            {
                "request_id": request_id,
                "actual_cost_kopecks": 1000,
            },
        )

        self.assertTrue(settled["ok"])

        status = self.call(
            "status",
            {"request_id": request_id},
        )

        self.assertTrue(status["ok"])

        self.assertEqual(
            status["payload"]["state"],
            "settled",
        )


    def test_windows_pipe_full_cycle_and_replay(self):
        self._assert_windows_pipe_cycle(metered=False)

    def test_windows_pipe_metered_cycle_and_replay(self):
        self._assert_windows_pipe_cycle(metered=True)

    def _assert_windows_pipe_cycle(self, *, metered):
        import multiprocessing
        import os
        from uuid import uuid4

        if os.name != "nt":
            self.skipTest("Windows named pipes required")
        import win32api
        import win32con
        import win32security

        from src.controller_ipc import controller_transport, serve_controller
        from src.executor_vault import ExecutorVault
        from src.secret_store import SecretStore

        directory = Path(self.db.db_path).parent / "test-vault"
        SecretStore(db=self.db, directory=directory).save_secret("provider", "synthetic-pipe-key")
        evidence = 0
        if metered:
            import json
            from src.model_adapters import build_text_request, responses_usage
            request = build_text_request("openai_responses", "https://example.com/v1", "fixture", "Synthetic", 16)
            raw_reply = json.dumps({"status": "completed", "usage": {
                "input_tokens": 3, "output_tokens": 2, "total_tokens": 5,
                "input_tokens_details": {"cached_tokens": 1, "cache_write_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 1},
            }}).encode()
            usage = responses_usage(raw_reply)
            version = self.catalog.set_metered_tariff("model", {key: (1, 1) for key in usage})
            evidence = {"tariff_version": version, "usage": usage, "actual_cost_kopecks": 5}
            payload = self.fixture(cost=5, estimated_usage=usage, request_bytes=request["body"])
        else:
            payload = self.fixture()
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
        finally:
            token.Close()

        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        name = "model-router-controller-" + uuid4().hex
        process = context.Process(target=serve_controller, args=(name, sid, self.db.db_path, ready),
                                  kwargs={"max_connections": 4, "approval_scope": payload["approval_id"]})
        process.start()
        try:
            self.assertTrue(ready.wait(10))
            executor = ExecutorService(controller_transport(name, process.sentinel), ExecutorVault(directory))
            with patch.object(executor, "_simulate_result", return_value=evidence):
                result = executor.simulate(payload)
            self.assertEqual(result["status"], "simulated")
            self.assertFalse(result["paid_execution_allowed"])
            self.assertNotIn("synthetic-pipe-key", str(result))
            self.assertEqual(executor.simulate(payload)["status"], "refused")
            self.assertEqual(self.gateway.get_approval_status(payload["approval_id"])["status"], "used")
            budget = self.budget()
            self.assertEqual((budget["spent_kopecks"], budget["reserved_kopecks"]), (5 if metered else 0, 0))
            process.join(10)
            self.assertEqual(process.exitcode, 0)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            process.close()


    def test_missing_key_reference_keeps_approval_unused(self):
        self.reference_patch.stop() if hasattr(self, "reference_patch") else None
        controller = ControllerService(self.gateway)
        payload = self.fixture()
        packet = encode_message("prepare", payload)
        response = decode_response(controller.handle_packet(packet), decode_message(packet))
        self.assertFalse(response["ok"])
        self.assertEqual(self.gateway.get_approval_status(payload["approval_id"])["status"], "approved")
        self.assertEqual(self.budget()["reserved_kopecks"], 0)

    def test_controller_process_restart_recovers_claim_without_resending(self):
        self._assert_recovery_after_process_exit(crash_executor=False)

    def test_executor_process_death_recovers_claim_without_resending(self):
        self._assert_recovery_after_process_exit(crash_executor=True)

    def _assert_recovery_after_process_exit(self, *, crash_executor):
        import multiprocessing
        import os
        from uuid import uuid4

        if os.name != "nt":
            self.skipTest("Windows named pipes required")
        import win32api
        import win32con
        import win32security
        from src.controller_ipc import controller_transport, serve_controller
        from src.secret_store import SecretStore

        directory = Path(self.db.db_path).parent / "recovery-vault"
        SecretStore(db=self.db, directory=directory).save_secret("provider", "synthetic-recovery-key")
        payload = self.fixture()
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
        finally:
            token.Close()
        context = multiprocessing.get_context("spawn")

        def start(recover):
            ready = context.Event()
            name = "model-router-controller-" + uuid4().hex
            process = context.Process(target=serve_controller, args=(name, sid, self.db.db_path, ready),
                                      kwargs={"max_connections": 4, "approval_scope": payload["approval_id"],
                                              "recover": recover})
            process.start()
            self.addCleanup(stop, process)
            self.assertTrue(ready.wait(10))
            return process, name, controller_transport(name, process.sentinel)

        def stop(process):
            if process.is_alive():
                process.terminate()
                process.join(5)

        def call(transport, command, data):
            packet = encode_message(command, data)
            return decode_response(transport(packet), decode_message(packet))

        process, name, send = start(False)
        request_id = "sim-" + payload["approval_id"]
        claim = {"request_id": request_id, "request_base64": payload["request_base64"]}
        if crash_executor:
            claimed = context.Event()
            executor = context.Process(target=_claim_and_wait, args=(name, process.pid, payload, claimed))
            executor.start()
            self.addCleanup(stop, executor)
            self.assertTrue(claimed.wait(10))
            stop(executor)
        else:
            prepared = call(send, "prepare", payload)
            self.assertEqual(prepared["payload"]["request_id"], request_id)
            self.assertTrue(call(send, "claim", claim)["ok"])
        stop(process)
        _, _, send = start(True)
        status = call(send, "status", {"request_id": request_id})
        self.assertEqual(status["payload"]["state"], "uncertain")
        self.assertFalse(call(send, "claim", claim)["ok"])
        self.assertTrue(self.budget()["financial_lock_active"])
        self.assertEqual(self.budget()["reserved_kopecks"], 60000)

    def test_executor_pinned_transport_fixture_has_no_retry_or_inferred_cost(self):
        from src.model_adapters import build_text_request, parse_text_reply
        from src.provider_transport import exchange_pinned

        endpoint = "https://example.com/v1"
        request = build_text_request("openai_compatible", endpoint, "fixture", "synthetic prompt", 8)
        payload = self.fixture(request_bytes=request['body'])
        sock = Mock()
        sock.getpeername.return_value = ("8.8.8.8", 443)
        tls = Mock()
        tls.wrap_socket.return_value = sock
        http = Mock(status=200, length=0)
        http.read.return_value = b'{"choices":[{"message":{"content":"synthetic response"}}]}'
        resolver = Mock(return_value=["8.8.8.8"])

        def receive_without_cost(authorized_bytes):
            self.assertEqual(authorized_bytes, request["body"])
            reply = exchange_pinned("openai_compatible", endpoint, {**request, "body": authorized_bytes}, resolver)
            self.assertEqual(parse_text_reply("openai_compatible", reply)["trust"], "untrusted")
            return None

        with patch.object(self.executor, "_simulate_result", side_effect=receive_without_cost) as run, patch(
            "src.provider_transport.socket.socket", return_value=sock
        ), patch("src.provider_transport.ssl.create_default_context", return_value=tls), patch(
            "src.provider_transport.HTTPConnection.getresponse", return_value=http
        ):
            result = self.executor.simulate(payload)
            self.assertEqual(result["status"], "uncertain")
            self.assertFalse(result["paid_execution_allowed"])
            self.assertEqual(self.executor.simulate(payload)["status"], "refused")
            run.assert_called_once()
        sock.connect.assert_called_once_with(("8.8.8.8", 443))
        resolver.assert_called_once_with("example.com", 443)
        self.assertEqual(self.budget()["reserved_kopecks"], 60000)
        self.assertTrue(self.budget()["financial_lock_active"])

if __name__ == "__main__":
    unittest.main()
