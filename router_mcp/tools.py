"""Базовые инструменты MCP: get_router_status, list_models, get_budget.

Ни один инструмент не позволяет модели одобрять расходы, менять лимиты
или отключать маршрутизатор.
"""

from __future__ import annotations

from typing import Any, Dict, List

from router_mcp.config import RouterConfig
from src.recovery import recover
from src.database import DatabaseError
from src.provider_catalog import ProviderCatalog
from src.tariff import UnknownTariffError


def make_tools(config: RouterConfig, finance=None) -> Dict[str, callable]:
    """Создать набор инструментов MCP на основе конфигурации."""

    def catalog():
        if finance is None or finance._db is None:
            raise RuntimeError("Catalog database not configured")
        return ProviderCatalog(finance._db)

    def get_router_status() -> Dict[str, Any]:
        """Вернуть текущее состояние маршрутизатора, бюджет и флаги."""
        status = "financial_unavailable"
        if finance is not None:
            try:
                diagnostics = recover(finance)
                status = "financial_locked" if diagnostics["financial_lock_active"] else "running"
            except (DatabaseError, RuntimeError):
                pass
        providers_count = models_count = None
        try:
            providers_count = len(catalog().list_providers())
            models_count = len(catalog().list_models())
        except (DatabaseError, RuntimeError):
            pass
        return {
            "name": config.name,
            "version": config.version,
            "status": status,
            "daily_limit_kopecks": config.daily_limit_kopecks,
            "timezone": config.timezone,
            "reset_time_msk": config.reset_time_msk,
            "max_failed_attempts": config.max_failed_attempts,
            "paid_requests_allowed": False,
            "required_for_paid": config.required_for_paid,
            "unknown_cost_allowed": config.unknown_cost_allowed,
            "local_panel_host": config.panel_host,
            "local_panel_port": config.panel_port,
            "providers_count": providers_count,
            "models_count": models_count,
        }

    def list_models(complexity_level: str | None = None) -> Dict[str, Any]:
        """Список моделей. При указании complexity_level (L1..L5) фильтрует по уровню."""
        models = catalog().list_models(complexity_level)
        return {"models": [{**m, "id": m["model_id"]} for m in models], "count": len(models)}

    def list_providers() -> dict:
        providers = catalog().list_providers()
        return {"providers": providers, "count": len(providers)}

    def get_provider_info(provider_id: str) -> dict:
        for provider in catalog().list_providers():
            if provider["provider_id"] == provider_id:
                return provider
        raise ValueError("Provider not found")

    def get_model_info(model_id: str) -> dict:
        for model in catalog().list_models():
            if model["model_id"] == model_id:
                return model
        raise ValueError("Model not found")

    def estimate_request_cost(model_id: str, input_tokens: int, output_tokens: int,
                              cache_read_tokens: int = 0, cache_write_tokens: int = 0,
                              reasoning_tokens: int = 0) -> dict:
        tokens = [input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens]
        if any(type(v) is not int or not 0 <= v <= 2**63-1 for v in tokens):
            raise ValueError("Invalid token bounds")
        try:
            estimate = catalog().estimate(model_id, tokens)
        except UnknownTariffError:
            return {"cost_known": False, "max_cost_kopecks": None, "execution_allowed": False, "paid_requests_allowed": False}
        budget = finance.get_budget()
        return {**estimate, "cost_known": True, "execution_allowed": False,
                "within_router_budget": bool(budget["can_reserve"] and estimate["max_cost_kopecks"] <= budget["available_kopecks"])}

    def get_budget() -> Dict[str, Any]:
        """Вернуть дневной бюджет и остаток (в копейках). Реальные траты на этом этапе отсутствуют."""
        if finance is None:
            raise RuntimeError("Financial database not configured")
        diagnostics = recover(finance)
        budget = finance.get_budget()
        return {**budget, "daily_limit_kopecks": budget["limit_kopecks"],
                "remaining_kopecks": budget["available_kopecks"],
                "timezone": config.timezone, "reset_time_msk": config.reset_time_msk,
                "paid_requests_allowed": False, "recovery": diagnostics}

    return {
        "get_router_status": get_router_status,
        "list_models": list_models,
        "get_budget": get_budget,
        "list_providers": list_providers,
        "get_provider_info": get_provider_info,
        "get_model_info": get_model_info,
        "estimate_request_cost": estimate_request_cost,
    }