"""Synthetic external integration registry.

No network, keys or paid execution. Adapters are local callables that sign a
canonical result with a synthetic HMAC key. The service enforces permissions,
replay control, emergency stop and finance limits before any adapter call.
"""

from __future__ import annotations

from hashlib import sha256
import hmac
import json
import re

from src.data_protection import mask_secrets

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
_KINDS = frozenset({"rest", "webhook"})


class IntegrationError(ValueError):
    pass


class IntegrationDenied(PermissionError):
    pass


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _key(value):
    if isinstance(value, bytes) and value:
        return value
    if isinstance(value, str) and value:
        return value.encode("utf-8")
    raise IntegrationError("signature key required")


def _task(value):
    if not isinstance(value, dict) or set(value) != {"goal", "payload"}:
        raise IntegrationError("invalid structured task")
    if not isinstance(value["goal"], str) or not value["goal"].strip() or len(value["goal"]) > 4096:
        raise IntegrationError("invalid task goal")
    if not isinstance(value["payload"], dict) or len(value["payload"]) > 32:
        raise IntegrationError("invalid task payload")
    try:
        encoded = _canonical(value["payload"])
    except (TypeError, ValueError) as error:
        raise IntegrationError("invalid task payload") from error
    if len(encoded) > 16384:
        raise IntegrationError("task payload too large")
    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if mask_secrets(text) != text:
        raise IntegrationDenied("secret in task")
    return value


class IntegrationRegistry:
    def __init__(self):
        self._items = {}

    def register(self, name, adapter, *, kind="webhook", allowed_agents=(), max_cost_kopecks=0):
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise IntegrationError("invalid integration name")
        if kind not in _KINDS:
            raise IntegrationError("invalid integration kind")
        if not callable(getattr(adapter, "submit", None)):
            raise IntegrationError("adapter must provide submit()")
        if isinstance(allowed_agents, (str, bytes)) or not isinstance(allowed_agents, (tuple, list)):
            raise IntegrationError("invalid allowed agents")
        allowed = tuple(sorted(set(allowed_agents)))
        if any(not isinstance(agent, str) or not _NAME.fullmatch(agent) for agent in allowed):
            raise IntegrationError("invalid allowed agent")
        if type(max_cost_kopecks) is not int or max_cost_kopecks != 0:
            raise IntegrationError("paid integrations are disabled")
        if name in self._items:
            raise IntegrationError("integration already registered")
        self._items[name] = {"adapter": adapter, "kind": kind,
                             "allowed_agents": allowed, "max_cost_kopecks": 0}
        return name

    def get(self, name):
        if not isinstance(name, str) or name not in self._items:
            raise IntegrationError("unknown integration")
        return self._items[name]

    def names(self):
        return sorted(self._items)


class SyntheticAdapter:
    def __init__(self, *, key, result=None, fail=False):
        self._key = _key(key)
        self.result = result if result is not None else {"ok": True}
        if not isinstance(self.result, dict):
            raise IntegrationError("adapter result must be an object")
        self.fail = fail

    def sign(self, result):
        return hmac.new(self._key, _canonical(result), sha256).hexdigest()

    def submit(self, task):
        if self.fail:
            raise RuntimeError("synthetic adapter failure")
        return {"result": dict(self.result), "signature": self.sign(self.result)}


class ExternalIntegrationService:
    def __init__(self, registry):
        if not isinstance(registry, IntegrationRegistry):
            raise IntegrationError("registry required")
        self.registry = registry
        self.audit = []
        self._seen = set()

    def execute(self, request, *, agent_id, stopped, budget_available_kopecks, signature_key):
        if not isinstance(request, dict) or set(request) != {
            "integration", "operation_id", "task", "max_cost_kopecks",
        }:
            raise IntegrationError("invalid integration request")
        name = request["integration"]
        operation = request["operation_id"]
        if not isinstance(operation, str) or not _NAME.fullmatch(operation):
            raise IntegrationError("invalid operation id")
        if not isinstance(agent_id, str) or not _NAME.fullmatch(agent_id):
            raise IntegrationError("invalid agent id")
        if type(stopped) is not bool:
            raise IntegrationError("invalid shutdown state")
        if type(budget_available_kopecks) is not int or budget_available_kopecks < 0:
            raise IntegrationError("invalid available budget")
        if type(request["max_cost_kopecks"]) is not int:
            raise IntegrationError("invalid cost")
        if request["max_cost_kopecks"] > budget_available_kopecks:
            raise IntegrationDenied("budget_unavailable")
        if request["max_cost_kopecks"] != 0:
            raise IntegrationDenied("paid execution disabled")
        key = _key(signature_key)
        task = _task(request["task"])
        item = self.registry.get(name)
        if item["allowed_agents"] and agent_id not in item["allowed_agents"]:
            raise IntegrationDenied("agent not allowed")
        if stopped:
            raise IntegrationDenied("emergency_stop")
        replay = (name, operation)
        if replay in self._seen:
            raise IntegrationDenied("replay")
        self._seen.add(replay)
        self.audit.append({"integration": name, "operation_id": operation,
                           "agent_id": agent_id, "status": "started"})
        try:
            response = item["adapter"].submit(dict(task))
            if not isinstance(response, dict) or set(response) != {"result", "signature"}:
                raise IntegrationError("invalid adapter response")
            expected = hmac.new(key, _canonical(response["result"]), sha256).hexdigest()
            if not isinstance(response["signature"], str) or not hmac.compare_digest(
                expected, response["signature"],
            ):
                raise IntegrationError("unauthenticated response")
            result = response["result"]
        except Exception:
            self.audit[-1] = {**self.audit[-1], "status": "uncertain"}
            return {"status": "uncertain", "reason": "adapter_or_response",
                    "execution_allowed": False, "paid_execution_allowed": False}
        self.audit[-1] = {**self.audit[-1], "status": "success"}
        return {"status": "success", "result": result,
                "execution_allowed": False, "paid_execution_allowed": False}
