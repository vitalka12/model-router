"""Synthetic executor for AgentRuntime jobs.

The executor never calls a network provider. A model callable simulates the
decision and usage; a tool callable simulates tool results. Financial authority
stays in FinanceController/ApprovalGateway and is not duplicated here.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import time


class ExecutorError(ValueError):
    pass


class AgentExecutor:
    def __init__(self, runtime, model, *, tool_executor=None, supervisor=None,
                 financial=None, provisioner=None, cost_estimator=None,
                 max_steps=5, clock=None):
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
        self._clock = clock if callable(clock) else lambda: int(time.time())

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
                    self.runtime.requeue(project_id, job["job_id"])
                    return None
                if not self.financial.dispatch(project_id, job["job_id"], context["request_bytes"]):
                    return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                               error="dispatch_denied")
            history, total_cost, steps, step_index = [], 0, 0, 0
            tool_calls, total_tokens = 0, 0
            started = self._clock()
            limit_steps = min(self.max_steps, agent.get("max_steps", self.max_steps))
            while True:
                steps += 1
                if steps > limit_steps:
                    raise ExecutorError("tool step limit exceeded")
                if self._clock() - started > agent.get("max_seconds", 300):
                    raise ExecutorError("task time limit exceeded")
                estimate = self.cost_estimator(model_id, job["goal"]) if self.financial is not None else 0
                if self.financial is not None:
                    self.financial.record_step(project_id, job["job_id"],
                                               step_index, estimate)
                if step_index == 0:
                    response = self.model(model_id, job["goal"], tuple(agent["tools"]))
                else:
                    response = self.model(model_id, job["goal"], tuple(agent["tools"]),
                                          context=list(history))
                if not isinstance(response, dict) or "text" not in response:
                    raise ExecutorError("invalid model response")
                step_cost = response.get("cost_kopecks", 0)
                tokens = response.get("tokens", {})
                if isinstance(tokens, dict):
                    total_tokens += sum(value for value in tokens.values()
                                        if type(value) is int)
                    if total_tokens > agent.get("max_tokens", 0):
                        raise ExecutorError("token limit exceeded")
                if self.financial is not None and step_cost > estimate:
                    raise ExecutorError("step cost exceeds reserved estimate")
                total_cost += step_cost
                step_index += 1
                tool = response.get("tool")
                if tool is None:
                    break
                if not isinstance(tool, dict) or set(tool) != {"name", "arguments"}:
                    raise ExecutorError("invalid tool call")
                if tool["name"] not in agent["tools"]:
                    return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                               error="tool denied")
                if self.tool_executor is None:
                    return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                               error="tool executor unavailable")
                tool_calls += 1
                if tool_calls > agent.get("max_tool_calls", 0):
                    raise ExecutorError("tool call limit exceeded")
                tool_result = self.tool_executor(tool["name"], tool["arguments"])
                history.append({"tool": tool, "result": tool_result})
            result = {"text": str(response["text"])[:8192], "model_id": model_id,
                      "tokens": response.get("tokens", {}), "tool_calls": len(history),
                      "tool_history": history}
            cost = total_cost
            if self.financial is not None:
                self.financial.settle(project_id, job["job_id"], cost)
            done = self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                       result=result, cost_kopecks=cost)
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
                return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                           error=type(error).__name__)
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
