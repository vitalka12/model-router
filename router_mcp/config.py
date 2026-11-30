"""Загрузка и валидация конфигурации MODEL ROUTER."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import yaml

def strict_int(value):
    if type(value) is not int or not 0 <= value <= 2**63-1:
        raise ValueError("Invalid integer configuration")
    return value

def strict_bool(value):
    if type(value) is not bool:
        raise ValueError("Invalid boolean configuration")
    return value


CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "config", "config.yaml")


@dataclass
class RouterConfig:
    name: str
    version: str
    log_level: str
    log_stream: str

    daily_limit_kopecks: int
    timezone: str
    reset_time_msk: str

    max_failed_attempts: int

    required_for_paid: bool
    paid_requests_allowed: bool
    ttl_seconds: int

    panel_host: str
    panel_port: int

    unknown_cost_allowed: bool
    unverified_models_allowed: bool
    key_storage: str

    providers: List[Dict[str, Any]] = field(default_factory=list)
    models: List[Dict[str, Any]] = field(default_factory=list)

    @classmethod
    def load(cls, path: str = CONFIG_PATH) -> "RouterConfig":
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}

        router = raw.get("router", {})
        budget = raw.get("budget", {})
        escalation = raw.get("escalation", {})
        approval = raw.get("approval", {})
        panel = raw.get("local_panel", {})
        security = raw.get("security", {})

        return cls(
            name=router.get("name", "model-router"),
            version=router.get("version", "1.1.0"),
            log_level=router.get("log_level", "INFO"),
            log_stream=router.get("log_stream", "stderr"),
            daily_limit_kopecks=strict_int(budget.get("daily_limit_kopecks", 110000)),
            timezone=budget.get("timezone", "Europe/Moscow"),
            reset_time_msk=budget.get("reset_time_msk", "00:00"),
            max_failed_attempts=strict_int(escalation.get("max_failed_attempts", 3)),
            required_for_paid=strict_bool(approval.get("required_for_paid", True)),
            paid_requests_allowed=strict_bool(approval.get("paid_requests_allowed", False)),
            ttl_seconds=strict_int(approval.get("ttl_seconds", 600)),
            panel_host=panel.get("host", "127.0.0.1"),
            panel_port=strict_int(panel.get("port", 8765)),
            unknown_cost_allowed=strict_bool(security.get("unknown_cost_allowed", False)),
            unverified_models_allowed=strict_bool(security.get("unverified_models_allowed", False)),
            key_storage=security.get("key_storage", "dpapi"),
            providers=raw.get("providers", []),
            models=raw.get("models", []),
        )

    def get_provider(self, provider_id: str) -> Optional[Dict[str, Any]]:
        for p in self.providers:
            if p.get("id") == provider_id:
                return p
        return None

    def get_model(self, model_id: str) -> Optional[Dict[str, Any]]:
        for m in self.models:
            if m.get("id") == model_id:
                return m
        return None

    def get_models_by_level(self, level: str) -> List[Dict[str, Any]]:
        return [m for m in self.models if m.get("complexity_level") == level]
