"""Offline recommendation using the verified catalog and budget snapshot."""
from contextlib import closing

from src.approval import ApprovalConflict, ApprovalGateway
from src.free_execution import FreeExecution
from src.model_effectiveness import ModelEffectiveness
from src.classifier import TaskClassifier
from src.provider_catalog import ProviderCatalog
from src.escalation import EscalationManager
from src.shutdown import EmergencyShutdown

class TaskRouter:
    def __init__(self,config,finance=None): self.config=config; self.finance=finance
    def recommend(self,query,context_hint=None,*,tokens=None,capabilities=(),task_id=None,exclude_model_ids=(),complexity_level=None, mode="balanced", protocols=(), streaming=False, additional_usage=None, projected_usage=None, profile=None):
        if mode not in {"balanced", "free_only", "cost", "quality", "speed"}:
            raise ValueError("Invalid routing mode")
        if profile is not None:
            from src.learning import validate_profile
            profile = validate_profile(profile)
        if not isinstance(protocols, (list, tuple)) or any(type(value) is not str for value in protocols):
            raise ValueError("Invalid requested protocols")
        if type(streaming) is not bool:
            raise ValueError("Invalid streaming requirement")
        classification=TaskClassifier().classify(query,context_hint)
        result={**classification,'recommended_model_id':None,'estimated_cost_kopecks':None,'requires_approval':False,'paid_requests_allowed':False}
        if self.finance is None or tokens is None: return {**result,'reason':'missing_budget_or_token_bounds'}
        db=self.finance._db
        if EmergencyShutdown(db).is_stopped():
            return {**result, 'reason':'emergency_stop', 'routing_blocked':True}
        if task_id is not None:
            escalation=EscalationManager(db).check_escalation(task_id)
            if escalation['escalation_required']: return {**result,**escalation}
        budget=self.finance.get_budget()
        if budget['financial_lock_active'] or budget['clock_rollback_detected']: return {**result,'reason':'financial_lock_or_clock'}
        selected=ProviderCatalog(db).select_candidates(complexity_level or classification['complexity_level'],tokens,capabilities=capabilities,max_cost_kopecks=ApprovalGateway._available(budget), additional_usage=additional_usage, projected_usage=projected_usage)
        exclusions = list(selected["rejected"])
        eligible = []
        quota_refused = False
        policy = self.finance
        free_execution = FreeExecution(ApprovalGateway(db, policy)) if policy._policy_required else None
        with closing(db.connect()) as conn:
            conn.execute("BEGIN")
            try:
                agent = policy._trusted_task_agent(conn, task_id) if policy._policy_required else None
            except ApprovalConflict:
                return {**result, "reason": "unknown_agent"}
            now = db._now_utc()
            day = db._moscow_date_from_utc(now)
            for item in selected["candidates"]:
                identifier = item["model_id"]
                free = item["max_cost_kopecks"] == 0
                reason = None
                if identifier in exclude_model_ids:
                    reason = "explicitly_excluded"
                elif protocols and item["protocol"] not in protocols:
                    reason = "protocol_mismatch"
                elif streaming and (item["protocol"] != "openai_responses" or not free):
                    reason = "streaming_unavailable"
                elif policy._policy_required and not policy.agent_can_select(agent, identifier, item["provider_id"]):
                    reason = "agent_scope"
                elif free and (not policy.free_quota.available(identifier, item["total_tokens"])
                               or (free_execution and not free_execution._agent_available(
                                   conn, agent, item["total_tokens"], int(now.timestamp()),
                               ))):
                    quota_refused = True
                    reason = "free_quota_unavailable"
                elif not free and mode == "free_only":
                    reason = "free_only"
                elif not free:
                    reason = policy._approval_limit_reason(conn, {
                        **item, "agent_id": agent, "task_id": task_id, "policy_hash": policy._policy_hash,
                    }, item["max_cost_kopecks"], day)
                if reason:
                    exclusions.append({"model_id": identifier, "reason": reason})
                else:
                    eligible.append(item)

        if quota_refused and not any(item["max_cost_kopecks"] == 0 for item in eligible):
            exclusions.extend({"model_id": item["model_id"], "reason": "paid_fallback_requires_explicit_selection"}
                              for item in eligible)
            eligible.clear()

        details = {
            "excluded_candidates": exclusions, "catalog_revision": selected["catalog_revision"],
            "policy_version": policy._policy_hash, "routing_mode": mode,
            "eligible_candidates": [item["model_id"] for item in eligible],
        }
        if not eligible:
            return {**result, **details, "reason": "free_quota_unavailable" if quota_refused else "no_eligible_model"}

        observed = {
            item["model_id"]: item for item in ModelEffectiveness(db).get_model_effectiveness()["models"]
            if item["sufficient_sample"]
        } if mode in {"quality", "speed", "balanced"} or profile is not None else {}

        def rank(item):
            evidence = observed.get(item["model_id"], {})
            quality = evidence.get("success_rate_percent")
            speed = evidence.get("average_duration_seconds")
            cost = item["max_cost_kopecks"]
            if mode == "quality":
                preference = (quality is None, -(quality or 0), cost)
            elif mode == "speed":
                preference = (speed is None, speed or 0, cost)
            elif mode == "balanced":
                preference = (cost, quality is None, -(quality or 0), speed is None, speed or 0)
            else:
                preference = (cost,)
            return (cost > 0, *preference, -item["provider_priority"], -item["model_priority"],
                    item["context_window_tokens"] - item["total_tokens"], item["model_id"])

        if profile is not None:
            from src.learning import rank_candidates
            model = rank_candidates(eligible, observed, profile)
        else:
            model = min(eligible, key=rank)
        exclusions.extend({"model_id": item["model_id"], "reason": "lower_catalog_rank"}
                          for item in eligible if item is not model)
        cost = model["max_cost_kopecks"]
        evidence = observed.get(model["model_id"], {})
        return {**result, **details, "recommended_model_id": model["model_id"],
                "estimated_cost_kopecks": cost, "max_cost_kopecks": cost,
                "cost_basis": "conservative_usage_bounds", "confirmed_cost_kopecks": None,
                "projected_cost_kopecks": model["projected_cost_kopecks"],
                "requires_approval": cost > 0,
                "recommended_provider_id": model["provider_id"], "tariff_version": model["tariff_version"], "protocol": model["protocol"],
                "quota_state": "available" if cost == 0 else "not_applicable",
                "availability": "unknown", "speed": evidence.get("average_duration_seconds", "unknown"),
                "quality": evidence.get("success_rate_percent", "unknown"),
                "reason": "recommendation_only"}
