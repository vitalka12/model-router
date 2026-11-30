"""Timeweb AI Gateway integration with synthetic HTTP exchanges.

No real network request is made by this module. A transport callable receives
(method, path, body) and returns (status, payload); production wiring is left
to a future acceptance stage. Keys stay in DPAPI and are never read here.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog

BASE_URL = "https://api.timeweb.ai/v1"
KNOWN_MODELS = (
    {"id": "deepseek-v3", "name": "DeepSeek V3", "context_window": 65536,
     "max_output_tokens": 8192, "capabilities": ["tools"]},
    {"id": "qwen3-235b", "name": "Qwen3 235B", "context_window": 131072,
     "max_output_tokens": 8192, "capabilities": ["tools", "json"]},
)


class TimewebError(ValueError):
    pass


class SyntheticTimewebTransport:
    """Deterministic OpenAI-compatible fixture used by tests and the panel."""

    synthetic = True

    def __init__(self, models=None):
        self.models = list(KNOWN_MODELS if models is None else models)

    def __call__(self, method, path, body=None):
        if method == "GET" and path.rstrip("/").endswith("/models"):
            return 200, {"object": "list",
                         "data": [{"id": item["id"], "object": "model"} for item in self.models]}
        if method == "POST" and path.rstrip("/").endswith("/chat/completions"):
            return 200, {"id": "synthetic", "object": "chat.completion",
                         "model": (body or {}).get("model", "synthetic"),
                         "choices": [{"index": 0, "message": {"role": "assistant",
                                                              "content": "synthetic reply"},
                                      "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                   "total_tokens": 15}}
        return 404, {"error": {"code": "not_found"}}


class TimewebGateway:
    def __init__(self, catalog, transport=None, *, base_url=BASE_URL):
        if not isinstance(catalog, ProviderCatalog):
            raise TimewebError("catalog required")
        if not callable(transport):
            raise TimewebError("transport must be callable")
        self.catalog, self.transport, self.base_url = catalog, transport, base_url

    def _provider(self, provider_id):
        try:
            provider = self.catalog.get_provider_configuration(provider_id)
        except KeyError:
            raise TimewebError("provider not found") from None
        if provider.get("is_archived"):
            raise TimewebError("provider is archived")
        return provider

    def check_connection(self, provider_id, *, synthetic=True):
        provider = self._provider(provider_id)
        status, payload = self.transport("GET", "/models")
        if status != 200 or not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise TimewebError("connection check failed")
        return {
            "provider_id": provider_id,
            "base_url": provider.get("base_url") or self.base_url,
            "synthetic": bool(getattr(self.transport, "synthetic", False) and synthetic),
            "has_api_key": bool(provider.get("has_api_key")),
            "models": len(payload["data"]),
            "ok": True,
        }

    def import_models(self, provider_id, *, complexity_level="L3", capabilities=("tools",)):
        """Register missing models as inactive and unverified. Never activates."""
        self._provider(provider_id)
        status, payload = self.transport("GET", "/models")
        if status != 200 or not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise TimewebError("model catalog unavailable")
        known = {model["model_id"] for model in self.catalog.list_models()}
        known_api = {model["api_model_id"] for model in self.catalog.list_models()
                     if model["provider_id"] == provider_id}
        created, skipped = [], []
        for entry in payload["data"]:
            api_id = entry.get("id") if isinstance(entry, dict) else None
            if not isinstance(api_id, str) or not api_id:
                raise TimewebError("invalid model entry")
            if api_id in known_api:
                skipped.append(api_id)
                continue
            model_id = provider_id + "-" + api_id.replace("/", "-")[:80]
            if model_id in known:
                skipped.append(api_id)
                continue
            details = next((item for item in KNOWN_MODELS if item["id"] == api_id), {})
            self.catalog.add_model(
                model_id, provider_id, details.get("name", api_id), api_id,
                complexity_level,
                context_window_tokens=details.get("context_window", 8192),
                max_output_tokens=details.get("max_output_tokens", 2048),
                capabilities=details.get("capabilities", capabilities),
            )
            created.append({"model_id": model_id, "api_model_id": api_id})
        return {"provider_id": provider_id, "created": created, "skipped": skipped,
                "activated": False, "verified": False}

    def set_tariff(self, model_id, *, input_per_million_kopecks,
                   output_per_million_kopecks):
        if any(type(value) is not int or not 0 <= value <= 2**63 - 1 for value in
               (input_per_million_kopecks, output_per_million_kopecks)):
            raise TimewebError("invalid tariff")
        rates = (input_per_million_kopecks // 1000, output_per_million_kopecks // 1000,
                 0, 0, 0)
        self.catalog.set_tariff(model_id, rates, "1")
        return {"model_id": model_id, "rates_per_1000_kopecks": rates}

    def compare(self, *, tokens=(1000, 500, 0, 0, 0)):
        rows = []
        for model in self.catalog.list_models():
            try:
                estimate = self.catalog.estimate(model["model_id"], list(tokens))
                cost = estimate["max_cost_kopecks"]
            except Exception:
                cost = None
            rows.append({
                "model_id": model["model_id"], "provider_id": model["provider_id"],
                "complexity_level": model["complexity_level"],
                "active": bool(model["is_active"]), "verified": bool(model["verified"]),
                "sample_cost_kopecks": cost,
            })
        rows.sort(key=lambda row: (row["sample_cost_kopecks"] is None,
                                   row["sample_cost_kopecks"] or 0, row["model_id"]))
        return rows

    def select_model(self, complexity_level, tokens, *, capabilities=(),
                     max_cost_kopecks=0):
        result = self.catalog.select_candidates(
            complexity_level, tokens, capabilities=capabilities,
            max_cost_kopecks=max_cost_kopecks,
        )
        if not result["candidates"]:
            return None
        best = result["candidates"][0]
        return {"model_id": best["model_id"], "provider_id": best["provider_id"],
                "max_cost_kopecks": best["max_cost_kopecks"],
                "tariff_version": best["tariff_version"],
                "execution_allowed": False}


class TimewebService:
    """Owner-panel facade over the synthetic gateway."""

    def __init__(self, db_path, *, transport=None):
        from src.provider_readiness import ProviderReadinessService
        db = DatabaseManager(str(Path(db_path)))
        self.catalog = ProviderCatalog(db)
        self.gateway = TimewebGateway(self.catalog, transport or SyntheticTimewebTransport())
        self.readiness = ProviderReadinessService(db_path)

    def _timeweb_providers(self):
        return [row for row in self.catalog.list_providers() if row["provider_id"] == "timeweb"]

    def status(self):
        providers = self.catalog.list_providers()
        models = self.catalog.list_models()
        with closing(self.catalog.db.connect()) as conn:
            keys = {row[0] for row in conn.execute("SELECT provider_id FROM provider_api_keys")}
        return {
            "providers": [dict(row, has_api_key=row["provider_id"] in keys) for row in providers],
            "timeweb": [dict(row, has_api_key=row["provider_id"] in keys)
                        for row in providers if row["provider_id"].startswith("timeweb")],
            "models": [dict(row, has_api_key=row["provider_id"] in keys) for row in models],
            "comparison": self.gateway.compare(),
            "readiness": self.readiness.status()["providers"],
            "synthetic": True,
            "base_url": BASE_URL,
        }

    def check(self, provider_id):
        return self.gateway.check_connection(provider_id)

    def import_models(self, provider_id):
        return self.gateway.import_models(provider_id)

    def set_tariff(self, model_id, input_per_million_kopecks, output_per_million_kopecks):
        return self.gateway.set_tariff(
            model_id,
            input_per_million_kopecks=input_per_million_kopecks,
            output_per_million_kopecks=output_per_million_kopecks,
        )

    def select(self, complexity_level, input_tokens=1000, output_tokens=500):
        return self.gateway.select_model(complexity_level,
                                         [input_tokens, output_tokens, 0, 0, 0])
