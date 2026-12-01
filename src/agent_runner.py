"""Managed background Agent Executor.

The daemon is synthetic-only: it never calls a provider, never reads an API
key and never sends a paid request. Financial reservations, owner approvals,
paid-policy checks and the emergency stop are still enforced through the
existing ApprovalGateway/FinanceController.

One process per runner directory is guaranteed by an OS-level lock. A second
process exits without touching the heartbeat of the first one.
"""

from __future__ import annotations

import argparse
from contextlib import closing
import logging
import os
from pathlib import Path
import re
import sys
import time
from uuid import uuid4

from src.agent_executor import AgentExecutor
from src.agent_finance import AgentFinanceBridge
from src.agent_toolbox import AgentToolbox, TEAM_TOOL_NAMES
from src.approval import ApprovalGateway
from src.database import DatabaseManager
from src.employee_service import EmployeeService
from src.finance import FinanceController
from src.openai_compat import supports_tools
from src.paid_policy import PaidPolicy
from src.production_model import (
    ProductionModel, make_cost_estimator, make_secret_store,
)
from src.provider_catalog import ProviderCatalog
from src.runner_state import RunnerLock, RunnerState, RunnerStateError
from src.shutdown import EmergencyShutdown

PROJECT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
MAX_APPROVAL_KOPECKS = 100
REQUEST_BYTES = b"synthetic-background-agent"


class RunnerError(ValueError):
    pass


class SyntheticBackend:
    """Deterministic model/tool fixture. No network and no provider credential."""

    name = "synthetic"

    def __call__(self, model_id, goal, tools, context=None, memory=None):
        if context is None and "crm" in tools and "crm" in goal.lower():
            return {"text": "нужен инструмент crm",
                    "tool": {"name": "crm", "arguments": {"goal": goal[:120]}},
                    "cost_kopecks": 0, "tokens": {"input": 20, "output": 5}}
        text = "Синтетический результат: " + " ".join(goal.split())[:200]
        return {"text": text, "cost_kopecks": 0,
                "tokens": {"input": 30, "output": 10}}

    @staticmethod
    def tool(name, arguments):
        return {"synthetic": True, "ok": True, "tool": name,
                "arguments": arguments if isinstance(arguments, dict) else {}}


class RunnerProvisioner:
    """Creates one task/attempt/approval per Agent Runtime job."""

    def __init__(self, db, catalog, gateway, *, max_cost_kopecks=MAX_APPROVAL_KOPECKS,
                 estimator=None):
        self.db, self.catalog, self.gateway = db, catalog, gateway
        if type(max_cost_kopecks) is not int or not 0 <= max_cost_kopecks <= 1000000:
            raise RunnerError("invalid approval limit")
        self.max_cost_kopecks = max_cost_kopecks
        self.estimator = estimator if callable(estimator) else (lambda *_: 1)

    def __call__(self, project_id, job, agent, model_id):
        model = next((item for item in self.catalog.list_models()
                      if item["model_id"] == model_id), None)
        if model is None:
            raise RunnerError("model catalog incomplete")
        provider_id = model["provider_id"]
        task_id = "task-" + uuid4().hex
        attempt_id = "att-" + uuid4().hex
        try:
            step_estimate = self.estimator(model_id, job["goal"])
        except Exception:
            raise RunnerError("tariff unavailable") from None
        steps = max(1, int(agent.get("max_steps", 5)))
        approval_limit = min(1000000, max(1, step_estimate) * steps)
        with self.db.transaction() as c:
            c.execute("INSERT INTO tasks(task_id,user_query_hash,financial_date_msk) "
                      "VALUES (?, 'synthetic', ?)",
                      (task_id, self.db._moscow_date_from_utc(self.db._now_utc())))
            c.execute("INSERT INTO task_attempts(attempt_id,task_id,model_id,provider_id) "
                      "VALUES (?,?,?,?)", (attempt_id, task_id, model_id, provider_id))
        approval = self.gateway.create(
            task_id=task_id, attempt_id=attempt_id, provider_id=provider_id,
            model_id=model_id, request_bytes=REQUEST_BYTES,
            max_cost_kopecks=approval_limit,
        )
        self.gateway.submit(approval)
        return {"task_id": task_id, "attempt_id": attempt_id, "approval_id": approval,
                "request_bytes": REQUEST_BYTES,
                "max_cost_kopecks": approval_limit}


