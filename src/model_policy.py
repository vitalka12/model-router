"""Employee model policy on top of the existing TaskRouter/Classifier.

No second router: auto mode delegates ranking, cost, capability, provider
cooldown and financial checks to TaskRouter. Manual mode walks the employee's
ordered primary/fallback list and still asks TaskRouter to validate each one,
so a model is never chosen without budget, capability, cooldown and emergency
checks.
"""

from __future__ import annotations

from src.classifier import TaskClassifier
from src.provider_catalog import ProviderCatalog

LEVELS = {"L1": 1, "L2": 2, "L3": 3, "L4": 4, "L5": 5}
ROUTING_MODES = {"balanced", "cost", "quality", "speed", "free_only"}
PROTOCOLS_LOCAL = {"ollama"}


class ModelPolicyError(ValueError):
    pass


def _tokens(goal, input_tokens=None):
    if input_tokens is None:
        input_tokens = max(1, min(200000, len(goal) // 4))
    return [input_tokens, 1000, 0, 0, 0]


class ModelPolicy:
    def __init__(self, router, catalog, finance, project_id=None):
        self.router = router
        self.catalog = catalog
        self.finance = finance
        self.project_id = project_id

    def _configuration(self, model_id):
        try:
            model = self.catalog.model_configuration(model_id)
            state = self.catalog.model_state_snapshot(model_id)
            provider = self.catalog.get_provider_configuration(model["provider_id"])
        except Exception:
            return None, None, None
        return model, provider, state

    def _valid(self, model_id, policy, allowed, provider_ids, local_only):
        model, provider, state = self._configuration(model_id)
        if model is None:
            return False, "unknown_model"
        if model_id not in allowed:
            return False, "not_granted"
        if provider_ids and provider["provider_id"] not in provider_ids:
            return False, "provider_not_allowed"
        if local_only and provider["protocol"] not in PROTOCOLS_LOCAL:
            return False, "not_local"
        if not state.get("is_active") or not state.get("verified"):
            return False, "model_not_ready"
        if not provider.get("is_active") or not provider.get("verified"):
            return False, "provider_not_ready"
        minimum = int(policy.get("min_quality") or 0)
        if minimum and LEVELS.get(model.get("complexity_level", ""), 0) < minimum:
            return False, "quality_below_minimum"
        required = set(policy.get("required_capabilities") or ())
        if required and not required.issubset(set(model.get("capabilities") or ())):
            return False, "missing_capability"
        return True, None

    def choose(self, agent, goal, *, input_tokens=None, complexity_level=None):
        if not isinstance(goal, str) or not goal.strip():
            raise ModelPolicyError("invalid goal")
        policy = agent.get("policy") or {}
        if not isinstance(policy, dict):
            raise ModelPolicyError("invalid policy")
        mode = policy.get("model_mode", "auto")
        if mode not in {"auto", "manual"}:
            raise ModelPolicyError("invalid model mode")
        routing_mode = policy.get("routing_mode", "balanced")
        if routing_mode not in ROUTING_MODES:
            raise ModelPolicyError("invalid routing mode")
        granted = list(agent.get("models") or ())
        local = list(policy.get("local_models") or ())
        allowed = list(dict.fromkeys(granted + local))
        if not allowed:
            raise ModelPolicyError("no models granted")
        provider_ids = set(policy.get("allowed_providers") or ())
        local_only = bool(policy.get("local_only", False))
        max_cost = int(policy.get("max_cost_kopecks") or 0)
        capabilities = list(policy.get("required_capabilities") or ())
        tokens = _tokens(goal, input_tokens)
        level = complexity_level or TaskClassifier().classify(goal)["complexity_level"]
        if level not in LEVELS:
            raise ModelPolicyError("invalid complexity level")
        all_models = [item["model_id"] for item in self.catalog.list_models()]
        levels = [name for name in ("L1", "L2", "L3", "L4", "L5")
                  if LEVELS[name] >= LEVELS[level]]
        last_reason = "no_candidate"
        for try_level in levels:
            chosen, reason = self._select_at_level(
                goal, tokens, capabilities, try_level, mode, routing_mode,
                allowed, all_models, policy, provider_ids, local_only, max_cost)
            if chosen is not None:
                return chosen
            last_reason = reason or last_reason
        raise ModelPolicyError("no eligible model: " + str(last_reason))

    def _select_at_level(self, goal, tokens, capabilities, level, mode,
                         routing_mode, allowed, all_models, policy,
                         provider_ids, local_only, max_cost):
        excluded = set(all_models) - set(allowed)
        last_reason = "no_candidate"
        if mode == "manual":
            for candidate in allowed:
                exclude = set(all_models) - {candidate}
                result = self.router.recommend(
                    goal, tokens=tokens, capabilities=capabilities,
                    complexity_level=level, exclude_model_ids=tuple(sorted(exclude)),
                    mode="balanced")
                if result.get("recommended_model_id") != candidate:
                    last_reason = result.get("reason") or "not_eligible"
                    continue
                ok, reason = self._valid(candidate, policy, allowed, provider_ids,
                                         local_only)
                if not ok:
                    last_reason = reason
                    continue
                if max_cost and (result.get("max_cost_kopecks") or 0) > max_cost:
                    last_reason = "max_cost_exceeded"
                    continue
                return {"model_id": candidate,
                        "provider_id": result.get("recommended_provider_id"),
                        "complexity_level": level, "tokens": tokens,
                        "max_cost_kopecks": result.get("max_cost_kopecks"),
                        "requires_approval": result.get("requires_approval", True),
                        "mode": "manual", "reason": "manual_primary"}, None
            return None, last_reason
        for _ in range(len(allowed) + 1):
            result = self.router.recommend(
                goal, tokens=tokens, capabilities=capabilities,
                complexity_level=level, exclude_model_ids=tuple(sorted(excluded)),
                mode=routing_mode)
            chosen = result.get("recommended_model_id")
            if not chosen:
                return None, result.get("reason") or "routing_unavailable"
            ok, reason = self._valid(chosen, policy, allowed, provider_ids,
                                     local_only)
            if ok and (not max_cost
                       or (result.get("max_cost_kopecks") or 0) <= max_cost):
                return {"model_id": chosen,
                        "provider_id": result.get("recommended_provider_id"),
                        "complexity_level": level,
                        "tokens": tokens,
                        "max_cost_kopecks": result.get("max_cost_kopecks"),
                        "requires_approval": result.get("requires_approval", True),
                        "mode": "auto", "reason": result.get("reason")}, None
            last_reason = reason or "max_cost_exceeded"
            excluded.add(chosen)
        return None, last_reason

    def choose_for_job(self, project_id, agent, goal):
        return self.choose(agent, goal)["model_id"]
