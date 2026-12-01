"""Synthetic executor for AgentRuntime jobs.

The executor never calls a network provider. A model callable simulates the
decision and usage; a tool callable simulates tool results. Financial authority
stays in FinanceController/ApprovalGateway and is not duplicated here.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import inspect
import threading
import time

from src.agent_toolbox import TEAM_TOOL_NAMES


class ExecutorError(ValueError):
    pass


class AgentExecutor:
    def __init__(self, runtime, model, *, tool_executor=None, supervisor=None,
                 financial=None, provisioner=None, cost_estimator=None,
                 max_steps=5, clock=None, context_builder=None, remember_results=True):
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
        self.context_builder = context_builder
        self.remember_results = bool(remember_results)
        self._clock = clock if callable(clock) else lambda: int(time.time())
        try:
            self._accepts_memory = "memory" in inspect.signature(model).parameters
        except (TypeError, ValueError):
            self._accepts_memory = False
        try:
            parameters = inspect.signature(tool_executor).parameters if tool_executor else {}
            self._tool_context = ("project_id" in parameters or "agent_id" in parameters
                                  or any(p.kind is inspect.Parameter.VAR_KEYWORD
                                         for p in parameters.values()))
        except (TypeError, ValueError):
            self._tool_context = False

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

    def _model(self, model_id, goal, tools, history, memory):
        kwargs = {"context": list(history)} if history else {}
        if memory and self._accepts_memory:
            kwargs["memory"] = memory
        return self.model(model_id, goal, tools, **kwargs)

    def run_once(self, project_id, agent_id):
        try:
            job = self.runtime.claim(project_id, agent_id)
        except Exception:
            return None
        if job is None:
            return None
        try:
            agent = self.runtime.get_agent(project_id, agent_id)
            if not agent["active"]:
                return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                           error="agent unavailable")
            if not agent["models"]:
                return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                           error="no model granted")
            model_id = agent["models"][0]
            if self.financial is not None:
                from src.agent_finance import ApprovalPending, FinanceBridgeError
                state = self.financial.state(project_id, job["job_id"])
                context = None
                try:
                    if state is None:
                        context = self.provisioner(project_id, job, agent, model_id)
                    if state == "uncertain":
                        return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                                   error="financial_uncertain")
                    if state == "settled":
                        return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                                   error="result_recovery_required")
                    if state in {"dispatched", "reserved"}:
                        # A previous attempt was interrupted. Never send the paid
                        # request again: reconcile and finish without re-dispatch.
                        try:
                            self.financial.recover(project_id, job["job_id"])
                        except Exception:
                            pass
                        return self.runtime.finish(
                            project_id, job["job_id"], actor=agent_id,
                            error=("financial_uncertain_previous_attempt"
                                   if state == "dispatched" else "reservation_recovered"))
                    if context is None:
                        row = self.financial._row(project_id, job["job_id"])
                        context = {"task_id": row["task_id"], "attempt_id": row["attempt_id"],
                                   "approval_id": row["approval_id"],
                                   "request_bytes": row["request_bytes"],
                                   "max_cost_kopecks": row["max_cost_kopecks"]}
                    operation = self.financial.prepare(
                        project_id, job["job_id"], **context,
                    )
                except ApprovalPending:
                    self.runtime.wait_for_approval(project_id, job["job_id"])
                    return None
                if not self.financial.dispatch(project_id, job["job_id"], context["request_bytes"]):
                    return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                               error="dispatch_denied")
            context = self.context_builder(project_id, agent, job) if self.context_builder else None
            memory_text = context["text"] if context and context.get("text") else None
            history, total_cost, steps, step_index = [], 0, 0, 0
            tool_calls, total_tokens, usage_totals = 0, 0, {}
            started = self._clock()
            limit_steps = min(self.max_steps, agent.get("max_steps", self.max_steps))
            while True:
                steps += 1
                if steps > limit_steps:
                    raise ExecutorError("tool step limit exceeded")
                if self._clock() - started > agent.get("max_seconds", 300):
                    raise ExecutorError("task time limit exceeded")
                current = self.runtime.get_agent(project_id, agent_id)
                if not current["active"]:
                    self._abort_financial(project_id, job["job_id"])
                    return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                               error="agent revoked")
                if model_id not in current["models"]:
                    self._abort_financial(project_id, job["job_id"])
                    return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                               error="model revoked")
                agent = current
                estimate = self.cost_estimator(model_id, job["goal"]) if self.financial is not None else 0
                if self.financial is not None:
                    self.financial.record_step(project_id, job["job_id"],
                                               step_index, estimate)
                available = set(agent["tools"])
                if "job.delegate" in agent.get("scopes", ()):
                    available.update(TEAM_TOOL_NAMES)
                response = self._model(model_id, job["goal"], tuple(sorted(available)),
                                       history, memory_text)
                if not isinstance(response, dict) or "text" not in response:
                    raise ExecutorError("invalid model response")
                step_cost = response.get("cost_kopecks", 0)
                tokens = response.get("tokens", {})
                if isinstance(tokens, dict):
                    for name, value in tokens.items():
                        if type(value) is int:
                            usage_totals[name] = usage_totals.get(name, 0) + value
                    total_tokens = sum(usage_totals.values())
                    if total_tokens > agent.get("max_tokens", 0):
                        raise ExecutorError("token limit exceeded")
                if self.financial is not None and step_cost > estimate:
                    raise ExecutorError("step cost exceeds reserved estimate")
                total_cost += step_cost
                step_index += 1
                calls = response.get("tool_calls")
                if calls is None:
                    legacy = response.get("tool")
                    calls = [legacy] if legacy is not None else []
                if not isinstance(calls, (list, tuple)) or len(calls) > 32:
                    raise ExecutorError("invalid tool calls")
                if not calls:
                    break
                for call in calls:
                    if (not isinstance(call, dict)
                            or not set(call) <= {"name", "arguments", "id"}):
                        raise ExecutorError("invalid tool call")
                    if "name" not in call or "arguments" not in call:
                        raise ExecutorError("invalid tool call")
                    if call["name"] not in available:
                        self._abort_financial(project_id, job["job_id"])
                        return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                                   error="tool denied")
                    if self.tool_executor is None:
                        self._abort_financial(project_id, job["job_id"])
                        return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                                   error="tool executor unavailable")
                    tool_calls += 1
                    if tool_calls > agent.get("max_tool_calls", 0):
                        raise ExecutorError("tool call limit exceeded")
                    tool_result = self._call_tool(call["name"], call["arguments"],
                                                  project_id, agent_id)
                    history.append({"tool": {"name": call["name"],
                                             "arguments": call["arguments"]},
                                    "result": tool_result,
                                    "call_id": call.get("id"),
                                    "assistant_text": str(response.get("text", ""))[:8192]})
            result = {"text": str(response["text"])[:8192], "model_id": model_id,
                      "tokens": dict(usage_totals), "tool_calls": len(history),
                      "tool_history": history}
            cost = total_cost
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
                self.runtime.reply_to_job(project_id, job["job_id"], result["text"][:4000],
                                          actor=agent_id)
            except Exception:
                pass
            if self.supervisor is not None:
                self.supervisor(project_id, agent_id, done)
            return done
        except Exception as error:
            if self.financial is not None:
                try:
                    if self.financial.state(project_id, job["job_id"]) == "dispatched":
                        self.financial.recover(project_id, job["job_id"])
                except Exception:
                    pass
            try:
                from src.approval import ApprovalConflict
                code = ("approval_finance_blocked" if isinstance(error, ApprovalConflict)
                        else type(error).__name__)
                return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                           error=code)
            except Exception:
                return None

    def run_project(self, project_id, agent_ids, *, workers=2, stop_event=None):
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
                    if self.run_once(project_id, agent_id) is not None:
                        progressed = True
                if not progressed:
                    break

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker) for _ in range(workers)]
            for future in futures:
                future.result()
        return self.runtime.list_jobs(project_id, limit=100)
