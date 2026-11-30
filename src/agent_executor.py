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
    def __init__(self, runtime, model, *, tool_executor=None, supervisor=None, clock=None):
        if not callable(model):
            raise ExecutorError("model callable required")
        if tool_executor is not None and not callable(tool_executor):
            raise ExecutorError("tool executor must be callable")
        self.runtime, self.model = runtime, model
        self.tool_executor, self.supervisor = tool_executor, supervisor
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
            response = self.model(model_id, job["goal"], tuple(agent["tools"]))
            if not isinstance(response, dict) or "text" not in response:
                raise ExecutorError("invalid model response")
            result = {"text": str(response["text"])[:8192], "model_id": model_id,
                      "tokens": response.get("tokens", {})}
            tool = response.get("tool")
            if tool is not None:
                if not isinstance(tool, dict) or set(tool) != {"name", "arguments"}:
                    raise ExecutorError("invalid tool call")
                if tool["name"] not in agent["tools"]:
                    return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                               error="tool denied")
                if self.tool_executor is None:
                    return self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                               error="tool executor unavailable")
                result["tool_result"] = self.tool_executor(tool["name"], tool["arguments"])
            cost = response.get("cost_kopecks", 0)
            done = self.runtime.finish(project_id, job["job_id"], actor=agent_id,
                                       result=result, cost_kopecks=cost)
            if self.supervisor is not None:
                self.supervisor(project_id, agent_id, done)
            return done
        except Exception as error:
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
