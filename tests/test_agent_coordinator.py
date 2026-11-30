import unittest

from src.agent_coordinator import DispatchError, build_plan


def agent(agent_id, role, capabilities, *, online=True):
    return {"agent_id": agent_id, "role": role, "kind": "cli", "online": online,
            "capabilities": capabilities}


def model(model_id, provider_id, cost, *, source="local", free=None, approval=None):
    if free is None:
        free = cost == 0
    if approval is None:
        approval = cost > 0
    return {"model_id": model_id, "provider_id": provider_id, "cost_kopecks": cost,
            "free": free, "requires_approval": approval,
            "execution_allowed": False, "source": source}


AGENTS = [
    agent("cline-1", "cline", ("execute", "review")),
    agent("codex-1", "codex", ("execute", "code")),
    agent("claude-1", "claude", ("execute",), online=False),
]
MODELS = [
    model("local-free", "local", 0),
    model("provider-paid", "remote", 100, source="provider"),
]


class AgentCoordinatorTests(unittest.TestCase):
    def test_plan_uses_online_agents_and_provider_models(self):
        plan = build_plan("Synthetic task", AGENTS, MODELS, requester_id="cline-1")
        self.assertEqual(plan["reason"], "plan_only")
        self.assertTrue(plan["provider_models_available"])
        self.assertEqual(len(plan["available_agents"]), 2)
        self.assertEqual(len(plan["assignments"]), 2)
        self.assertEqual(plan["assignments"][1]["source"], "provider")
        self.assertTrue(plan["assignments"][1]["requires_approval"])
        self.assertFalse(plan["assignments"][1]["execution_allowed"])
        self.assertFalse(plan["execution_allowed"])
        self.assertFalse(plan["paid_requests_allowed"])

    def test_required_capability_filters_agents(self):
        plan = build_plan("Review task", AGENTS, MODELS, requester_id="cline-1",
                          required_capabilities=("review",))
        self.assertEqual([item["agent_id"] for item in plan["available_agents"]], ["cline-1"])

    def test_no_online_agent_is_reported(self):
        plan = build_plan("Task", AGENTS, MODELS, requester_id="cline-1",
                          required_capabilities=("research",))
        self.assertEqual(plan["reason"], "no_available_agents")
        self.assertEqual(plan["assignments"], [])

    def test_validation(self):
        with self.assertRaises(DispatchError):
            build_plan("", AGENTS, MODELS, requester_id="cline-1")
        with self.assertRaises(DispatchError):
            build_plan("Task", AGENTS, MODELS, requester_id="bad id")
        with self.assertRaises(DispatchError):
            build_plan("Task", AGENTS, MODELS, requester_id="cline-1",
                       required_capabilities=("unknown",))
        with self.assertRaises(DispatchError):
            build_plan("Task", [{"agent_id": "a"}], MODELS, requester_id="cline-1")
        broken = model("broken", "provider", 0)
        broken["execution_allowed"] = True
        with self.assertRaises(DispatchError):
            build_plan("Task", AGENTS, [broken], requester_id="cline-1")
        broken_model = model("broken", "provider", 0)
        broken_model["source"] = "network"
        with self.assertRaises(DispatchError):
            build_plan("Task", AGENTS, [broken_model], requester_id="cline-1")


if __name__ == "__main__":
    unittest.main()