class RunnerDaemon:
    def __init__(self, db_path, runtime_dir, runner_dir, *, project="cliner24",
                 interval=2, max_parallel=2, clock=None, mode="synthetic",
                 exchange_factory=None, secret_store=None, external_tools=None,
                 external_schemas=None, source="internal"):
        if not isinstance(project, str) or not PROJECT.fullmatch(project):
            raise RunnerError("invalid project")
        if type(interval) not in (int, float) or not 0.2 <= interval <= 60:
            raise RunnerError("invalid interval")
        if source not in {"internal", "router"}:
            raise RunnerError("invalid job source")
        if mode not in {"synthetic", "real"}:
            raise RunnerError("invalid mode")
        self.db_path = str(db_path)
        self.runtime_dir = Path(runtime_dir)
        self.runner_dir = Path(runner_dir)
        self.project = project
        self.interval = interval
        self.max_parallel = max_parallel
        self.mode = mode
        self.source = source
        self.exchange_factory = exchange_factory
        self.secret_store = secret_store
        self.external_tools = external_tools
        self.external_schemas = external_schemas
        self._clock = clock if callable(clock) else lambda: int(time.time())
        self.state = RunnerState(self.runner_dir, clock=self._clock)
        self.log = logging.getLogger("model-router-runner")

    def _build(self):
        self.db = DatabaseManager(self.db_path)
        self.finance = FinanceController(self.db, 110000)
        self.catalog = ProviderCatalog(self.db)
        self.approvals = ApprovalGateway(self.db, self.finance)
        self.bridge = AgentFinanceBridge(self.runner_dir / "finance",
                                         self.approvals, self.finance)
        self.bridge.initialize()
        self.service = EmployeeService(self.runtime_dir, max_parallel=self.max_parallel)
        self.runtime = self.service.runtime
        if self.mode == "real":
            self.secret_store = self.secret_store or make_secret_store(
                self.db_path, os.environ.get("MODEL_ROUTER_KEY_VAULT")
                or Path(self.db_path).parent / "key-vault")
            toolbox = AgentToolbox(self.runtime, external=self.external_tools,
                                   external_schemas=self.external_schemas)
            estimator = make_cost_estimator(self.catalog)
            self.backend = ProductionModel(
                self.catalog, self.secret_store, toolbox,
                exchange_factory=self.exchange_factory,
            )
            tool_executor = toolbox
        else:
            estimator = lambda *_: 1
            self.backend = SyntheticBackend()
            tool_executor = self.backend.tool
        self.provisioner = RunnerProvisioner(self.db, self.catalog, self.approvals,
                                             estimator=estimator)
        selector = None
        if self.mode == "real":
            from src.model_policy import ModelPolicy
            from src.router import TaskRouter

            selector = ModelPolicy(
                TaskRouter(None, self.finance), self.catalog, self.finance
            ).choose_for_job
        self.executor = AgentExecutor(
            self.runtime, self.backend, tool_executor=tool_executor,
            financial=self.bridge, provisioner=self.provisioner,
            cost_estimator=estimator,
            context_builder=self.service.context_builder,
            model_selector=selector,
        )

    def _real_gate(self):
        if self.secret_store is None:
            return "api_key_unavailable"
        agents = [agent for agent in self.runtime.list_agents(self.project)
                  if agent["active"]]
        if not agents:
            return "no_active_employees"
        for agent in agents:
            if not agent["models"]:
                return "agent_model_missing"
            needed = set(agent["tools"])
            if "job.delegate" in agent.get("scopes", ()):
                needed.update(TEAM_TOOL_NAMES)
            failure = "real_model_not_configured"
            ready = False
            for model_id in agent["models"]:
                try:
                    model = self.catalog.model_configuration(model_id)
                    state = self.catalog.model_state_snapshot(model_id)
                    provider = self.catalog.get_provider_configuration(
                        model["provider_id"])
                    if not state["is_active"] or not state["verified"]:
                        failure = "model_not_ready"
                        continue
                    if (not provider["is_active"] or not provider["verified"]
                            or provider["protocol"] != "openai_compatible"
                            or not provider["base_url"]):
                        failure = "provider_not_ready"
                        continue
                    if self.secret_store.provider_key_status(
                            provider["provider_id"])["status"] != "present":
                        failure = "api_key_absent"
                        continue
                    if needed and not supports_tools(
                            model.get("capabilities") or ()):
                        failure = "model_tool_capability_missing"
                        continue
                    make_cost_estimator(self.catalog)(model_id, "readiness")
                except Exception:
                    failure = "real_model_not_configured"
                    continue
                ready = True
                break
            if not ready:
                return failure
        return None

    def _gate(self):
        if EmergencyShutdown(self.db).is_stopped():
            return "emergency_stop"
        with closing(self.db.connect()) as connection:
            if not PaidPolicy.is_enabled_in(connection):
                return "paid_requests_disabled"
        if not self.catalog.list_models():
            return "model_catalog_incomplete"
        if self.mode == "real":
            return self._real_gate()
        return None

    def _counts(self):
        jobs = self.runtime.list_jobs(self.project, limit=1000)
        return (sum(1 for job in jobs if job["state"] == "running"),
                sum(1 for job in jobs if job["state"] == "queued"))

    def _resume_waiting(self):
        """Return waiting jobs to the queue only when the owner decision exists."""
        for job in self.runtime.list_jobs(self.project, state="waiting", limit=200):
            try:
                state = self.bridge.state(self.project, job["job_id"])
                if state is None:
                    self.runtime.resume_waiting(self.project, job["job_id"])
                    continue
                if state != "awaiting_approval":
                    self.runtime.resume_waiting(self.project, job["job_id"])
                    continue
                row = self.bridge._row(self.project, job["job_id"])
                status = self.approvals.get_approval_status(row["approval_id"])["status"]
                if status != "pending":
                    self.runtime.resume_waiting(self.project, job["job_id"])
            except Exception:
                self.log.exception("waiting job reconciliation failed")

    def _process(self, limit=20):
        processed = 0
        agents = [agent for agent in self.runtime.list_agents(self.project)
                  if agent["active"]]
        for agent in agents:
            while processed < limit:
                try:
                    result = self.executor.run_once(
                        self.project, agent["agent_id"], source=self.source)
                except Exception as error:
                    self.log.exception("job execution failed")
                    self.state.heartbeat(os.getpid(), active_tasks=0, queued_tasks=0,
                                         last_error=type(error).__name__)
                    break
                if result is None:
                    break
                processed += 1
        return processed

    def run(self):
        self.state.initialize()
        self.mode = self.state.control().get("mode", self.mode)
        lock = RunnerLock(self.state.lock_path)
        if not lock.acquire():
            self.log.error("executor lock is already held")
            return 3
        pid = os.getpid()
        last_recover = 0
        try:
            self._build()
            self.state.daemon_started(pid, self.project, self.backend.name)
            self.log.info("executor started for %s", self.project)
            while True:
                control = self.state.control()
                if control["desired"] in {"stop", "restart"}:
                    self.state.heartbeat(pid, status="stopping")
                    break
                control = self.state.control()
                active, queued = self._counts()
                reason = self._gate()
                if reason is not None:
                    self.state.heartbeat(pid, status="blocked", active_tasks=active,
                                         queued_tasks=queued, last_error=reason)
                    time.sleep(self.interval)
                    continue
                if control["auto_recover"] and self._clock() - last_recover >= 60:
                    self.runtime.recover(self.project, older_than=30,
                                         source=self.source)
                    last_recover = self._clock()
                try:
                    self._resume_waiting()
                    self.service.dispatch_inbox(self.project)
                    self._process()
                except Exception as error:
                    self.log.exception("executor cycle failed")
                    self.state.heartbeat(pid, status="running",
                                         last_error=f"{type(error).__name__}: {error}")
                active, queued = self._counts()
                self.state.heartbeat(pid, status="running", active_tasks=active,
                                     queued_tasks=queued)
                time.sleep(self.interval)
            return 0
        except Exception as error:
            self.log.exception("executor stopped with error")
            try:
                self.state.stopped(pid, error=f"{type(error).__name__}: {error}")
            except RunnerStateError:
                pass
            return 1
        finally:
            try:
                current = self.state.read()["status"]
                if current.get("pid") == pid and current.get("status") != "error":
                    self.state.stopped(pid)
            except Exception:
                pass
            lock.release()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Model Router background Agent Executor")
    parser.add_argument("--db-path", required=True)
    parser.add_argument("--runtime-dir", required=True)
    parser.add_argument("--runner-dir", required=True)
    parser.add_argument("--project", default="cliner24")
    parser.add_argument("--mode", choices=("synthetic", "real"), default="synthetic")
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("--max-parallel", type=int, default=2)
    parser.add_argument("--source", choices=("internal", "router"),
                        default="internal")
    parser.add_argument("--log-file")
    args = parser.parse_args(argv)
    handlers = [logging.StreamHandler(sys.stderr)]
    if args.log_file:
        Path(args.log_file).parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [agent-runner] %(levelname)s %(message)s",
                        handlers=handlers)
    daemon = RunnerDaemon(args.db_path, args.runtime_dir, args.runner_dir,
                          project=args.project, interval=args.interval,
                          max_parallel=args.max_parallel, mode=args.mode,
                          source=args.source)
    return daemon.run()


if __name__ == "__main__":
    raise SystemExit(main())
