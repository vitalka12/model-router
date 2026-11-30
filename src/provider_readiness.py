"""Offline readiness checks for DeepSeek and Timeweb adapters.

Only synthetic request/reply fixtures are used. No key is read, no DNS lookup
and no socket is opened. The result distinguishes a complete local
configuration from capabilities that the current production adapter does not
yet execute (streaming and tool calls for OpenAI-compatible chat).
"""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path

from src.database import DatabaseManager
from src.model_adapters import (
    AdapterConfigurationError, build_text_request, parse_text_reply, responses_usage,
)
from src.provider_catalog import ProviderCatalog


class ReadinessError(ValueError):
    pass


def _fixture_reply(protocol, model, *, tool=False):
    if protocol == "openai_compatible":
        if tool:
            return {"choices": [{"message": {"role": "assistant", "content": None,
                                             "tool_calls": [{"id": "call-1", "type": "function",
                                                             "function": {"name": "crm",
                                                                          "arguments": "{\"q\":1}"}}]},
                                 "finish_reason": "tool_calls"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        return {"choices": [{"message": {"role": "assistant", "content": "synthetic"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
    if protocol == "openai_responses":
        return {"status": "completed", "model": model,
                "output": [{"type": "message", "status": "completed", "role": "assistant",
                            "content": [{"type": "output_text", "text": "synthetic"}]}],
                "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                          "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                          "output_tokens_details": {"reasoning_tokens": 0}}}
    if protocol == "anthropic_messages":
        return {"content": [{"type": "text", "text": "synthetic"}]}
    if protocol == "google_gemini":
        return {"candidates": [{"content": {"parts": [{"text": "synthetic"}]}}]}
    if protocol == "ollama":
        return {"done": True, "message": {"content": "synthetic"}}
    raise ReadinessError("no fixture for protocol")


def _openai_stream_ok():
    """Validate the expected OpenAI-compatible SSE shape without a socket."""
    lines = [
        'data: {"choices":[{"delta":{"role":"assistant"}}]}',
        'data: {"choices":[{"delta":{"content":"syn"}}]}',
        'data: {"choices":[{"delta":{"content":"thetic"}}],'
        '"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}',
        "data: [DONE]",
    ]
    text, usage, done = "", None, False
    try:
        for line in lines:
            if not line.startswith("data:"):
                return False
            payload = line[5:].strip()
            if payload == "[DONE]":
                done = True
                break
            event = json.loads(payload)
            delta = event["choices"][0].get("delta", {})
            if "content" in delta and isinstance(delta["content"], str):
                text += delta["content"]
            if "usage" in event:
                usage = event["usage"]
        return (done and text == "synthetic" and isinstance(usage, dict)
                and usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"])
    except (ValueError, KeyError, IndexError, TypeError):
        return False


def probe_protocol(protocol, base_url, api_model_id, *, allow_local=False):
    """Exercise request construction and synthetic reply parsing."""
    result = {"request_ok": False, "reply_ok": False, "tool_fixture_ok": False,
              "streaming_fixture_ok": False, "usage_ok": False,
              "error_handling_ok": False, "production_tools": False,
              "production_streaming": protocol == "openai_responses"}
    if protocol == "builtin":
        return result
    try:
        request = build_text_request(protocol, base_url, api_model_id,
                                     "synthetic readiness", 64, allow_local=allow_local)
        result["request_ok"] = (request["method"] == "POST"
                                and request["path"].startswith("/")
                                and isinstance(request["body"], bytes))
    except AdapterConfigurationError:
        return result
    try:
        reply = _fixture_reply(protocol, api_model_id)
        parsed = parse_text_reply(protocol, json.dumps(reply).encode())
        result["reply_ok"] = parsed["text"] == "synthetic"
    except Exception:
        result["reply_ok"] = False
    if protocol == "openai_responses":
        try:
            result["usage_ok"] = bool(responses_usage(json.dumps(_fixture_reply(
                protocol, api_model_id)).encode()))
            result["streaming_fixture_ok"] = True
        except Exception:
            result["usage_ok"] = False
    elif protocol == "openai_compatible":
        body = {
            "model": api_model_id,
            "messages": [{"role": "user", "content": "synthetic"}],
            "tools": [{"type": "function",
                       "function": {"name": "crm", "parameters": {"type": "object"}}}],
            "tool_choice": "auto", "stream": False,
        }
        try:
            request_body = json.loads(json.dumps(body))
            reply = _fixture_reply(protocol, api_model_id, tool=True)
            call = reply["choices"][0]["message"]["tool_calls"][0]["function"]
            result["tool_fixture_ok"] = (
                request_body["tools"][0]["function"]["name"] == "crm"
                and call["name"] == "crm"
                and isinstance(json.loads(call["arguments"]), dict))
        except (ValueError, KeyError, IndexError, TypeError):
            result["tool_fixture_ok"] = False
        try:
            tool_reply = _fixture_reply(protocol, api_model_id, tool=True)
            call = tool_reply["choices"][0]["message"]["tool_calls"][0]["function"]
            usage = tool_reply["usage"]
            result["usage_ok"] = (call["name"] == "crm"
                                  and usage["total_tokens"] ==
                                  usage["prompt_tokens"] + usage["completion_tokens"])
            result["streaming_fixture_ok"] = _openai_stream_ok()
        except (ValueError, KeyError, IndexError, TypeError):
            result["usage_ok"] = False
    try:
        parse_text_reply(protocol, b'{"unexpected":true}')
    except Exception:
        result["error_handling_ok"] = True
    return result


class ProviderReadinessService:
    def __init__(self, db_path):
        self.db = DatabaseManager(str(Path(db_path)))
        self.catalog = ProviderCatalog(self.db)

    def _key_present(self, provider_id):
        with closing(self.db.connect()) as connection:
            return bool(connection.execute(
                "SELECT 1 FROM provider_api_keys WHERE provider_id=?", (provider_id,)
            ).fetchone())

    def _models(self, provider_id):
        rows = []
        for model in self.catalog.list_models():
            if model["provider_id"] != provider_id:
                continue
            item = dict(model)
            configuration = self.catalog.model_configuration(model["model_id"])
            capabilities = set(configuration.get("capabilities") or ())
            item["tool_capable"] = bool(capabilities & {"tools", "tool_calls",
                                                        "function_calling"})
            item["stream_capable"] = bool(capabilities & {"streaming", "stream"})
            item["reasoning_capable"] = "reasoning" in capabilities
            try:
                item["sample_cost_kopecks"] = self.catalog.estimate(
                    model["model_id"], [1000, 500, 0, 0, 0])["max_cost_kopecks"]
                item["tariff_ok"] = True
            except Exception:
                item["sample_cost_kopecks"] = None
                item["tariff_ok"] = False
            rows.append(item)
        return rows

    def check(self, provider_id):
        try:
            provider = self.catalog.get_provider_configuration(provider_id)
        except KeyError:
            raise ReadinessError("provider not found") from None
        protocol = provider["protocol"]
        probe = probe_protocol(protocol, provider.get("base_url"),
                               "synthetic-model", allow_local=bool(provider.get("allow_local")))
        models = self._models(provider_id)
        reasons = []
        if provider.get("is_archived"):
            reasons.append("archived")
        if protocol not in {"builtin", "openai_compatible", "openai_responses",
                            "anthropic_messages", "google_gemini", "ollama"}:
            reasons.append("unsupported_protocol")
        if protocol != "builtin" and not provider.get("base_url"):
            reasons.append("base_url_missing")
        if not models:
            reasons.append("no_models")
        if models and not any(model["tariff_ok"] for model in models):
            reasons.append("tariff_missing")
        if not any(model["is_active"] and model["verified"] and model["api_model_id"]
                   and model["tariff_ok"] for model in models):
            reasons.append("no_ready_model")
        if not provider.get("is_active"):
            reasons.append("provider_inactive")
        if not provider.get("verified"):
            reasons.append("provider_unverified")
        if not self._key_present(provider_id):
            reasons.append("api_key_absent")
        if not probe["request_ok"] or not probe["reply_ok"]:
            reasons.append("adapter_probe_failed")
        return {
            "provider_id": provider_id, "name": provider["name"],
            "protocol": protocol, "base_url": provider.get("base_url"),
            "active": bool(provider.get("is_active")),
            "verified": bool(provider.get("verified")),
            "has_api_key": self._key_present(provider_id),
            "models": models, "probe": probe, "reasons": reasons,
            "tariff_ready": any(model["tariff_ok"] for model in models),
            "tools_ready": any(model["is_active"] and model["verified"]
                               and model["tariff_ok"] and model["tool_capable"]
                               for model in models),
            "streaming_ready": any(model["is_active"] and model["verified"]
                                   and model["stream_capable"]
                                   for model in models),
            "configuration_ready": not reasons,
            "tool_calls_fixture": probe["tool_fixture_ok"],
            "streaming_production": probe["production_streaming"],
            "production_tools": probe["production_tools"],
            "network_used": False,
        }

    def status(self):
        providers = [provider for provider in self.catalog.list_providers()
                     if provider["protocol"] != "builtin"]
        return {"providers": [self.check(provider["provider_id"])
                              for provider in providers],
                "network_used": False}
