"""Planning-only task distribution between local agents and catalog models.

The plan never executes a model, reserves money or approves spending. Paid
catalog models are listed with requires_approval=True and execution_allowed=False.
"""

from __future__ import annotations

import re

CAPABILITIES = frozenset({
    "route", "execute", "review", "research", "analyze", "code", "docs",
})
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


class DispatchError(ValueError):
    pass


def _identifier(value, name):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise DispatchError("invalid " + name)
    return value


def _agent(value):
    if not isinstance(value, dict):
        raise DispatchError("invalid agent")
    required = {"agent_id", "role", "kind", "online", "capabilities"}
    if not required <= set(value):
        raise DispatchError("invalid agent")
    _identifier(value["agent_id"], "agent id")
    if not isinstance(value["role"], str) or not isinstance(value["kind"], str):
        raise DispatchError("invalid agent role")
    if type(value["online"]) is not bool:
        raise DispatchError("invalid agent state")
    capabilities = value["capabilities"]
    if isinstance(capabilities, (str, bytes)) or not isinstance(capabilities, (tuple, list)):
        raise DispatchError("invalid capabilities")
    capabilities = tuple(sorted(set(capabilities)))
    if any(not isinstance(item, str) or item not in CAPABILITIES for item in capabilities):
        raise DispatchError("invalid capability")
    return {
        "agent_id": value["agent_id"], "role": value["role"], "kind": value["kind"],
        "online": value["online"], "capabilities": capabilities,
        "db_path": value.get("db_path"),
    }


def _model(value):
    if not isinstance(value, dict):
        raise DispatchError("invalid model")
    required = {"model_id", "provider_id", "cost_kopecks", "free",
                "requires_approval", "execution_allowed", "source"}
    if not required <= set(value):
        raise DispatchError("invalid model")
    _identifier(value["model_id"], "model id")
    _identifier(value["provider_id"], "provider id")
    if type(value["cost_kopecks"]) is not int or value["cost_kopecks"] < 0:
        raise DispatchError("invalid model cost")
    if type(value["free"]) is not bool or type(value["requires_approval"]) is not bool:
        raise DispatchError("invalid model flags")
    if value["execution_allowed"] is not False:
        raise DispatchError("model execution must stay disabled")
    if value["source"] not in {"local", "provider"}:
        raise DispatchError("invalid model source")
    return {
        "model_id": value["model_id"], "provider_id": value["provider_id"],
        "cost_kopecks": value["cost_kopecks"], "free": value["free"],
        "requires_approval": value["requires_approval"],
        "execution_allowed": False, "source": value["source"],
    }


def build_plan(goal, agents, models, *, requester_id, required_capabilities=()):
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 200000:
        raise DispatchError("invalid goal")
    requester_id = _identifier(requester_id, "requester id")
    if isinstance(required_capabilities, (str, bytes)) or not isinstance(
        required_capabilities, (tuple, list)
    ):
        raise DispatchError("invalid required capabilities")
    required = tuple(sorted(set(required_capabilities)))
    if any(item not in CAPABILITIES for item in required):
        raise DispatchError("invalid required capability")
    if not isinstance(agents, (tuple, list)) or len(agents) > 128:
        raise DispatchError("invalid agents")
    if not isinstance(models, (tuple, list)) or len(models) > 256:
        raise DispatchError("invalid models")
    prepared_agents = [_agent(value) for value in agents]
    prepared_models = [_model(value) for value in models]
    available = [
        agent for agent in prepared_agents
        if agent["online"] and set(required) <= set(agent["capabilities"])
    ]
    executors = [agent for agent in available if "execute" in agent["capabilities"]]
    if not executors:
        executors = available
    provider_models = [model for model in prepared_models if model["source"] == "provider"]
    result = {
        "goal": goal,
        "requester_id": requester_id,
        "required_capabilities": list(required),
        "available_agents": available,
        "models": prepared_models,
        "assignments": [],
        "provider_models_available": bool(provider_models),
        "plan_only": True,
        "execution_allowed": False,
        "paid_requests_allowed": False,
    }
    if not executors:
        return {**result, "reason": "no_available_agents"}
    assignments = []
    for index, model in enumerate(prepared_models):
        agent = executors[index % len(executors)]
        assignments.append({
            "agent_id": agent["agent_id"],
            "model_id": model["model_id"],
            "provider_id": model["provider_id"],
            "source": model["source"],
            "cost_kopecks": model["cost_kopecks"],
            "requires_approval": model["requires_approval"],
            "execution_allowed": False,
        })
    return {**result, "assignments": assignments, "reason": "plan_only"}
