"""Owner-side catalog. No network or MCP mutation interface."""
import json
from datetime import timedelta
from contextlib import closing
from uuid import uuid4
from src.finance import validate_identifier
from src.provider_adapters import validate_endpoint
from src.tariff import calculate_cost, calculate_metered_cost, UnknownTariffError
from src.database import _validate_utc_datetime

class StaleCatalogError(Exception):
    pass


class ProviderKeyBindingError(Exception):
    pass

class ProviderCatalog:
    def __init__(self, db): self.db = db

    def quality_observations(self, model_id):
        from src.model_quality import ModelQuality

        return ModelQuality(self.db).observe(model_id)

    def _audit(self, c, action, kind, ident):
        now = self.db._now_utc()
        c.execute('UPDATE catalog_revision SET revision=revision+1 WHERE id=1')
        c.execute('INSERT INTO audit_events(event_id,actor,action,entity_type,entity_id,result,financial_date_msk,created_at_utc) VALUES(?,?,?,?,?,?,?,?)', (uuid4().hex,'owner',action,kind,ident,'success',self.db._moscow_date_from_utc(now),_validate_utc_datetime(now,'now')))

    def add_provider(self, provider_id, name, protocol, base_url=None, *, priority=0, allow_local=False):
        validate_identifier(provider_id,"provider_id"); validate_identifier(name,"name")
        validate_endpoint(protocol,base_url,allow_local=allow_local)
        if type(priority) is not int or not 0<=priority<=1000000: raise ValueError('priority')
        with self.db.transaction() as c:
            c.execute('INSERT INTO providers(provider_id,name,protocol,base_url,priority,is_active,api_protocol) VALUES(?,?,?,?,?,0,?)',(provider_id,name,"openai_compatible" if protocol=="openai_responses" else protocol,base_url,priority,protocol if protocol=="openai_responses" else None))
            self._audit(c,'create','provider',provider_id)

    def set_provider_state(self, provider_id, *, active, archived=False):
        if type(active) is not bool or type(archived) is not bool or active and archived: raise ValueError('state')
        with self.db.transaction() as c:
            if c.execute('UPDATE providers SET is_active=?,is_archived=?,updated_at_utc=? WHERE provider_id=?',(int(active),int(archived),_validate_utc_datetime(self.db._now_utc(),'now'),provider_id)).rowcount!=1: raise KeyError('provider')
            self._audit(c,'state','provider',provider_id)
    def transition_provider_state(
        self,
        provider_id,
        *,
        action,
        expected_revision,
    ):
        validate_identifier(provider_id, "provider_id")

        allowed_actions = (
            "verify",
            "activate",
            "disable",
            "archive",
            "restore",
        )

        if action not in allowed_actions:
            raise ValueError("invalid action")

        if (
            type(expected_revision) is not int
            or not 0 <= expected_revision <= 2**63 - 1
        ):
            raise ValueError("invalid revision")

        with self.db.transaction() as c:
            revision = c.execute(
                "SELECT revision FROM catalog_revision WHERE id=1"
            ).fetchone()[0]

            if revision != expected_revision:
                raise StaleCatalogError("catalog changed")

            provider = c.execute(
                """
                SELECT is_active, is_archived, verified
                FROM providers
                WHERE provider_id=?
                """,
                (provider_id,),
            ).fetchone()

            if provider is None:
                raise KeyError("provider")

            active = bool(provider["is_active"])
            archived = bool(provider["is_archived"])
            verified = bool(provider["verified"])

            if active and archived:
                raise ValueError("invalid stored state")

            reset_models = False

            if action == "verify":
                if archived or active or verified:
                    raise ValueError("verification unavailable")

                verified = True

            elif action == "activate":
                if active or archived or not verified:
                    raise ValueError("activation unavailable")

                active = True

            elif action == "disable":
                if not active or archived:
                    raise ValueError("disable unavailable")

                active = False

            elif action == "archive":
                if active or archived:
                    raise ValueError("archive unavailable")

                active_models = c.execute(
                    """
                    SELECT EXISTS(
                        SELECT 1 FROM model_registry
                        WHERE provider_id=?
                        AND is_active=1
                    )
                    """,
                    (provider_id,),
                ).fetchone()[0]

                if active_models:
                    raise ValueError("active models exist")

                backup_links = c.execute(
                    """
                    SELECT EXISTS(
                        SELECT 1 FROM providers
                        WHERE backup_provider_id=?
                    )
                    """,
                    (provider_id,),
                ).fetchone()[0]

                if backup_links:
                    raise ValueError("backup references exist")

                archived = True
                verified = False
                reset_models = True

            elif action == "restore":
                if not archived or active:
                    raise ValueError("restore unavailable")

                active = False
                archived = False
                verified = False
                reset_models = True

            now = _validate_utc_datetime(
                self.db._now_utc(), "now"
            )

            c.execute(
                """
                UPDATE providers
                SET is_active=?,
                    is_archived=?,
                    verified=?,
                    updated_at_utc=?
                WHERE provider_id=?
                """,
                (
                    int(active),
                    int(archived),
                    int(verified),
                    now,
                    provider_id,
                ),
            )

            if reset_models:
                c.execute(
                    """
                    UPDATE model_registry
                    SET verified=0,
                        is_active=0,
                        updated_at_utc=?
                    WHERE provider_id=?
                    """,
                    (now, provider_id),
                )

            self._audit(
                c,
                "provider_" + action,
                "provider",
                provider_id,
            )

            return {
                "provider_id": provider_id,
                "action": action,
                "is_active": active,
                "is_archived": archived,
                "verified": verified,
                "catalog_revision": revision + 1,
                "execution_allowed": False,
                "paid_requests_allowed": False,
            }
    def set_backup(self, provider_id, backup_id, *, expected_revision):
        return self.update_backup_provider(provider_id, backup_id, expected_revision)

    def update_backup_provider(self, provider_id, backup_id, expected_revision):
        validate_identifier(provider_id, "provider_id")
        if backup_id is not None:
            validate_identifier(backup_id, "backup_id")
        if type(expected_revision) is not int or not 0 <= expected_revision <= 2**63 - 1:
            raise ValueError("invalid revision")

        with self.db.transaction() as c:
            revision = c.execute(
                "SELECT revision FROM catalog_revision WHERE id=1"
            ).fetchone()[0]
            if revision != expected_revision:
                raise StaleCatalogError("catalog changed")

            providers = {
                row["provider_id"]: row
                for row in c.execute(
                    "SELECT provider_id, backup_provider_id, is_archived FROM providers"
                )
            }
            if provider_id not in providers:
                raise KeyError("provider")
            provider = providers[provider_id]
            previous = provider["backup_provider_id"]
            if previous == backup_id:
                raise ValueError("backup unchanged")

            if backup_id is not None:
                if provider["is_archived"]:
                    raise ValueError("archived provider")
                seen = {provider_id}
                current = backup_id
                while current is not None:
                    if current in seen:
                        raise ValueError("backup cycle")
                    seen.add(current)
                    member = providers.get(current)
                    if member is None:
                        raise KeyError("backup provider")
                    if member["is_archived"]:
                        raise ValueError("archived backup provider")
                    current = member["backup_provider_id"]

            c.execute(
                "UPDATE providers SET backup_provider_id=?, updated_at_utc=? WHERE provider_id=?",
                (backup_id, _validate_utc_datetime(self.db._now_utc(), "now"), provider_id),
            )
            action = "backup_remove" if backup_id is None else (
                "backup_assign" if previous is None else "backup_replace"
            )
            self._audit(c, action, "provider", provider_id)
            return {
                "provider_id": provider_id,
                "backup_provider_id": backup_id,
                "catalog_revision": revision + 1,
            }

    def backup_catalog_snapshot(self):
        with closing(self.db.connect()) as c:
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")
            revision = c.execute(
                "SELECT revision FROM catalog_revision WHERE id=1"
            ).fetchone()[0]
            providers = [
                dict(row) for row in c.execute(
                    """SELECT provider_id, name, backup_provider_id, is_archived,
                              is_active, verified
                       FROM providers ORDER BY name, provider_id"""
                )
            ]
            return revision, providers

    @staticmethod
    def _check_model_revision(c, expected_revision):
        if expected_revision is None:
            return
        if type(expected_revision) is not int or not 0 <= expected_revision <= 2**63 - 1:
            raise ValueError("invalid revision")
        revision = c.execute("SELECT revision FROM catalog_revision WHERE id=1").fetchone()[0]
        if revision != expected_revision:
            raise StaleCatalogError("catalog changed")

    def add_model(
        self, model_id, provider_id, name, api_model_id, complexity_level, *,
        context_window_tokens=0, max_output_tokens=0, capabilities=(), priority=0,
        expected_revision=None,
    ):
        for value in (model_id, provider_id, name, api_model_id):
            validate_identifier(value, "identifier")
        if complexity_level not in ("L1", "L2", "L3", "L4", "L5"):
            raise ValueError("complexity")
        if any(type(value) is not int or not 0 <= value <= 2**63 - 1
               for value in (context_window_tokens, max_output_tokens)) or max_output_tokens > context_window_tokens:
            raise ValueError("token limits")
        if type(priority) is not int or not 0 <= priority <= 1000000:
            raise ValueError("priority")
        if not isinstance(capabilities, (list, tuple)) or any(
            not isinstance(value, str) or not value or len(value) > 64 for value in capabilities
        ):
            raise ValueError("capabilities")
        with self.db.transaction() as c:
            self._check_model_revision(c, expected_revision)
            if expected_revision is not None:
                provider = c.execute(
                    "SELECT is_archived FROM providers WHERE provider_id=?", (provider_id,)
                ).fetchone()
                if provider is None:
                    raise KeyError("provider")
                if provider["is_archived"]:
                    raise ValueError("archived provider")
            c.execute(
                """INSERT INTO model_registry
                   (model_id, provider_id, name, api_model_id, complexity_level,
                    context_window_tokens, max_output_tokens, capabilities_json, priority, is_active)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)""",
                (model_id, provider_id, name, api_model_id, complexity_level,
                 context_window_tokens, max_output_tokens, json.dumps(sorted(set(capabilities))), priority),
            )
            self._audit(c, "create", "model", model_id)

    def set_model_state(self, model_id, *, active, archived=False):
        if type(active) is not bool or type(archived) is not bool or active and archived: raise ValueError('state')
        with self.db.transaction() as c:
            if c.execute('UPDATE model_registry SET is_active=?,is_archived=?,updated_at_utc=? WHERE model_id=?',(int(active),int(archived),_validate_utc_datetime(self.db._now_utc(),'now'),model_id)).rowcount!=1: raise KeyError('model')
            self._audit(c,'state','model',model_id)

    def model_configuration(self, model_id):
        validate_identifier(model_id, "model_id")
        with closing(self.db.connect()) as c:
            row = c.execute(
                """SELECT m.model_id, m.provider_id, m.name, m.api_model_id, m.complexity_level,
                          m.context_window_tokens, m.max_output_tokens, m.capabilities_json,
                          m.priority, m.is_archived, p.is_archived AS provider_archived,
                          r.revision AS catalog_revision
                   FROM model_registry AS m JOIN providers AS p USING (provider_id)
                   CROSS JOIN catalog_revision AS r WHERE m.model_id=? AND r.id=1""",
                (model_id,),
            ).fetchone()
            if row is None:
                raise KeyError("model")
            model = dict(row)
            model["capabilities"] = json.loads(model.pop("capabilities_json"))
            return model

    def model_state_snapshot(self, model_id):
        validate_identifier(model_id, "model_id")
        with closing(self.db.connect()) as c:
            row = c.execute(
                """SELECT m.model_id, m.name, m.is_active, m.is_archived, m.verified,
                          m.api_model_id, p.is_archived AS provider_archived,
                          r.revision AS catalog_revision
                   FROM model_registry AS m JOIN providers AS p USING (provider_id)
                   CROSS JOIN catalog_revision AS r
                   WHERE m.model_id=? AND r.id=1""",
                (model_id,),
            ).fetchone()
            if row is None:
                raise KeyError("model")
            return dict(row)

    def transition_model_state(self, model_id, *, action, expected_revision):
        validate_identifier(model_id, "model_id")
        if action not in ("verify", "activate", "disable", "archive", "restore"):
            raise ValueError("invalid action")
        if type(expected_revision) is not int or not 0 <= expected_revision <= 2**63 - 1:
            raise ValueError("invalid revision")

        with self.db.transaction() as c:
            revision = c.execute("SELECT revision FROM catalog_revision WHERE id=1").fetchone()[0]
            if revision != expected_revision:
                raise StaleCatalogError("catalog changed")
            model = c.execute(
                """SELECT m.is_active, m.is_archived, m.verified, m.api_model_id,
                          p.is_archived AS provider_archived
                   FROM model_registry AS m
                   JOIN providers AS p USING (provider_id)
                   WHERE m.model_id=?""",
                (model_id,),
            ).fetchone()
            if model is None:
                raise KeyError("model")

            active, archived, verified = (
                bool(model["is_active"]), bool(model["is_archived"]), bool(model["verified"])
            )
            if active and archived:
                raise ValueError("invalid stored state")
            if action == "verify" and not (active or archived or verified or model["provider_archived"]) and model["api_model_id"]:
                verified = True
            elif action == "activate" and verified and not (active or archived or model["provider_archived"]):
                active = True
            elif action == "disable" and active:
                active = False
            elif action == "archive" and not (active or archived):
                archived, verified = True, False
            elif action == "restore" and archived and not model["provider_archived"]:
                archived, verified = False, False
            else:
                raise ValueError("model transition unavailable")

            c.execute(
                """UPDATE model_registry SET is_active=?, is_archived=?, verified=?,
                          updated_at_utc=? WHERE model_id=?""",
                (int(active), int(archived), int(verified),
                 _validate_utc_datetime(self.db._now_utc(), "now"), model_id),
            )
            self._audit(c, "model_" + action, "model", model_id)
            return revision + 1

    def list_providers(self, active_only=False):
        with closing(self.db.connect()) as c:
            return [dict(r) for r in c.execute('SELECT provider_id,name,COALESCE(api_protocol,protocol) AS protocol,is_active,is_archived,priority,backup_provider_id,verified FROM providers'+(' WHERE is_active=1 AND is_archived=0' if active_only else '')+' ORDER BY priority DESC,provider_id')]

    def list_models(self, complexity_level=None):
        with closing(self.db.connect()) as c:
            return [dict(r) for r in c.execute('SELECT model_id,provider_id,name,api_model_id,complexity_level,context_window_tokens,max_output_tokens,is_active,is_archived,verified,priority FROM model_registry WHERE (? IS NULL OR complexity_level=?) ORDER BY priority DESC,model_id',(complexity_level,complexity_level))]

    def set_metered_tariff(self, model_id, rates, multiplier="1"):
        """Publish an immutable tariff from the trusted catalog service."""
        validate_identifier(model_id, "model_id")
        if type(rates) is not dict or any(not isinstance(key, str) or not key.startswith(
            ("tokens:", "units:")
        ) or not key.split(":", 1)[1] for key in rates):
            raise ValueError("Categories require tokens: or units: namespaces")
        calculate_metered_cost(rates, dict.fromkeys(rates, 0), multiplier)
        encoded = json.dumps(rates, sort_keys=True, separators=(",", ":"))
        with self.db.transaction() as conn:
            version = conn.execute(
                "INSERT INTO metered_tariffs(model_id,rates,multiplier) VALUES (?,?,?)",
                (model_id, encoded, multiplier),
            ).lastrowid
            self._audit(conn, "metered_tariff", "model", model_id)
            return version

    def set_tariff(self, model_id, rates, multiplier='1', *, expected_revision=None):
        calculate_cost(rates,[0]*5,multiplier)
        with self.db.transaction() as c:
            now=_validate_utc_datetime(self.db._now_utc(),'now')
            self._check_model_revision(c, expected_revision)
            if expected_revision is not None:
                model = c.execute(
                    """SELECT m.is_archived OR p.is_archived FROM model_registry AS m
                       JOIN providers AS p USING (provider_id) WHERE m.model_id=?""",
                    (model_id,),
                ).fetchone()
                if model is None:
                    raise KeyError("model")
                if model[0]:
                    raise ValueError("archived model or provider")
            c.execute('INSERT INTO model_tariffs VALUES(?,?,?,?,?,?,?,?,?)',(uuid4().hex,model_id,now,*rates,multiplier))
            self._audit(c,'tariff','model',model_id)

    def model_tariff_snapshot(self, model_id):
        validate_identifier(model_id, "model_id")
        with closing(self.db.connect()) as c:
            row = c.execute(
                """SELECT m.model_id, m.name, m.is_archived OR p.is_archived AS archived,
                          r.revision AS catalog_revision
                   FROM model_registry AS m JOIN providers AS p USING (provider_id)
                   CROSS JOIN catalog_revision AS r WHERE m.model_id=? AND r.id=1""",
                (model_id,),
            ).fetchone()
            if row is None:
                raise KeyError("model")
            return dict(row)

    def estimate(self, model_id, tokens):
        with closing(self.db.connect()) as c:
            now=_validate_utc_datetime(self.db._now_utc(),'now')
            r=c.execute('SELECT input_rate,output_rate,cache_read_rate,cache_write_rate,reasoning_rate,multiplier FROM model_tariffs WHERE model_id=? AND effective_at_utc<=? ORDER BY effective_at_utc DESC LIMIT 1',(model_id,now)).fetchone()
            if r is None: raise UnknownTariffError('unknown tariff')
            return {'max_cost_kopecks':calculate_cost(tuple(r)[:5],tokens,r[5]),'paid_requests_allowed':False}

  
    def get_provider_configuration(self, provider_id):
        validate_identifier(provider_id, "provider_id")

        with closing(self.db.connect()) as c:
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")

            row = c.execute(
                """
                SELECT
                    provider_id,
                    name,
                    COALESCE(api_protocol,protocol) AS protocol,
                    base_url,
                    priority,
                    timeout_seconds,
                    daily_limit_kopecks,
                    individual_limit_kopecks,
                    is_active,
                    is_archived,
                    verified
                FROM providers
                WHERE provider_id=?
                """,
                (provider_id,),
            ).fetchone()

            if row is None:
                raise KeyError("provider")

            result = dict(row)

            result["catalog_revision"] = c.execute(
                "SELECT revision FROM catalog_revision WHERE id=1"
            ).fetchone()[0]

            result["has_api_key"] = bool(
                c.execute(
                    """
                    SELECT EXISTS(
                        SELECT 1
                        FROM provider_api_keys
                        WHERE provider_id=?
                    )
                    """,
                    (provider_id,),
                ).fetchone()[0]
            )

            c.commit()

            return result

    def update_provider(
        self,
        provider_id,
        *,
        name,
        protocol,
        base_url=None,
        priority=0,
        timeout_seconds=30,
        daily_limit_kopecks=0,
        individual_limit_kopecks=0,
        allow_local=False,
        expected_revision=None,
    ):
        validate_identifier(provider_id, "provider_id")
        validate_identifier(name, "name")

        validate_endpoint(
            protocol,
            base_url,
            allow_local=allow_local,
        )

        for value, low, high in (
            (priority, 0, 1000000),
            (timeout_seconds, 1, 600),
            (daily_limit_kopecks, 0, 2**63-1),
            (individual_limit_kopecks, 0, 2**63-1),
        ):
            if type(value) is not int or not low <= value <= high:
                raise ValueError("invalid provider limit")

        if expected_revision is not None:
            if (
                type(expected_revision) is not int
                or not 0 <= expected_revision <= 2**63-1
            ):
                raise ValueError("invalid catalog revision")

        with self.db.transaction() as c:
            revision = c.execute(
                "SELECT revision FROM catalog_revision WHERE id=1"
            ).fetchone()[0]

            if (
                expected_revision is not None
                and revision != expected_revision
            ):
                raise StaleCatalogError(
                    "Catalog configuration changed"
                )

            current = c.execute(
                """
                SELECT COALESCE(api_protocol,protocol) AS protocol, base_url, is_archived
                FROM providers
                WHERE provider_id=?
                """,
                (provider_id,),
            ).fetchone()

            if current is None or current["is_archived"]:
                raise KeyError("provider unavailable")

            endpoint_changed = (
                current["protocol"] != protocol
                or current["base_url"] != base_url
            )

            if endpoint_changed:
                has_key = c.execute(
                    """
                    SELECT EXISTS(
                        SELECT 1
                        FROM provider_api_keys
                        WHERE provider_id=?
                    )
                    """,
                    (provider_id,),
                ).fetchone()[0]

                if has_key:
                    raise ProviderKeyBindingError(
                        "Endpoint change blocked by stored key"
                    )

            now = _validate_utc_datetime(
                self.db._now_utc(), "now"
            )

            updated = c.execute(
                """
                UPDATE providers
                SET name=?,
                    protocol=?,
                    api_protocol=?,
                    base_url=?,
                    priority=?,
                    timeout_seconds=?,
                    daily_limit_kopecks=?,
                    individual_limit_kopecks=?,
                    verified=0,
                    updated_at_utc=?
                WHERE provider_id=?
                  AND is_archived=0
                """,
                (
                    name,
                    "openai_compatible" if protocol == "openai_responses" else protocol,
                    protocol if protocol == "openai_responses" else None,
                    base_url,
                    priority,
                    timeout_seconds,
                    daily_limit_kopecks,
                    individual_limit_kopecks,
                    now,
                    provider_id,
                ),
            )

            if updated.rowcount != 1:
                raise KeyError("provider unavailable")

            c.execute(
                """
                UPDATE model_registry
                SET verified=0,
                    updated_at_utc=?
                WHERE provider_id=?
                """,
                (now, provider_id),
            )

            self._audit(
                c, "update", "provider", provider_id
            )

    def update_model(self, model_id, *, name, api_model_id, complexity_level, context_window_tokens, max_output_tokens, capabilities=(), priority=0, expected_revision=None):
        for v in (model_id,name,api_model_id): validate_identifier(v,'identifier')
        if complexity_level not in ('L1','L2','L3','L4','L5'): raise ValueError('complexity')
        if any(type(v) is not int or not 0<=v<=2**63-1 for v in (context_window_tokens,max_output_tokens)) or max_output_tokens>context_window_tokens: raise ValueError('token limits')
        if type(priority) is not int or not 0<=priority<=1000000: raise ValueError('priority')
        if not isinstance(capabilities,(tuple,list)) or any(not isinstance(v,str) or not v or len(v)>64 for v in capabilities): raise ValueError('capabilities')
        with self.db.transaction() as c:
            self._check_model_revision(c, expected_revision)
            if expected_revision is not None:
                provider = c.execute(
                    """SELECT p.is_archived FROM providers AS p
                       JOIN model_registry AS m USING (provider_id) WHERE m.model_id=?""",
                    (model_id,),
                ).fetchone()
                if provider is None:
                    raise KeyError("model")
                if provider["is_archived"]:
                    raise ValueError("archived provider")
            if c.execute('UPDATE model_registry SET name=?,api_model_id=?,complexity_level=?,context_window_tokens=?,max_output_tokens=?,capabilities_json=?,priority=?,verified=0,updated_at_utc=? WHERE model_id=? AND is_archived=0',(name,api_model_id,complexity_level,context_window_tokens,max_output_tokens,json.dumps(sorted(set(capabilities))),priority,_validate_utc_datetime(self.db._now_utc(),'now'),model_id)).rowcount!=1: raise KeyError('model')
            self._audit(c,'update','model',model_id)

    def set_verified(self, kind, ident, verified):
        # Explicit owner attestation, not an API connectivity check.
        if kind not in ('provider','model') or type(verified) is not bool: raise ValueError('verification')
        validate_identifier(ident,'identifier')
        table,key=('providers','provider_id') if kind=='provider' else ('model_registry','model_id')
        with self.db.transaction() as c:
            if c.execute(f'UPDATE {table} SET verified=?,updated_at_utc=? WHERE {key}=? AND is_archived=0',(int(verified),_validate_utc_datetime(self.db._now_utc(),'now'),ident)).rowcount!=1: raise KeyError(kind)
            self._audit(c,'owner_attestation',kind,ident)

    def record_transport_failure(self, provider_id, error):
        """Apply a provider's Retry-After to future selections only."""
        from src.provider_transport import ProviderHTTPError

        validate_identifier(provider_id, "provider_id")
        if (not isinstance(error, ProviderHTTPError) or error.status not in {429, 503}
                or type(error.retry_after) is not int or not 0 < error.retry_after <= 3600):
            return False
        with self.db.transaction() as conn:
            self._record_cooldown(conn, provider_id, error.retry_after, self.db._now_utc())
        return True

    @staticmethod
    def _record_cooldown(conn, provider_id, delay, now):
        until = _validate_utc_datetime(now + timedelta(seconds=delay), "retry_after")
        conn.execute("""INSERT INTO provider_cooldowns VALUES (?,?)
            ON CONFLICT(provider_id) DO UPDATE SET until_utc=max(until_utc,excluded.until_utc)""",
            (provider_id, until))

    def select_candidates(self, complexity_level, tokens, *, capabilities=(), max_cost_kopecks=0, preferred_provider_id=None, additional_usage=None, projected_usage=None):
        """Read-only planning snapshot. Never authorizes or executes requests.

        Token categories: input, output, cache read, cache write, reasoning.
        Counts must be conservative non-overlapping billing bounds supplied by caller.
        """
        if complexity_level not in ('L1','L2','L3','L4','L5'): raise ValueError('complexity')
        if not isinstance(tokens,(list,tuple)) or len(tokens)!=5 or any(type(v) is not int or not 0<=v<=2**63-1 for v in tokens): raise ValueError('tokens')
        if type(max_cost_kopecks) is not int or not 0<=max_cost_kopecks<=2**63-1: raise ValueError('cost limit')
        if not isinstance(capabilities,(list,tuple)) or any(not isinstance(v,str) or not v or len(v)>64 for v in capabilities): raise ValueError('capabilities')
        if preferred_provider_id is not None: validate_identifier(preferred_provider_id,'provider_id')
        if additional_usage is None:
            additional_usage = {}
        if type(additional_usage) is not dict or any(
            type(key) is not str or not key.startswith(("units:", "tokens:")) or len(key) > 56
            or type(value) is not int or not 0 <= value <= 2**63-1
            for key, value in additional_usage.items()
        ):
            raise ValueError("Invalid additional billing bounds")
        standard = dict(zip(("tokens:input", "tokens:output", "tokens:cache_read",
                             "tokens:cache_write", "tokens:reasoning"), tokens))
        if standard.keys() & additional_usage.keys():
            raise ValueError("Duplicate token bounds")
        bounds = {**standard, **additional_usage}
        required_categories = {key for key, value in bounds.items() if value}
        if projected_usage is not None and (type(projected_usage) is not dict or any(
            key not in bounds or type(value) is not int or not 0 <= value <= bounds[key]
            for key, value in projected_usage.items()
        )):
            raise ValueError("Projected usage exceeds billing bounds")
        extra_tokens = sum(value for key, value in additional_usage.items() if key.startswith("tokens:"))
        total_tokens = sum(tokens) + extra_tokens
        candidates=[]; rejected=[]
        with closing(self.db.connect()) as c:
            c.execute('BEGIN')
            revision=c.execute('SELECT revision FROM catalog_revision WHERE id=1').fetchone()[0]
            providers={r['provider_id']:dict(r) for r in c.execute('SELECT * FROM providers')}
            chain=[]; current=preferred_provider_id
            while current is not None:
                if current in chain or current not in providers: raise ValueError('invalid backup chain')
                chain.append(current); current=providers[current]['backup_provider_id']
            now=_validate_utc_datetime(self.db._now_utc(),'now')
            cooldowns = {row[0] for row in c.execute(
                "SELECT provider_id FROM provider_cooldowns WHERE until_utc > ?", (now,),
            )}
            metered_models = {row[0] for row in c.execute("SELECT DISTINCT model_id FROM metered_tariffs")}
            for m in c.execute('SELECT * FROM model_registry ORDER BY model_id'):
                p=providers[m['provider_id']]; reason=None; cost=None; projected=None
                if chain and p['provider_id'] not in chain: reason='outside_backup_chain'
                elif p['provider_id'] in cooldowns: reason='provider_cooldown'
                elif not p['is_active'] or p['is_archived'] or not m['is_active'] or m['is_archived']: reason='inactive'
                elif not p['verified'] or not m['verified'] or not m['api_model_id']: reason='unverified'
                elif m['complexity_level']!=complexity_level: reason='complexity_mismatch'
                elif not m['context_window_tokens'] or not m['max_output_tokens'] or total_tokens>m['context_window_tokens'] or tokens[1]+tokens[4]+extra_tokens>m['max_output_tokens']: reason='context_limit'
                elif not set(capabilities).issubset(json.loads(m['capabilities_json'])): reason='missing_capability'
                else:
                    try:
                        if m["model_id"] in metered_models:
                            row = c.execute("""SELECT version,rates,multiplier FROM metered_tariffs
                                WHERE model_id=? ORDER BY version DESC LIMIT 1""", (m["model_id"],)).fetchone()
                            rates = json.loads(row["rates"])
                            if not required_categories <= rates.keys() <= bounds.keys():
                                raise UnknownTariffError("Unknown billing bound")
                            cost = calculate_metered_cost(rates, {key: bounds[key] for key in rates}, row["multiplier"])
                            tariff_version = "metered:" + str(row["version"])
                            if projected_usage is not None and rates.keys() <= projected_usage.keys():
                                projected = calculate_metered_cost(
                                    rates, {key: projected_usage[key] for key in rates}, row["multiplier"],
                                )
                        else:
                            row = c.execute("""SELECT input_rate,output_rate,cache_read_rate,cache_write_rate,
                                reasoning_rate,multiplier,tariff_id FROM model_tariffs
                                WHERE model_id=? AND effective_at_utc<=? ORDER BY effective_at_utc DESC LIMIT 1""",
                                (m["model_id"], now)).fetchone()
                            if row is None or required_categories - standard.keys():
                                raise UnknownTariffError("Unknown tariff or extra billing category")
                            cost = calculate_cost(tuple(row)[:5], tokens, row[5])
                            tariff_version = "legacy:" + row[6]
                    except (UnknownTariffError, ValueError, OverflowError):
                        reason = "unknown_or_invalid_cost"
                    else:
                        if cost > min(max_cost_kopecks, p["individual_limit_kopecks"], p["daily_limit_kopecks"]):
                            reason = "cost_limit"
                if reason: rejected.append({'model_id':m['model_id'],'reason':reason}); continue
                candidates.append({'model_id':m['model_id'],'provider_id':p['provider_id'],'max_cost_kopecks':cost,'projected_cost_kopecks':projected,'tariff_version':tariff_version,'protocol':p['api_protocol'] or p['protocol'],'context_window_tokens':m['context_window_tokens'],'total_tokens':total_tokens,'provider_priority':p['priority'],'model_priority':m['priority'],'backup_rank':chain.index(p['provider_id']) if chain else 0,'execution_allowed':False})
            candidates.sort(key=lambda x:(x['max_cost_kopecks']>0,x['backup_rank'],-x['provider_priority'],-x['model_priority'],x['max_cost_kopecks'],x['model_id']))
        return {'catalog_revision':revision,'candidates':candidates,'rejected':rejected,'paid_requests_allowed':False,'execution_allowed':False}
