"""Owner-side catalog management for the local admin channel.

The channel is deliberately narrow: providers, models, tariffs and explicit
verification. It cannot approve spending, change the budget, import keys or
stop the router. It is reachable only over loopback and requires a separate
bearer token that never reaches a browser or the calling project's database.

The CLINER24 panel calls this channel from its server process; the browser
only sees rendered catalog data.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from src.database import DatabaseManager
from src.provider_adapters import AdapterConfigurationError
from src.provider_catalog import ProviderCatalog

log = logging.getLogger(__name__)

MAX_BODY = 65536
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
MIN_TOKEN = 32
KINDS = {"provider": "provider", "model": "model"}


class AdminError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code = code
        self.status = status


class CatalogAdmin:
    def __init__(self, db_path):
        self.db_path = str(db_path)
        self.database = DatabaseManager(self.db_path)
        self.catalog = ProviderCatalog(self.database)
        self._owner = None
        self._owner_lock = threading.Lock()

    # --- read -----------------------------------------------------------
    def _tariffs(self):
        with closing(self.database.connect()) as connection:
            rows = connection.execute(
                "SELECT model_id,input_rate,output_rate,cache_read_rate,"
                "cache_write_rate,reasoning_rate,multiplier,effective_at_utc "
                "FROM model_tariffs ORDER BY effective_at_utc DESC, rowid DESC"
            ).fetchall()
        latest = {}
        for row in rows:
            latest.setdefault(row["model_id"], dict(row))
        return latest

    def listing(self):
        tariffs = self._tariffs()
        models = []
        for model in self.catalog.list_models():
            row = dict(model)
            row["tariff"] = tariffs.get(model["model_id"])
            models.append(row)
        return {"providers": [dict(row) for row in self.catalog.list_providers()],
                "models": models}

    # --- write ----------------------------------------------------------
    @staticmethod
    def _text(payload, name, *, limit=200):
        value = payload.get(name)
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise AdminError("invalid_" + name)
        return value.strip()

    @staticmethod
    def _flag(payload, name, default=False):
        value = payload.get(name, default)
        if type(value) is not bool:
            raise AdminError("invalid_" + name)
        return value

    def _provider_exists(self, provider_id):
        return any(row["provider_id"] == provider_id
                   for row in self.catalog.list_providers())

    def _model_exists(self, model_id):
        return any(row["model_id"] == model_id
                   for row in self.catalog.list_models())

    def upsert_provider(self, payload):
        provider_id = self._text(payload, "provider_id", limit=64)
        name = self._text(payload, "name")
        protocol = self._text(payload, "protocol", limit=32)
        base_url = payload.get("base_url")
        if base_url is not None and not isinstance(base_url, str):
            raise AdminError("invalid_base_url")
        priority = payload.get("priority", 0)
        if type(priority) is not int or not 0 <= priority <= 1000000:
            raise AdminError("invalid_priority")
        active = self._flag(payload, "active", False)
        if self._provider_exists(provider_id):
            current = self.catalog.get_provider_configuration(provider_id)
            self.catalog.update_provider(
                provider_id, name=name, protocol=protocol,
                base_url=base_url or None, priority=priority,
                timeout_seconds=int(current.get("timeout_seconds", 30)),
                daily_limit_kopecks=int(current.get("daily_limit_kopecks", 0)),
                individual_limit_kopecks=int(current.get("individual_limit_kopecks", 0)),
            )
        else:
            self.catalog.add_provider(provider_id, name, protocol,
                                      base_url=base_url or None, priority=priority)
        self.catalog.set_provider_state(provider_id, active=active, archived=False)
        return self.listing()

    def upsert_model(self, payload):
        model_id = self._text(payload, "model_id", limit=64)
        provider_id = self._text(payload, "provider_id", limit=64)
        name = self._text(payload, "name")
        api_model_id = self._text(payload, "api_model_id", limit=200)
        level = self._text(payload, "complexity_level", limit=2)
        if level not in {"L1", "L2", "L3", "L4", "L5"}:
            raise AdminError("invalid_complexity_level")
        context = payload.get("context_window_tokens", 0)
        output = payload.get("max_output_tokens", 0)
        priority = payload.get("priority", 0)
        capabilities = payload.get("capabilities", [])
        if type(context) is not int or type(output) is not int or type(priority) is not int:
            raise AdminError("invalid_token_limits")
        if not isinstance(capabilities, list) or any(
                not isinstance(item, str) for item in capabilities):
            raise AdminError("invalid_capabilities")
        active = self._flag(payload, "active", False)
        if self._model_exists(model_id):
            self.catalog.update_model(
                model_id, name=name, api_model_id=api_model_id,
                complexity_level=level, context_window_tokens=context,
                max_output_tokens=output, capabilities=capabilities,
                priority=priority,
            )
        else:
            self.catalog.add_model(
                model_id, provider_id, name, api_model_id, level,
                context_window_tokens=context, max_output_tokens=output,
                capabilities=capabilities, priority=priority,
            )
        self.catalog.set_model_state(model_id, active=active, archived=False)
        return self.listing()

    def set_tariff(self, payload):
        model_id = self._text(payload, "model_id", limit=64)
        rates = payload.get("rates")
        if (not isinstance(rates, list) or len(rates) != 5
                or any(type(rate) is not int or rate < 0 for rate in rates)):
            raise AdminError("invalid_rates")
        multiplier = payload.get("multiplier", "1")
        if not isinstance(multiplier, (str, int)) or len(str(multiplier)) > 32:
            raise AdminError("invalid_multiplier")
        self.catalog.set_tariff(model_id, rates, str(multiplier))
        return self.listing()

    def set_state(self, payload):
        kind = payload.get("kind")
        if kind not in KINDS:
            raise AdminError("invalid_kind")
        ident = self._text(payload, "id", limit=64)
        active = self._flag(payload, "active", False)
        if kind == "provider":
            self.catalog.set_provider_state(ident, active=active, archived=False)
        else:
            self.catalog.set_model_state(ident, active=active, archived=False)
        return self.listing()

    def set_verified(self, payload):
        kind = payload.get("kind")
        if kind not in KINDS:
            raise AdminError("invalid_kind")
        ident = self._text(payload, "id", limit=64)
        verified = self._flag(payload, "verified", False)
        self.catalog.set_verified(kind, ident, verified)
        return self.listing()

    def owner_call(self, payload):
        """Run one whitelisted owner command through the trusted OwnerService.

        The owner service enforces its own command whitelist, argument checks,
        one-time nonces and error mapping; this channel only transports the
        signed-in owner's request from CLINER24's server process.
        """
        group = payload.get("group")
        method = payload.get("method")
        args = payload.get("args", [])
        kwargs = payload.get("kwargs", {})
        if (not isinstance(group, str) or not isinstance(method, str)
                or not isinstance(args, list) or not isinstance(kwargs, dict)):
            raise AdminError("invalid_owner_request")
        with self._owner_lock:
            if self._owner is None:
                try:
                    from src.owner_ipc import OwnerService

                    self._owner = OwnerService(self.db_path)
                except Exception:
                    log.exception("owner service unavailable")
                    raise AdminError("owner_unavailable", 503) from None
            packet = json.dumps({
                "v": 1, "nonce": secrets.token_hex(16), "issued": int(time.time()),
                "group": group, "method": method, "args": args, "kwargs": kwargs,
            }, ensure_ascii=False).encode("utf-8")
            response = self._owner.handle_packet(packet)
        if response is None:
            raise AdminError("invalid_owner_request")
        try:
            data = json.loads(response)
        except ValueError:
            raise AdminError("invalid_owner_response", 500) from None
        if not data.get("ok"):
            raise AdminError(str(data.get("value") or "owner_error"))
        return data.get("value")

    def handle(self, action, payload):
        if not isinstance(payload, dict):
            raise AdminError("invalid_body")
        actions = {
            "catalog.list": lambda: self.listing(),
            "provider.upsert": lambda: self.upsert_provider(payload),
            "model.upsert": lambda: self.upsert_model(payload),
            "tariff.set": lambda: self.set_tariff(payload),
            "state.set": lambda: self.set_state(payload),
            "verify.set": lambda: self.set_verified(payload),
            "owner.call": lambda: self.owner_call(payload),
        }
        handler = actions.get(action)
        if handler is None:
            raise AdminError("unknown_action", 404)
        try:
            return handler()
        except AdminError:
            raise
        except KeyError as error:
            raise AdminError("not_found:" + str(error), 404) from None
        except AdapterConfigurationError as error:
            raise AdminError("invalid_endpoint:" + str(error)) from None
        except sqlite3.IntegrityError:
            raise AdminError("not_found:provider", 404) from None
        except (TypeError, ValueError) as error:
            raise AdminError("invalid:" + str(error)[:120]) from None


class AdminHandler(BaseHTTPRequestHandler):
    server_version = "catalog-admin"
    sys_version = ""

    def log_message(self, fmt, *args):  # no payloads, no tokens
        log.info("catalog admin: " + fmt % args)

    def _reply(self, status, body):
        encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def do_POST(self):
        admin = self.server.admin
        token = self.server.token
        authorization = self.headers.get("Authorization", "")
        if not hmac.compare_digest(authorization, "Bearer " + token):
            return self._reply(403, {"ok": False, "error": "forbidden"})
        if urlsplit(self.path).path not in ACTIONS:
            return self._reply(404, {"ok": False, "error": "unknown_action"})
        if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
            return self._reply(400, {"ok": False, "error": "invalid_content_type"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._reply(400, {"ok": False, "error": "invalid_length"})
        if length < 0 or length > MAX_BODY:
            return self._reply(413, {"ok": False, "error": "body_too_large"})
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, UnicodeDecodeError):
            return self._reply(400, {"ok": False, "error": "invalid_json"})
        try:
            result = admin.handle(ACTIONS[urlsplit(self.path).path], payload)
        except AdminError as error:
            return self._reply(error.status, {"ok": False, "error": error.code})
        except Exception:
            log.exception("catalog admin action failed")
            return self._reply(500, {"ok": False, "error": "internal_error"})
        return self._reply(200, {"ok": True, "result": result})


ACTIONS = {
    "/admin/catalog/list": "catalog.list",
    "/admin/provider/upsert": "provider.upsert",
    "/admin/model/upsert": "model.upsert",
    "/admin/tariff/set": "tariff.set",
    "/admin/state/set": "state.set",
    "/admin/verify/set": "verify.set",
    "/admin/owner/call": "owner.call",
}


def serve(admin, port, token, host="127.0.0.1"):
    """Start the loopback admin server in a daemon thread; returns the server."""
    if host not in LOOPBACK:
        raise ValueError("admin channel is loopback-only")
    if not isinstance(token, str) or len(token) < MIN_TOKEN:
        raise ValueError("admin token is too short")
    server = ThreadingHTTPServer((host, port), AdminHandler)
    server.daemon_threads = True
    server.admin = admin
    server.token = token
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server
