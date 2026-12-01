import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.finance import FinanceController
from src.provider_catalog import ProviderCatalog
from src.shutdown import EmergencyShutdown, StaleShutdownState


class ApprovalGatewayTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = DatabaseManager(str(Path(temporary.name) / "test.sqlite"))
        self.db.initialize(110000)
        self.finance = FinanceController(self.db, 110000)
        self.finance.set_paid_requests(True, 0)
        self.gateway = ApprovalGateway(self.db, self.finance, ttl_seconds=30)
        self.catalog = ProviderCatalog(self.db)
        self.catalog.add_provider("provider", "Provider", "builtin")
        self.catalog.set_verified("provider", "provider", True)
        self.catalog.set_provider_state("provider", active=True)
        self.catalog.add_model("model", "provider", "Model", "api", "L1")
        self.catalog.set_verified("model", "model", True)
        self.catalog.set_model_state("model", active=True)

    def fixture(self, ident, cost=60000, **metering):
        payload = dict(task_id=ident, attempt_id=ident + "-attempt", provider_id="provider",
                       model_id="model", request_bytes=b"exact request")
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) VALUES (?, 'fixture', ?)",
                (ident, self.db._moscow_date_from_utc(self.db._now_utc())),
            )
            connection.execute(
                "INSERT INTO task_attempts(attempt_id,task_id,model_id,provider_id) VALUES (?,?,'model','provider')",
                (payload["attempt_id"], ident),
            )
        approval = self.gateway.create(**payload, max_cost_kopecks=cost, **metering)
        return approval, dict(payload, amount_kopecks=cost)

    def approve(self, approval):
        self.assertEqual(self.gateway.submit(approval), "pending")
        self.assertEqual(self.gateway.decide(approval, "approved"), "approved")

    def test_lifecycle_and_exact_payload_binding(self):
        approval, payload = self.fixture("first")
        self.assertEqual(self.gateway.get_approval_status(approval)["status"], "created")
        self.approve(approval)
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)
        for key, value in (("request_bytes", b"altered"), ("attempt_id", "other"), ("amount_kopecks", 60001)):
            self.assertEqual(self.gateway.reserve_simulation(approval, **{**payload, key: value})["reason"], "binding_mismatch")
        result = self.gateway.reserve_simulation(approval, **payload)
        self.assertTrue(result["reserved"])
        self.assertFalse(result["execution_allowed"])
        self.assertEqual(self.gateway.reserve_simulation(approval, **payload)["reason"], "used")
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 60000)

    def test_parallel_approvals_cannot_overbook_budget(self):
        jobs = [self.fixture(ident) for ident in ("first", "second")]
        for approval, _ in jobs:
            self.approve(approval)
        barrier = Barrier(2)

        def reserve(job):
            approval, payload = job
            barrier.wait(timeout=5)
            return self.gateway.reserve_simulation(approval, **payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, jobs))
        self.assertEqual(sum(result["reserved"] for result in results), 1)
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 60000)

    def test_controller_limits_share_reservation_transaction(self):
        self.finance = FinanceController(
            self.db, per_request_limit=50000,
            provider_daily_limits={"provider": 100000},
            model_daily_limits={"model": 60000},
        )
        self.gateway = ApprovalGateway(self.db, self.finance)
        large, large_payload = self.fixture("large", 50001)
        self.approve(large)
        self.assertEqual(self.gateway.reserve_simulation(large, **large_payload)["reason"],
                         "request_limit")
        jobs = [self.fixture(ident, 40000) for ident in ("small-a", "small-b")]
        for approval, _ in jobs:
            self.approve(approval)
        barrier = Barrier(2)

        def reserve(job):
            approval, payload = job
            barrier.wait(timeout=5)
            return self.gateway.reserve_simulation(approval, **payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, jobs))
        self.assertEqual(sum(result["reserved"] for result in results), 1)
        self.assertIn("model_daily_limit", [result.get("reason") for result in results])
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 40000)

    @staticmethod
    def agent_policy(**overrides):
        return {
            "task_agents": {"one": "trusted", "two": "trusted"},
            "agent_limits": {"trusted": {"daily": 60000, "monthly": 75000}},
            "provider_daily_limits": {"provider": 90000},
            "model_daily_limits": {"model": 100000},
            "per_request_limit": 50000,
            **overrides,
        }

    def use_policy(self, **overrides):
        self.finance = FinanceController(self.db, financial_policy=self.agent_policy(**overrides))
        self.gateway = ApprovalGateway(self.db, self.finance)

    def test_task_agent_is_persisted_and_public_arguments_cannot_override_it(self):
        self.use_policy()
        approval, payload = self.fixture("one", 40000)
        self.approve(approval)
        with self.assertRaises(TypeError):
            self.gateway.reserve_simulation(approval, **payload, agent_id="other")
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute(
                "SELECT agent_id FROM approval_agents WHERE approval_id=?", (approval,),
            ).fetchone()[0], "trusted")
        from src.approval import ApprovalConflict
        with self.assertRaises(ApprovalConflict):
            self.fixture("unknown", 40000)
        with self.assertRaises(ValueError):
            self.use_policy(task_agents={"one": "unconfigured"})
        with self.assertRaises(TypeError):
            self.use_policy(per_request_limit=True)

    def test_shared_agent_limit_and_release_are_atomic(self):
        self.use_policy()
        jobs = [self.fixture(task, 40000) for task in ("one", "two")]
        for approval, _ in jobs:
            self.approve(approval)
        barrier = Barrier(2)

        def reserve(job):
            barrier.wait(timeout=5)
            return self.gateway.reserve_simulation(job[0], **job[1])

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, jobs))
        self.assertEqual(sum(result["reserved"] for result in results), 1)
        rejected = next(i for i, result in enumerate(results) if not result["reserved"])
        self.assertEqual(results[rejected]["reason"], "agent_daily_limit")
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 40000)
        approval, payload = jobs[1 - rejected]
        self.assertEqual(self.gateway.reserve_simulation(approval, **payload)["reason"], "used")
        self.finance.recover_simulations(approval_scope=approval)
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)
        approval, payload = jobs[rejected]
        self.assertTrue(self.gateway.reserve_simulation(approval, **payload)["reserved"])

    def test_policy_changes_are_refused_before_reservation_and_claim(self):
        self.use_policy()
        one, one_payload = self.fixture("one", 30000)
        two, two_payload = self.fixture("two", 30000)
        self.approve(one)
        self.approve(two)
        prepared = self.gateway.reserve_simulation(one, **one_payload)
        self.use_policy(per_request_limit=20000)
        self.assertEqual(self.gateway.reserve_simulation(two, **two_payload)["reason"],
                         "financial_policy_changed")
        self.assertFalse(self.finance._claim_simulation(prepared["request_id"], one_payload["request_bytes"]))
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 30000)
        self.finance.recover_simulations(approval_scope=one)
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)

    def test_legacy_approval_cannot_bypass_policy_after_config_removal(self):
        legacy, payload = self.fixture("legacy", 30000)
        self.approve(legacy)
        self.use_policy()
        self.fixture("one", 30000)
        no_policy = ApprovalGateway(self.db, FinanceController(self.db))
        self.assertEqual(no_policy.reserve_simulation(legacy, **payload)["reason"],
                         "agent_policy_unavailable")
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)

    def test_uncertain_agent_hold_survives_restart_and_month_rollover(self):
        policy = self.agent_policy(agent_limits={"trusted": {"monthly": 60000}})
        self.use_policy(agent_limits=policy["agent_limits"])
        approval, payload = self.fixture("one", 40000)
        self.approve(approval)
        result = self.gateway.reserve_simulation(approval, **payload)
        self.assertTrue(self.finance._claim_simulation(result["request_id"], payload["request_bytes"]))
        self.db = DatabaseManager(self.db.db_path, time_source=self.db._time_source)
        next_month = self.db._now_utc() + timedelta(days=32)
        with patch.object(self.db._time_source, "now_utc", return_value=next_month):
            self.finance = FinanceController(self.db, financial_policy=policy)
            self.gateway = ApprovalGateway(self.db, self.finance)
            self.assertEqual(self.finance.recover_simulations(), {"released": 0, "uncertain": 1})
            self.assertTrue(self.finance.get_budget()["financial_lock_active"])
            with self.db.transaction() as conn:
                bound = self.gateway._load(conn, approval)
                day = self.db._moscow_date_from_utc(next_month)
                self.assertEqual(self.finance._agent_limit_reason(conn, bound, 30000, day),
                                 "agent_monthly_limit")
            self.assertTrue(self.finance._finish_simulation(
                "reconcile", result["reservation_id"], approval, cost=40000,
            )["reconciled"])
            other, other_payload = self.fixture("two", 30000)
            self.approve(other)
            self.assertTrue(self.gateway.reserve_simulation(other, **other_payload)["reserved"])

    def test_provider_limit_wins_before_model_when_both_exceeded(self):
        self.use_policy(provider_daily_limits={"provider": 25000}, model_daily_limits={"model": 25000})
        approval, payload = self.fixture("one", 30000)
        self.approve(approval)
        self.assertEqual(self.gateway.reserve_simulation(approval, **payload)["reason"], "provider_daily_limit")
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)

    def test_metered_discrepancy_is_held_until_reconciliation(self):
        version = self.catalog.set_metered_tariff("model", {"tokens:input": (2, 1), "units:compute": (3, 1)})
        usage = {"tokens:input": 2, "units:compute": 2}
        approval, payload = self.fixture("metered", 10, estimated_usage=usage)
        self.approve(approval)
        prepared = self.gateway.reserve_simulation(approval, **payload)
        self.assertTrue(self.finance._claim_simulation(prepared["request_id"], payload["request_bytes"]))
        args = (prepared["reservation_id"], approval)
        self.assertEqual(self.finance._finish_simulation("settle", *args, cost=8)["reason"],
                         "metered_evidence_required")
        self.assertTrue(self.finance.finish_metered_simulation(
            "settle", *args, usage=usage, confirmed_cost=8,
        )["uncertain"])
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 10)
        self.catalog.set_metered_tariff("model", {"tokens:input": (3, 1), "units:compute": (3, 1)})
        result = self.finance.finish_metered_simulation("reconcile", *args, usage=usage, confirmed_cost=8)
        self.assertTrue(result["reconciled"])
        self.assertEqual(result, self.finance.finish_metered_simulation(
            "reconcile", *args, usage=usage, confirmed_cost=8,
        ))
        self.assertEqual(self.finance.get_budget()["spent_kopecks"], 8)
        with self.db.transaction() as conn:
            row = conn.execute("""SELECT tariff_version,calculated_kopecks,confirmed_kopecks
                                  FROM metered_settlements JOIN approval_metering USING (approval_id)""").fetchone()
            self.assertEqual(tuple(row), (version, 10, 8))

    def test_metered_tariff_change_invalidates_approved_estimate(self):
        self.catalog.set_metered_tariff("model", {"tokens:input": (2, 1)})
        approval, payload = self.fixture("metered", 10, estimated_usage={"tokens:input": 5})
        self.approve(approval)
        self.catalog.set_metered_tariff("model", {"tokens:input": (3, 1)})
        self.assertEqual(self.gateway.reserve_simulation(approval, **payload)["reason"], "invalidated")
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)

    def test_shared_free_quota_is_atomic_and_unknown_usage_survives_restart(self):
        self.catalog.add_model("second-model", "provider", "Second", "other", "L1")
        self.catalog.set_verified("model", "second-model", True)
        self.catalog.set_model_state("second-model", active=True)
        quota = self.finance.free_quota
        self.assertFalse(quota.available("model", 5))
        for model in ("model", "second-model"):
            self.catalog.set_tariff(model, [0] * 5)
            quota.configure(model, "shared", pool_rules={"minute": (1, 10), "month": (3, 30)},
                            model_rules={"day": (2, 20)})
        barrier = Barrier(2)

        def reserve(model):
            barrier.wait(timeout=5)
            return quota.reserve("quota-" + model, model, 8)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, ("model", "second-model")))
        self.assertEqual(sum(results), 1)
        model = ("model", "second-model")[results.index(True)]
        operation = "quota-" + model
        self.assertTrue(quota.claim(operation))
        self.assertFalse(quota.finish(operation, release=True))
        later = self.db._now_utc() + timedelta(days=32)
        with patch.object(self.db._time_source, "now_utc", return_value=later):
            reloaded = FinanceController(DatabaseManager(self.db.db_path, time_source=self.db._time_source))
            quota = reloaded.free_quota
            self.assertEqual(quota.recover(), 1)
            self.assertFalse(quota.available("model", 5))
            self.assertTrue(quota.finish(operation, actual_tokens=8))
            self.assertTrue(quota.available("model", 5))

    def test_free_quota_refuses_missing_and_changed_tariff(self):
        quota = self.finance.free_quota
        quota.configure("model", "confirmed-free", pool_rules={"minute": (5, 100)},
                        model_rules={"minute": (5, 100)})
        self.assertFalse(quota.reserve("unknown", "model", 1))
        self.catalog.set_tariff("model", [0] * 5)
        self.assertTrue(quota.reserve("held", "model", 1))
        self.catalog.set_metered_tariff("model", {"tokens:input": (1, 1)})
        self.assertFalse(quota.claim("held"))
        self.assertFalse(quota.reserve("now-paid", "model", 1))
        self.assertTrue(quota.finish("held", release=True))

    @unittest.skipUnless(os.name == "nt", "Windows named pipes")
    def test_windows_ipc_simulates_in_separate_process(self):
        import base64
        import json
        import multiprocessing
        from uuid import uuid4
        import win32api
        import win32con
        import win32security

        from src.executor_ipc import call_verified_executor, serve_once
        from src.secret_store import SecretStore

        directory = Path(self.db.db_path).parent / "isolated-vault"
        SecretStore(db=self.db, directory=directory).save_secret("provider", "synthetic-ipc-key")
        approval, payload = self.fixture("ipc")
        self.approve(approval)
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
        finally:
            token.Close()
        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        name = "model-router-sim-" + uuid4().hex
        proc = context.Process(target=serve_once, args=(name, sid, self.db.db_path, directory, ready))
        proc.start()
        try:
            self.assertTrue(ready.wait(10))
            request = {**payload, "approval_id": approval}
            request["request_base64"] = base64.b64encode(request.pop("request_bytes")).decode()
            result = call_verified_executor(name, json.dumps(request).encode(), proc.sentinel)
            self.assertEqual(json.loads(result), {"status": "simulated", "execution_allowed": False})
            proc.join(10)
            self.assertEqual(proc.exitcode, 0)
        finally:
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
            proc.close()
        self.assertEqual(self.gateway.get_approval_status(approval)["status"], "used")
        self.assertEqual(self.finance.get_budget()["spent_kopecks"], 0)
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)

    def test_rejected_expired_and_invalidated(self):
        rejected, _ = self.fixture("rejected")
        expiring, _ = self.fixture("expiring")
        outdated, payload = self.fixture("outdated")
        self.gateway.submit(rejected)
        self.assertEqual(self.gateway.decide(rejected, "rejected"), "rejected")
        self.assertEqual(self.gateway.decide(rejected, "approved"), "unchanged")
        self.approve(expiring)
        self.approve(outdated)
        with patch.object(self.db._time_source, "now_utc", return_value=self.db._now_utc() + timedelta(seconds=31)):
            self.assertEqual(self.gateway.get_approval_status(expiring)["status"], "expired")
        self.catalog.add_provider("changed", "Changed", "builtin")
        self.assertEqual(self.gateway.reserve_simulation(outdated, **payload)["reason"], "invalidated")

    def test_audit_failure_rolls_back_consumption_and_reservation(self):
        approval, payload = self.fixture("first")
        self.approve(approval)
        with patch.object(self.gateway, "_audit", side_effect=RuntimeError("audit failure")):
            with self.assertRaises(RuntimeError):
                self.gateway.reserve_simulation(approval, **payload)
        self.assertEqual(self.gateway.get_approval_status(approval)["status"], "approved")
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)

    def test_public_finance_cannot_close_approval_reservation(self):
        approval, payload = self.fixture("first")
        self.approve(approval)
        result = self.gateway.reserve_simulation(approval, **payload)
        reservation = result["reservation_id"]
        release = self.finance.release(reservation_id=reservation, operation_id="direct-release")
        self.assertFalse(release["released"])
        self.assertEqual(release["reason"], "provider_request_not_supported")
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 60000)

    def test_concurrent_resume_consumes_state_revision_once(self):
        stop = EmergencyShutdown(self.db)
        stop.trigger()
        _, revision = stop.state()
        barrier = Barrier(2)

        def resume(_):
            barrier.wait(timeout=5)
            try:
                stop.resume(revision)
                return True
            except StaleShutdownState:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(resume, range(2))), 1)
        self.assertFalse(stop.is_stopped())

    def test_resume_persists_and_never_revives_approval_or_unlocks_finance(self):
        approval, payload = self.fixture("first")
        self.approve(approval)
        stop = EmergencyShutdown(self.db)
        stop.trigger()
        _, revision = stop.state()
        from src.attempt_manager import AttemptManager

        self.assertEqual(AttemptManager(self.db).start_attempt("first", "later")["reason"], "emergency_stop")
        self.assertEqual(self.finance.reserve(10, task_id="first", operation_id="stopped")["reason"], "emergency_stop")
        with self.db.transaction() as connection:
            now = self.db._now_utc()
            connection.execute(
                """INSERT INTO financial_lock(lock_id,reason,triggered_at_utc,financial_date_msk)
                   VALUES ('fixture','fixture',?,?)""",
                (now.isoformat(), self.db._moscow_date_from_utc(now)),
            )
        stop.resume(revision)
        reopened = EmergencyShutdown(DatabaseManager(self.db.db_path))
        self.assertFalse(reopened.is_stopped())
        self.assertTrue(self.finance.get_budget()["financial_lock_active"])
        self.assertEqual(self.gateway.reserve_simulation(approval, **payload)["reason"], "rejected")
        reopened.trigger()
        with self.assertRaises(StaleShutdownState):
            stop.resume(revision)


    def _simulate_outcome(self, approval, payload, *, vault=None, outcome=None):
        import base64
        import json
        from src.executor_ipc import _simulate

        request = {**payload, "approval_id": approval}
        request["request_base64"] = base64.b64encode(request.pop("request_bytes")).decode()
        with patch("src.executor_ipc._caller_is_authorized", return_value=True):
            return _simulate(json.dumps(request), self.gateway, vault or Mock(), mock_result=outcome or Mock(return_value=0))

    def test_intent_failure_rolls_back_approval_and_reserve(self):
        import sqlite3

        approval, payload = self.fixture("atomic")
        self.approve(approval)
        with self.db.transaction() as conn:
            conn.execute("""CREATE TRIGGER reject_intent BEFORE INSERT ON provider_requests
                            BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.gateway.reserve_simulation(approval, **payload)
        self.assertEqual(self.gateway.get_approval_status(approval)["status"], "approved")
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM financial_operations").fetchone()[0], 0)

    def test_failure_before_dispatch_releases_only_undispatched_intent(self):
        approval, payload = self.fixture("before")
        self.approve(approval)
        vault = Mock()
        vault.get_secret.side_effect = OSError("fixture")
        outcome = Mock()
        result = self._simulate_outcome(approval, payload, vault=vault, outcome=outcome)
        self.assertEqual(result["reason"], "test_key_unavailable")
        outcome.assert_not_called()
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT status FROM provider_requests").fetchone()[0], "failed")
        self.assertEqual(self.gateway.get_approval_status(approval)["status"], "used")

    def test_dispatch_failure_disconnect_and_missing_cost_never_retry(self):
        for index, outcome in enumerate((
            Mock(side_effect=TimeoutError("during dispatch")),
            Mock(side_effect=ConnectionError("after dispatch")),
            Mock(return_value=None),
        )):
            with self.subTest(index=index):
                approval, payload = self.fixture("uncertain-" + str(index), cost=100)
                self.approve(approval)
                self.assertEqual(self._simulate_outcome(approval, payload, outcome=outcome)["status"], "uncertain")
                self.assertEqual(self._simulate_outcome(approval, payload, outcome=outcome)["reason"], "used")
                outcome.assert_called_once_with(payload["request_bytes"])
                budget = self.finance.get_budget()
                self.assertTrue(budget["financial_lock_active"])
                self.assertEqual(budget["reserved_kopecks"], 100)
                with self.db.transaction() as conn:
                    request = conn.execute(
                        "SELECT reservation_id,status,cost_is_known FROM provider_requests WHERE approval_id=?",
                        (approval,),
                    ).fetchone()
                self.assertEqual(tuple(request)[1:], ("uncertain", 0))
                self.assertFalse(self.finance._finish_simulation("release", request[0], approval)["released"])
                self.assertTrue(self.finance._finish_simulation("reconcile", request[0], approval, cost=0)["reconciled"])
                self.assertFalse(self.finance.get_budget()["financial_lock_active"])

    def test_overrun_locks_and_repeated_result_never_charges_twice(self):
        approval, payload = self.fixture("overrun", cost=100)
        self.approve(approval)
        result = self.gateway.reserve_simulation(approval, **payload)
        self.assertTrue(self.finance._claim_simulation(result["request_id"], payload["request_bytes"]))
        self.assertFalse(self.finance._claim_simulation(result["request_id"], payload["request_bytes"]))
        args = (result["reservation_id"], approval)
        first = self.finance._finish_simulation("settle", *args, cost=125)
        self.assertTrue(first["settled"])
        self.assertTrue(first["overrun"])
        self.assertEqual(self.finance._finish_simulation("settle", *args, cost=125), first)
        self.assertEqual(self.finance._finish_simulation("settle", *args, cost=126)["reason"], "operation_id_conflict")
        budget = self.finance.get_budget()
        self.assertEqual(budget["spent_kopecks"], 125)
        self.assertTrue(budget["financial_lock_active"])

    def test_restart_and_moscow_day_boundary_preserve_outstanding_hold(self):
        undispatched = self.fixture("no-dispatch", cost=5000)
        dispatched = self.fixture("dispatch", cost=60000)
        for approval, _ in (undispatched, dispatched):
            self.approve(approval)
        first = self.gateway.reserve_simulation(undispatched[0], **undispatched[1])
        second = self.gateway.reserve_simulation(dispatched[0], **dispatched[1])
        self.assertTrue(self.finance._claim_simulation(second["request_id"], dispatched[1]["request_bytes"]))

        reloaded_db = DatabaseManager(self.db.db_path, time_source=self.db._time_source)
        reloaded = FinanceController(reloaded_db, 110000)
        tomorrow = self.db._now_utc() + timedelta(days=1)
        with patch.object(self.db._time_source, "now_utc", return_value=tomorrow):
            self.assertEqual(reloaded.get_budget()["reserved_kopecks"], 65000)
            self.assertEqual(reloaded.get_budget()["available_kopecks"], 45000)
            self.assertFalse(reloaded._claim_simulation(first["request_id"], undispatched[1]["request_bytes"]))
            self.assertEqual(reloaded.recover_simulations(), {"released": 1, "uncertain": 1})
            self.assertEqual(reloaded.recover_simulations(), {"released": 0, "uncertain": 0})
            self.assertFalse(reloaded._claim_simulation(second["request_id"], dispatched[1]["request_bytes"]))
            self.assertEqual(reloaded.get_budget()["reserved_kopecks"], 60000)
            self.assertTrue(reloaded._finish_simulation(
                "reconcile", second["reservation_id"], dispatched[0], cost=55000
            )["reconciled"])
            budget = reloaded.get_budget()
            self.assertEqual((budget["reserved_kopecks"], budget["available_kopecks"]), (0, 110000))
            with reloaded_db.transaction() as conn:
                booked_day = conn.execute("SELECT financial_date_msk FROM reservations WHERE reservation_id=?",
                                          (second["reservation_id"],)).fetchone()[0]
            self.assertNotEqual(booked_day, budget["financial_date_msk"])
            with reloaded_db.transaction() as conn:
                charge = conn.execute(
                    """SELECT t.financial_date_msk, t.amount_kopecks, o.financial_date_msk
                       FROM financial_transactions t JOIN financial_operations o USING(operation_id)
                       WHERE t.reservation_id=? AND t.type='charge'""",
                    (second["reservation_id"],),
                ).fetchall()
                self.assertEqual([tuple(row) for row in charge], [(booked_day, 55000, budget["financial_date_msk"])])
            repeated = reloaded._finish_simulation(
                "reconcile", second["reservation_id"], dispatched[0], cost=55000
            )
            self.assertEqual(repeated["charge_financial_date_msk"], booked_day)
            self.assertEqual(reloaded.get_budget()["spent_kopecks"], 0)


    def test_direct_execution_and_unavailable_controller_fail_closed(self):
        from src.executor_ipc import _simulate

        approval, payload = self.fixture("direct", cost=100)
        self.approve(approval)
        vault, outcome = Mock(), Mock()
        result = _simulate(b"unparsed packet", self.gateway, vault, mock_result=outcome)
        self.assertEqual(result["reason"], "caller_not_authorized")
        with patch.object(self.gateway, "reserve_simulation", side_effect=OSError("fixture")):
            result = self._simulate_outcome(approval, payload, vault=vault, outcome=outcome)
        self.assertEqual(result["reason"], "controller_unavailable")
        vault.get_secret.assert_not_called()
        outcome.assert_not_called()
        self.assertEqual(self.gateway.get_approval_status(approval)["status"], "approved")

    def test_execution_claim_rechecks_exact_bytes_and_existing_reservation(self):
        approval, payload = self.fixture("claim", cost=100)
        self.approve(approval)
        self.assertFalse(self.finance._claim_simulation("sim-" + approval, payload["request_bytes"]))
        result = self.gateway.reserve_simulation(approval, **payload)
        self.assertFalse(self.finance._claim_simulation(result["request_id"], b"substituted"))
        self.catalog.add_provider("catalog-update", "Updated", "builtin")
        self.assertFalse(self.finance._claim_simulation(result["request_id"], payload["request_bytes"]))

    def test_single_approval_dispatches_once_under_concurrency(self):
        import base64
        import json
        from src.executor_ipc import _simulate

        approval, payload = self.fixture("single", cost=100)
        self.approve(approval)
        request = {**payload, "approval_id": approval}
        request["request_base64"] = base64.b64encode(request.pop("request_bytes")).decode()
        packet = json.dumps(request)
        barrier = Barrier(2)
        outcome = Mock(return_value=50)

        def run(_):
            barrier.wait(timeout=5)
            return _simulate(packet, self.gateway, Mock(), mock_result=outcome)

        with patch("src.executor_ipc._caller_is_authorized", return_value=True):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(run, range(2)))
        self.assertEqual(sorted(result["status"] for result in results), ["refused", "simulated"])
        self.assertEqual(next(result["reason"] for result in results if result["status"] == "refused"), "used")
        outcome.assert_called_once_with(payload["request_bytes"])
        self.assertEqual(self.finance.get_budget()["spent_kopecks"], 50)

    def test_stop_before_dispatch_releases_and_started_request_can_settle(self):
        approval, payload = self.fixture("after-stop", cost=100)
        self.approve(approval)
        stop = EmergencyShutdown(self.db)
        vault = Mock()
        vault.get_secret.side_effect = lambda _: stop.trigger()
        outcome = Mock(return_value=50)
        result = self._simulate_outcome(approval, payload, vault=vault, outcome=outcome)
        self.assertEqual(result["reason"], "dispatch_unavailable")
        outcome.assert_not_called()
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)

        stop.resume(stop.state()[1])
        approval, payload = self.fixture("in-flight", cost=100)
        self.approve(approval)

        def finish_after_stop(_request):
            stop.trigger()
            return 50

        result = self._simulate_outcome(approval, payload, outcome=Mock(side_effect=finish_after_stop))
        self.assertEqual(result["status"], "simulated")
        self.assertTrue(stop.is_stopped())
        self.assertEqual(self.finance.get_budget()["spent_kopecks"], 50)
        self.assertEqual(self.finance.get_budget()["reserved_kopecks"], 0)


    @unittest.skipUnless(os.name == "nt", "Windows named pipes")
    def test_verified_client_withholds_packet_on_server_pid_mismatch(self):
        from src.executor_ipc import call_verified_executor

        client = Mock()
        with patch("win32process.GetProcessId", return_value=100), patch(
            "win32event.WaitForSingleObject", return_value=258
        ), patch("win32file.CreateFile", return_value=client), patch(
            "win32pipe.GetNamedPipeServerProcessId", return_value=200
        ), patch("win32file.WriteFile") as send:
            with self.assertRaisesRegex(PermissionError, "identity mismatch"):
                call_verified_executor("model-router-sim-" + "a" * 32, b"synthetic", object())
            send.assert_not_called()
        client.Close.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Windows named pipes")
    def test_wrong_impersonated_sid_never_reaches_controller(self):
        from src.executor_ipc import _simulate

        gateway, vault, token = Mock(), Mock(), Mock()
        with patch("win32security.ImpersonateNamedPipeClient"), patch(
            "win32security.OpenThreadToken", return_value=token
        ), patch("win32security.GetTokenInformation", return_value=("wrong-sid", 0)), patch(
            "win32security.RevertToSelf"
        ) as revert:
            result = _simulate(b"synthetic", gateway, vault, pipe=object(), expected_sid="expected-sid")
        self.assertEqual(result["reason"], "caller_not_authorized")
        revert.assert_called_once()
        token.Close.assert_called_once()
        gateway.reserve_simulation.assert_not_called()
        vault.get_secret.assert_not_called()


    @unittest.skipUnless(os.name == "nt", "Windows named pipes")
    def test_pipe_dacl_denies_unlisted_windows_identity(self):
        import multiprocessing
        from uuid import uuid4
        import pywintypes
        from src.executor_ipc import call_verified_executor, serve_once

        context = multiprocessing.get_context("spawn")
        ready = context.Event()
        name = "model-router-sim-" + uuid4().hex
        root = Path(self.db.db_path).parent
        # The anonymous SID differs from the test process SID; no account is created.
        process = context.Process(target=serve_once, args=(name, "S-1-5-7", self.db.db_path, root / "vault", ready))
        process.start()
        try:
            self.assertTrue(ready.wait(10))
            with self.assertRaises(pywintypes.error) as caught:
                call_verified_executor(name, b"synthetic", process.sentinel)
            self.assertEqual(caught.exception.winerror, 5)
        finally:
            if process.is_alive():
                process.terminate()
                process.join(5)
            process.close()
