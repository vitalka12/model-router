"""Synthetic/real executor for Agent Runtime jobs.

The executor never calls a network provider by itself. A model callable decides
and reports usage; local tool and external-tool requests are executed through
injected bridges. Financial authority stays in FinanceController.

Execution state is persisted after every model/tool step. An external project
tool request pauses the job as ``waiting_tool``; a trusted worker completes it
and the job becomes ``queued`` again. A crash after a paid provider call is
never retried blindly: ``inflight`` is persisted before the call and forces a
safe ``model_result_uncertain`` failure on resume.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import threading
import time

from src.agent_toolbox import TEAM_TOOL_NAMES


class ExecutorError(ValueError):
    pass


class AgentExecutor:
    def __init__(self, runtime, model, *, tool_executor=None, supervisor=None,
                 financial=None, provisioner=None, cost_estimator=None,
                 max_steps=5, clock=None, context_builder=None, remember_results=True,
                 external_tools=None, tool_timeout=300, model_selector=None):
        if not callable(model):
            raise ExecutorError("model callable required")
        if tool_executor is not None and not callable(tool_executor):
            raise ExecutorError("tool executor must be callable")
        self.runtime, self.model = runtime, model
        self.tool_executor, self.supervisor = tool_executor, supervisor
        self.financial, self.provisioner = financial, provisioner
        if type(max_steps) is not int or not 1 <= max_steps <= 32:
            raise ExecutorError("invalid max steps")
        self.max_steps = max_steps
        if cost_estimator is not None and not callable(cost_estimator):
            raise ExecutorError("cost estimator must be callable")
        self.cost_estimator = cost_estimator or (lambda *_: 0)
        if (financial is None) != (provisioner is None):
            raise ExecutorError("financial bridge and provisioner must be paired")
        if context_builder is not None and not callable(context_builder):
            raise ExecutorError("context builder must be callable")
        if model_selector is not None and not callable(model_selector):
            raise ExecutorError("model selector must be callable")
        self.model_selector = model_selector
        self.context_builder = context_builder
        self.remember_results = bool(remember_results)
        self.external_tools = frozenset(external_tools or ())
        if type(tool_timeout) is not int or not 30 <= tool_timeout <= 3600:
            raise ExecutorError("invalid tool timeout")
        self.tool_timeout = tool_timeout
        self._clock = clock if callable(clock) else lambda: int(time.time())
        try:
            self._accepts_memory = "memory" in inspect.signature(model).parameters
        except (TypeError, ValueError):
            self._accepts_memory = False
        try:
            self._accepts_instructions = (
                "instructions" in inspect.signature(model).parameters)
        except (TypeError, ValueError):
            self._accepts_instructions = False
        try:
            parameters = inspect.signature(tool_executor).parameters if tool_executor else {}
            self._tool_context = ("project_id" in parameters or "agent_id" in parameters
                                  or any(p.kind is inspect.Parameter.VAR_KEYWORD
                                         for p in parameters.values()))
        except (TypeError, ValueError):
            self._tool_context = False

    # ── helpers ──────────────────────────────────────────────────────────
    def _abort_financial(self, project_id, job_id):
        if self.financial is None:
            return
        try:
            if self.financial.state(project_id, job_id) == "dispatched":
                self.financial.recover(project_id, job_id)
        except Exception:
            pass

    def _call_tool(self, name, arguments, project_id, agent_id):
        if self._tool_context:
            return self.tool_executor(name, arguments, project_id=project_id,
                                      agent_id=agent_id)
        return self.tool_executor(name, arguments)

    def _model(self, model_id, goal, tools, history, memory, instructions=""):
        kwargs = {"context": list(history)} if history else {}
        if memory and self._accepts_memory:
            kwargs["memory"] = memory
        if instructions and self._accepts_instructions:
            kwargs["instructions"] = instructions
        return self.model(model_id, goal, tools, **kwargs)

    def _save(self, project_id, job_id, state):
        self.runtime.save_execution(project_id, job_id, state)

    def _finish_error(self, project_id, agent_id, job_id, error, state=None):
        self._abort_financial(project_id, job_id)
        self._cancel_pending(project_id, state)
        if state is not None:
            state["inflight"] = None
            try:
                self._save(project_id, job_id, state)
            except Exception:
                pass
        return self.runtime.finish(project_id, job_id, actor=agent_id,
                                   error=error[:500])

    def _cancel_pending(self, project_id, state):
        pending = (state or {}).get("pending")
        if not pending or not pending.get("request_id"):
            return
        try:
            self.runtime.cancel_tool(project_id, pending["request_id"])
        except Exception:
            pass

    def _pending_request(self, project_id, state):
        pending = state.get("pending")
        if not pending:
            return None
        request = self.runtime.get_tool_request(project_id, pending["request_id"])
        return request

    def _attach_request(self, state, request):
        pending = state.get("pending") or {}
        name = request.get("tool", pending.get("tool", "tool"))
        arguments = request.get("arguments") or pending.get("arguments") or {}
        if request["status"] == "done":
            result = request.get("result")
        else:
            result = {"error": request.get("error") or "tool_failed"}
        state.setdefault("history", []).append({
            "tool": {"name": name, "arguments": arguments},
            "result": result,
            "call_id": request.get("call_id"),
            "assistant_text": str(pending.get("assistant_text", ""))[:8192],
            "untrusted": True,
        })
        state["pending"] = None
        state["requesting"] = None
        return state

    # ── main loop ────────────────────────────────────────────────────────
    def run_once(self, project_id, agent_id, *, source="internal"):
        try:
            job = self.runtime.claim(project_id, agent_id, source=source)
        except Exception:
            return None
        if job is None:
            return None
        job_id = job["job_id"]
        state = None
        try:
            agent = self.runtime.get_agent(project_id, agent_id)
            if not agent["active"]:
                return self._finish_error(project_id, agent_id, job_id,
                                          "agent unavailable")
            if not agent["models"]:
                return self._finish_error(project_id, agent_id, job_id,
                                          "no model granted")
            state = self.runtime.execution(project_id, job_id)
            if state is None:
                if self.model_selector is not None:
                    try:
                        model_id = self.model_selector(project_id, agent, job["goal"])
                    except Exception:
                        return self.runtime.finish(
                            project_id, job_id, actor=agent_id,
                            error="model_unavailable")
                    granted = set(agent["models"]) | set(
                        (agent.get("policy") or {}).get("local_models") or ())
                    if model_id not in granted:
                        return self.runtime.finish(
                            project_id, job_id, actor=agent_id,
                            error="model_unavailable")
                else:
                    model_id = agent["models"][0]
                if self.financial is not None:
                    from src.agent_finance import ApprovalPending, FinanceBridgeError
                    financial_state = self.financial.state(project_id, job_id)
                    context = None
                    if financial_state is None:
                        context = self.provisioner(project_id, job, agent, model_id)
                    if financial_state == "uncertain":
                        return self.runtime.finish(project_id, job_id, actor=agent_id,
                                                   error="financial_uncertain")
                    if financial_state == "settled":
                        return self.runtime.finish(project_id, job_id, actor=agent_id,
                                                   error="result_recovery_required")
                    if financial_state in {"dispatched", "reserved"}:
                        try:
                            self.financial.recover(project_id, job_id)
                        except Exception:
                            pass
                        return self.runtime.finish(
                            project_id, job_id, actor=agent_id,
                            error=("financial_uncertain_previous_attempt"
                                   if financial_state == "dispatched"
                                   else "reservation_recovered"))
                    if context is None:
                        row = self.financial._row(project_id, job_id)
                        context = {"task_id": row["task_id"],
                                   "attempt_id": row["attempt_id"],
                                   "approval_id": row["approval_id"],
                                   "request_bytes": row["request_bytes"],
                                   "max_cost_kopecks": row["max_cost_kopecks"]}
                    try:
                        operation = self.financial.prepare(
                            project_id, job_id, **context)
                    except ApprovalPending:
                        self.runtime.wait_for_approval(project_id, job_id)
                        return None
                    if not self.financial.dispatch(
                            project_id, job_id, context["request_bytes"]):
                        return self.runtime.finish(project_id, job_id, actor=agent_id,
                                                   error="dispatch_denied")
                context = (self.context_builder(project_id, agent, job)
                           if self.context_builder else None)
                memory_text = (context["text"] if context and context.get("text")
                               else None)
                state = {"model_id": model_id, "history": [], "total_cost": 0,
                         "usage_totals": {}, "steps": 0, "step_index": 0,
                         "tool_calls": 0, "memory": memory_text,
                         "started": self._clock(), "pending": None,
                         "requesting": None, "inflight": None,
                         "recorded": -1}
                self._save(project_id, job_id, state)
            else:
                model_id = state["model_id"]
                if state.get("inflight") is not None:
                    return self._finish_error(project_id, agent_id, job_id,
                                              "model_result_uncertain")
                if state.get("requesting") and not state.get("pending"):
                    found = self.runtime.tool_request_for_call(
                        project_id, job_id, state["requesting"]["call_id"])
                    if found is None:
                        return self._finish_error(project_id, agent_id, job_id,
                                                  "tool_request_uncertain")
                    state["pending"] = state["requesting"]
                    state["requesting"] = None
                    if found["status"] in {"done", "failed"}:
                        state = self._attach_request(state, found)
                    else:
                        self._save(project_id, job_id, state)
                        self.runtime.requeue(project_id, job_id)
                        return None
                pending = state.get("pending")
                if pending:
                    request = self.runtime.get_tool_request(
                        project_id, pending["request_id"])
                    if (request["status"] == "failed"
                            and request.get("error") == "tool_timeout"):
                        return self._finish_error(project_id, agent_id, job_id,
                                                  "tool_timeout", state)
                    if request["status"] in {"done", "failed"}:
                        state = self._attach_request(state, request)
                        self._save(project_id, job_id, state)
                    else:
                        self._save(project_id, job_id, state)
                        self.runtime.requeue(project_id, job_id)
                        return None
            memory_text = state.get("memory")
            while True:
                state["steps"] += 1
                steps = state["steps"]
                limit_steps = min(self.max_steps, agent.get("max_steps", self.max_steps))
                if steps > limit_steps:
                    raise ExecutorError("tool step limit exceeded")
                if self._clock() - state["started"] > agent.get("max_seconds", 300):
                    raise ExecutorError("task time limit exceeded")
                current = self.runtime.get_agent(project_id, agent_id)
                if not current["active"]:
                    return self._finish_error(project_id, agent_id, job_id,
                                              "agent revoked", state)
                granted = set(current["models"]) | set(
                    (current.get("policy") or {}).get("local_models") or ())
                if model_id not in granted:
                    return self._finish_error(project_id, agent_id, job_id,
                                              "model revoked", state)
                agent = current
                step_index = state["step_index"]
                estimate = 0
                if self.financial is not None and state.get("recorded", -1) < step_index:
                    estimate = self.cost_estimator(model_id, job["goal"])
                    self.financial.record_step(project_id, job_id, step_index, estimate)
                    state["recorded"] = step_index
                available = set(agent["tools"])
                if "job.delegate" in agent.get("scopes", ()):
                    available.update(TEAM_TOOL_NAMES)
                # Persist before the call; a crash after dispatch is uncertain.
                state["inflight"] = step_index
                self._save(project_id, job_id, state)
                response = self._model(model_id, job["goal"],
                                       tuple(sorted(available)),
                                       state["history"], memory_text,
                                       agent.get("instructions", ""))
                state["inflight"] = None
                if not isinstance(response, dict) or "text" not in response:
                    raise ExecutorError("invalid model response")
                step_cost = response.get("cost_kopecks", 0)
                tokens = response.get("tokens", {})
                if isinstance(tokens, dict):
                    for name, value in tokens.items():
                        if type(value) is int:
                            state["usage_totals"][name] = (
                                state["usage_totals"].get(name, 0) + value)
                    total_tokens = sum(state["usage_totals"].values())
                    if total_tokens > agent.get("max_tokens", 0):
                        raise ExecutorError("token limit exceeded")
                if self.financial is not None and step_cost > estimate:
                    raise ExecutorError("step cost exceeds reserved estimate")
                state["total_cost"] += step_cost
                state["step_index"] += 1
                calls = response.get("tool_calls")
                if calls is None:
                    legacy = response.get("tool")
                    calls = [legacy] if legacy is not None else []
                if not isinstance(calls, (list, tuple)) or len(calls) > 32:
                    raise ExecutorError("invalid tool calls")
                if not calls:
                    state.pop("inflight", None)
                    return self._complete(project_id, agent_id, job, model_id,
                                          state, response)
                for call in calls:
                    if (not isinstance(call, dict)
                            or not set(call) <= {"name", "arguments", "id"}):
                        raise ExecutorError("invalid tool call")
                    if "name" not in call or "arguments" not in call:
                        raise ExecutorError("invalid tool call")
                    name = call["name"]
                    call_id = call.get("id") or "call-%d" % state["tool_calls"]
                    if name not in available:
                        return self._finish_error(project_id, agent_id, job_id,
                                                  "tool denied", state)
                    state["tool_calls"] += 1
                    if state["tool_calls"] > agent.get("max_tool_calls", 0):
                        raise ExecutorError("tool call limit exceeded")
                    if name in self.external_tools:
                        state["requesting"] = {
                            "call_id": call_id, "tool": name,
                            "arguments": call["arguments"],
                            "assistant_text": str(response.get("text", ""))[:8192]}
                        self._save(project_id, job_id, state)
                        request = self.runtime.request_tool(
                            project_id, job_id, agent_id, name,
                            call["arguments"], call_id,
                            timeout_seconds=self.tool_timeout)
                        state["pending"] = {
                            "request_id": request["request_id"],
                            "call_id": call_id, "tool": name,
                            "arguments": call["arguments"],
                            "assistant_text": str(response.get("text", ""))[:8192]}
                        self._save(project_id, job_id, state)
                        return None
                    if self.tool_executor is None:
                        return self._finish_error(project_id, agent_id, job_id,
                                                  "tool executor unavailable", state)
                    tool_result = self._call_tool(name, call["arguments"],
                                                  project_id, agent_id)
                    state["history"].append({
                        "tool": {"name": name, "arguments": call["arguments"]},
                        "result": tool_result, "call_id": call_id,
                        "assistant_text": str(response.get("text", ""))[:8192],
                        "untrusted": True})
                    self._save(project_id, job_id, state)
                self._save(project_id, job_id, state)
        except Exception as error:
            self._cancel_pending(project_id, state)
            if self.financial is not None:
                try:
                    if self.financial.state(project_id, job_id) == "dispatched":
                        self.financial.recover(project_id, job_id)
                except Exception:
                    pass
            try:
                from src.approval import ApprovalConflict
                code = ("approval_finance_blocked" if isinstance(error, ApprovalConflict)
                        else type(error).__name__)
                return self.runtime.finish(project_id, job_id, actor=agent_id,
                                           error=code)
            except Exception:
                return None

    def _complete(self, project_id, agent_id, job, model_id, state, response):
        self._save(project_id, job["job_id"], state)
        result = {"text": str(response["text"])[:8192], "model_id": model_id,
                  "tokens": dict(state["usage_totals"]),
                  "tool_calls": len(state["history"]),
                  "tool_history": state["history"]}
        cost = state["total_cost"]
        if self.financial is not None:
            self.financial.settle(project_id, job["job_id"], cost)
        done = self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                   result=result, cost_kopecks=cost)
        if self.remember_results and result["text"]:
            try:
                self.runtime.remember(project_id, f"agent:{agent_id}",
                                      f"{job['goal'][:200]} => {result['text'][:600]}",
                                      actor=agent_id)
            except Exception:
                pass
        try:
            self.runtime.reply_to_job(project_id, job["job_id"],
                                      result["text"][:4000], actor=agent_id)
        except Exception:
            pass
        if self.supervisor is not None:
            self.supervisor(project_id, agent_id, done)
        return done

    def run_project(self, project_id, agent_ids, *, workers=2, stop_event=None,
                    source="internal"):
        if type(workers) is not int or not 1 <= workers <= 16:
            raise ExecutorError("invalid workers")
        stop_event = stop_event or threading.Event()
        queue = list(agent_ids)

        def worker():
            while not stop_event.is_set():
                progressed = False
                for agent_id in queue:
                    if stop_event.is_set():
                        break
                    if self.run_once(project_id, agent_id, source=source) is not None:
                        progressed = True
                if not progressed:
                    break

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker) for _ in range(workers)]
            for future in futures:
                future.result()
        return self.runtime.list_jobs(project_id, limit=100)
