"""Owner → Anna → analyst/finance/marketing → report, on a local simulator.

No real provider, no paid request, no external project database. The test
covers delegation, local tools, runtime budgets, results, usage and the owner
report view.
"""

import json
import tempfile
import unittest

from src.agent_executor import AgentExecutor
from src.agent_runtime import AgentRuntime
from src.agent_toolbox import TEAM_TOOL_NAMES
from src.openai_compat import OpenAIChatClient
from tests.test_openai_compat import Simulator


def tool_schema(name):
    return {"type": "function", "function": {
        "name": name, "parameters": {"type": "object", "properties": {}}}}


class TeamAcceptanceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runtime = AgentRuntime(directory.name, max_parallel=4)
        self.runtime.initialize()
        scopes = ["job.submit", "job.delegate", "memory.read.own",
                  "memory.write.own", "chat.read", "chat.send"]
        self.runtime.register_agent(
            "anna", "cliner24", "Анна — генеральный директор",
            models=("m1",), tools=("crm",), scopes=scopes, budget_kopecks=1000)
        for agent_id, role in (("analyst", "Бизнес-аналитик"),
                               ("finance", "Финансовый директор"),
                               ("marketing", "Директор по маркетингу")):
            self.runtime.register_agent(
                agent_id, "cliner24", role, actor="anna", parent_id="anna",
                models=("m1",), tools=("crm",), scopes=["job.submit"],
                budget_kopecks=100)

    def model(self, simulator, agent_id, tools):
        client = OpenAIChatClient("deepseek-chat", "https://api.deepseek.com",
                                  "sk-test", simulator.exchange,
                                  capabilities=("tools",))

        def call(model_id, goal, available, context=None):
            history = json.dumps(context or [], ensure_ascii=False)[-6000:]
            result = client.complete(
                [{"role": "system", "content": "CLINER24 " + agent_id},
                 {"role": "user", "content": goal + "\n" + history}],
                tools=[tool_schema(name) for name in sorted(available)],
                max_tokens=128)
            calls = [{"id": item["id"], "name": item["name"],
                      "arguments": item["arguments"]}
                     for item in result.get("tool_calls", [])]
            return {"text": result["text"], "tool_calls": calls,
                    "cost_kopecks": 3,
                    "tokens": {"input": result["usage"]["input_tokens"],
                               "output": result["usage"]["output_tokens"]}}
        return call

    def test_owner_team_report(self):
        simulator = Simulator([
            # Anna distributes the analysis.
            {"text": "Распределяю", "usage": {"prompt_tokens": 30,
                                              "completion_tokens": 5,
                                              "total_tokens": 35},
             "tool_calls": [
                 {"id": "call-a", "name": "assign_task",
                  "arguments": {"agent_id": "analyst",
                                "goal": "проанализируй заказы"}},
                 {"id": "call-f", "name": "assign_task",
                  "arguments": {"agent_id": "finance",
                                "goal": "проверь расходы"}},
                 {"id": "call-m", "name": "assign_task",
                  "arguments": {"agent_id": "marketing",
                                "goal": "оцени каналы"}}]},
            # Anna's final answer for the delegation job.
            {"text": "Задачи распределены", "usage": {"prompt_tokens": 40,
                                                       "completion_tokens": 6,
                                                       "total_tokens": 46}},
            # Analyst uses a local tool, then reports.
            {"text": "Нужны данные", "usage": {"prompt_tokens": 20,
                                                "completion_tokens": 4,
                                                "total_tokens": 24},
             "tool_calls": [{"id": "call-t", "name": "crm",
                             "arguments": {"scope": "orders"}}]},
            {"text": "Аналитик: 42 заявки, рост 10%",
             "usage": {"prompt_tokens": 30, "completion_tokens": 8,
                       "total_tokens": 38}},
            {"text": "Финансист: расходы в норме",
             "usage": {"prompt_tokens": 25, "completion_tokens": 6,
                       "total_tokens": 31}},
            {"text": "Маркетолог: канал Telegram эффективен",
             "usage": {"prompt_tokens": 25, "completion_tokens": 6,
                       "total_tokens": 31}},
            # Owner asks Anna for the final report.
            {"text": "Отчёт: 42 заявки, бюджет в норме, Telegram эффективен",
             "usage": {"prompt_tokens": 50, "completion_tokens": 10,
                       "total_tokens": 60}},
        ])
        self.addCleanup(simulator.close)
        toolbox = __import__("src.agent_toolbox", fromlist=["AgentToolbox"]).AgentToolbox(
            self.runtime)
        anna = AgentExecutor(self.runtime, self.model(simulator, "anna", TEAM_TOOL_NAMES),
                             tool_executor=toolbox)
        job = self.runtime.submit("cliner24", "anna", "подготовь анализ заказов")
        done = anna.run_once("cliner24", "anna")
        self.assertEqual(done["state"], "done")
        child_jobs = [item for item in self.runtime.list_jobs("cliner24")
                      if item["agent_id"] in {"analyst", "finance", "marketing"}]
        self.assertEqual(len(child_jobs), 3)

        local = lambda name, arguments: {"name": name, "rows": 42,
                                          "arguments": arguments}
        for agent_id in ("analyst", "finance", "marketing"):
            executor = AgentExecutor(
                self.runtime, self.model(simulator, agent_id, ("crm",)),
                tool_executor=local)
            result = executor.run_once("cliner24", agent_id)
            self.assertEqual(result["state"], "done")
            self.assertTrue(result["job_id"].startswith("job-"))

        # Owner asks for the summary using the children's results.
        results = {item["agent_id"]: json.loads(item["result"])["text"]
                   for item in self.runtime.list_jobs("cliner24")
                   if item["agent_id"] in {"analyst", "finance", "marketing"}}
        summary_goal = "сформируй отчёт: " + json.dumps(results, ensure_ascii=False)
        summary_job = self.runtime.submit("cliner24", "anna", summary_goal)
        report = anna.run_once("cliner24", "anna")
        self.assertEqual(report["state"], "done")
        self.assertIn("Отчёт", json.loads(report["result"])["text"])

        jobs = self.runtime.list_jobs("cliner24", limit=100)
        self.assertTrue(all(item["state"] == "done" for item in jobs))
        usage = self.runtime.usage("cliner24")
        self.assertGreater(sum(item["tokens"] or 0 for item in usage), 0)
        self.assertEqual(self.runtime.get_agent("cliner24", "anna")["spent_kopecks"],
                         sum(item["cost_kopecks"] for item in jobs
                             if item["agent_id"] == "anna"))
        self.assertEqual(len(simulator.requests), 7)


if __name__ == "__main__":
    unittest.main()
