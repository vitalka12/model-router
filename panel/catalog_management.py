
"""Owner-only catalog management. No network execution."""

import re
import sqlite3

from src.database import DatabaseManager
from src.provider_catalog import (
    ProviderCatalog,
    StaleCatalogError,
    ProviderKeyBindingError,
)
from src.provider_adapters import (
    VALID_PROTOCOLS,
    validate_endpoint,
)


class CatalogValidationError(ValueError):
    pass


class CatalogConflictError(Exception):
    pass

class CatalogNotFoundError(Exception):
    pass


class CatalogStaleError(CatalogConflictError):
    pass


class CatalogKeyBindingError(CatalogConflictError):
    pass

class CatalogManagementService:

    def __init__(self, db_path):
        self._catalog = ProviderCatalog(
            DatabaseManager(str(db_path))
        )

    @staticmethod
    def validate_id(value):
        if not isinstance(value, str):
            raise CatalogValidationError("Invalid ID")

        if not re.fullmatch(
            r"[a-z0-9][a-z0-9_-]{0,63}", value
        ):
            raise CatalogValidationError("Invalid ID")

        return value

    @staticmethod
    def validate_name(value):
        if not isinstance(value, str):
            raise CatalogValidationError("Invalid name")

        value = value.strip()

        if not 1 <= len(value) <= 128:
            raise CatalogValidationError("Invalid name")

        if not value.isprintable():
            raise CatalogValidationError("Invalid name")

        return value

    @staticmethod
    def validate_integer(value, minimum, maximum):
        if type(value) is not int:
            raise CatalogValidationError("Invalid integer")

        if not minimum <= value <= maximum:
            raise CatalogValidationError("Invalid range")

        return value

    def create_provider(
        self,
        provider_id,
        name,
        protocol,
        base_url=None,
        *,
        priority=0,
        allow_local=False,
    ):
        provider_id = self.validate_id(provider_id)
        name = self.validate_name(name)

        if (
            not isinstance(protocol, str)
            or protocol not in VALID_PROTOCOLS
        ):
            raise CatalogValidationError(
                "Unsupported protocol"
            )

        priority = self.validate_integer(
            priority, 0, 1000000
        )

        if type(allow_local) is not bool:
            raise CatalogValidationError(
                "Invalid local access flag"
            )

        if allow_local and protocol != "ollama":
            raise CatalogValidationError(
                "Local access is restricted to Ollama"
            )

        if base_url == "":
            base_url = None

        if base_url is not None:
            if (
                not isinstance(base_url, str)
                or len(base_url) > 1024
            ):
                raise CatalogValidationError(
                    "Invalid endpoint"
                )

        try:
            validate_endpoint(
                protocol,
                base_url,
                allow_local=allow_local,
            )
        except ValueError:
            raise CatalogValidationError(
                "Invalid endpoint"
            ) from None

        try:
            self._catalog.add_provider(
                provider_id,
                name,
                protocol,
                base_url,
                priority=priority,
                allow_local=allow_local,
            )

        except sqlite3.IntegrityError:
            raise CatalogConflictError(
                "Catalog constraint violation"
            ) from None

        except ValueError:
            raise CatalogValidationError(
                "Invalid provider configuration"
            ) from None

        return {
            "created": True,
            "provider_id": provider_id,
            "is_active": False,
            "verified": False,
            "execution_allowed": False,
            "paid_requests_allowed": False,
        }

    def get_provider_for_edit(self, provider_id):
        provider_id = self.validate_id(provider_id)

        try:
            provider = (
                self._catalog.get_provider_configuration(
                    provider_id
                )
            )

        except KeyError:
            raise CatalogNotFoundError(
                "Provider not found"
            ) from None

        if provider["is_archived"]:
            raise CatalogConflictError(
                "Archived provider cannot be edited"
            )

        return provider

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
        expected_revision,
    ):
        provider_id = self.validate_id(provider_id)
        name = self.validate_name(name)

        if (
            not isinstance(protocol, str)
            or protocol not in VALID_PROTOCOLS
        ):
            raise CatalogValidationError(
                "Unsupported protocol"
            )

        priority = self.validate_integer(
            priority, 0, 1000000
        )

        timeout_seconds = self.validate_integer(
            timeout_seconds, 1, 600
        )

        daily_limit_kopecks = self.validate_integer(
            daily_limit_kopecks, 0, 2**63-1
        )

        individual_limit_kopecks = self.validate_integer(
            individual_limit_kopecks, 0, 2**63-1
        )

        expected_revision = self.validate_integer(
            expected_revision, 0, 2**63-1
        )

        if individual_limit_kopecks > daily_limit_kopecks:
            raise CatalogValidationError(
                "Request limit exceeds daily limit"
            )

        if type(allow_local) is not bool:
            raise CatalogValidationError(
                "Invalid local access flag"
            )

        if allow_local and protocol != "ollama":
            raise CatalogValidationError(
                "Local access is restricted to Ollama"
            )

        if base_url == "":
            base_url = None

        if base_url is not None:
            if (
                not isinstance(base_url, str)
                or len(base_url) > 1024
            ):
                raise CatalogValidationError(
                    "Invalid endpoint"
                )

        try:
            validate_endpoint(
                protocol,
                base_url,
                allow_local=allow_local,
            )

        except ValueError:
            raise CatalogValidationError(
                "Invalid endpoint"
            ) from None

        try:
            self._catalog.update_provider(
                provider_id,
                name=name,
                protocol=protocol,
                base_url=base_url,
                priority=priority,
                timeout_seconds=timeout_seconds,
                daily_limit_kopecks=daily_limit_kopecks,
                individual_limit_kopecks=individual_limit_kopecks,
                allow_local=allow_local,
                expected_revision=expected_revision,
            )

        except StaleCatalogError:
            raise CatalogStaleError(
                "Catalog changed. Reload the form."
            ) from None

        except ProviderKeyBindingError:
            raise CatalogKeyBindingError(
                "Endpoint change blocked by stored key"
            ) from None

        except KeyError:
            raise CatalogNotFoundError(
                "Provider unavailable"
            ) from None

        except sqlite3.IntegrityError:
            raise CatalogConflictError(
                "Catalog constraint violation"
            ) from None

        except ValueError:
            raise CatalogValidationError(
                "Invalid provider configuration"
            ) from None

        return {
            "updated": True,
            "provider_id": provider_id,
            "verified": False,
            "execution_allowed": False,
            "paid_requests_allowed": False,
        }

    def get_tariff_form(self, model_id):
        model_id = self.validate_id(model_id)
        try:
            return self._catalog.model_tariff_snapshot(model_id)
        except KeyError:
            raise CatalogNotFoundError("Model not found") from None

    def save_tariff(self, model_id, rates, multiplier, expected_revision):
        model_id = self.validate_id(model_id)
        revision = self.validate_integer(expected_revision, 0, 2**63 - 1)
        try:
            self._catalog.set_tariff(model_id, rates, multiplier, expected_revision=revision)
        except StaleCatalogError:
            raise CatalogStaleError("Catalog changed. Reload the form.") from None
        except KeyError:
            raise CatalogNotFoundError("Model not found") from None
        except (ValueError, OverflowError, sqlite3.IntegrityError):
            raise CatalogConflictError("Tariff cannot be saved") from None

    def get_model_form(self, model_id=None):
        if model_id is None:
            revision, providers = self._catalog.backup_catalog_snapshot()
            return {
                "model": None,
                "providers": [p for p in providers if not p["is_archived"]],
                "catalog_revision": revision,
            }
        model_id = self.validate_id(model_id)
        try:
            model = self._catalog.model_configuration(model_id)
        except KeyError:
            raise CatalogNotFoundError("Model not found") from None
        if model["is_archived"] or model["provider_archived"]:
            raise CatalogConflictError("Model is archived")
        return {"model": model, "providers": [], "catalog_revision": model["catalog_revision"]}

    def save_model(self, *, model_id, provider_id, name, api_model_id, complexity_level,
                   context_window_tokens, max_output_tokens, capabilities, priority, expected_revision):
        model_id = self.validate_id(model_id)
        name = self.validate_name(name)
        api_model_id = self.validate_name(api_model_id)
        if complexity_level not in ("L1", "L2", "L3", "L4", "L5"):
            raise CatalogValidationError("Invalid complexity")
        if max_output_tokens > context_window_tokens:
            raise CatalogValidationError("Invalid token limits")
        if len(capabilities) > 32 or any(not value.isprintable() or len(value) > 64 for value in capabilities):
            raise CatalogValidationError("Invalid capabilities")
        revision = self.validate_integer(expected_revision, 0, 2**63 - 1)
        parameters = {
            "name": name, "api_model_id": api_model_id, "complexity_level": complexity_level,
            "context_window_tokens": context_window_tokens, "max_output_tokens": max_output_tokens,
            "capabilities": capabilities, "priority": priority, "expected_revision": revision,
        }
        try:
            if provider_id is None:
                self._catalog.update_model(model_id, **parameters)
            else:
                self._catalog.add_model(model_id, self.validate_id(provider_id), **parameters)
        except CatalogValidationError:
            raise
        except StaleCatalogError:
            raise CatalogStaleError("Catalog changed. Reload the form.") from None
        except KeyError:
            raise CatalogNotFoundError("Model or provider not found") from None
        except (ValueError, sqlite3.IntegrityError):
            raise CatalogConflictError("Model cannot be saved") from None

    def get_model_state(self, model_id):
        model_id = self.validate_id(model_id)
        try:
            model = self._catalog.model_state_snapshot(model_id)
        except KeyError:
            raise CatalogNotFoundError("Model not found") from None

        if model["is_archived"]:
            actions = [] if model["provider_archived"] else ["restore"]
        elif model["is_active"]:
            actions = ["disable"]
        else:
            actions = ["archive"]
            if not model["provider_archived"] and model["api_model_id"]:
                actions.insert(0, "activate" if model["verified"] else "verify")
        return model, actions

    def transition_model(self, model_id, action, expected_revision):
        model_id = self.validate_id(model_id)
        if action not in ("verify", "activate", "disable", "archive", "restore"):
            raise CatalogValidationError("Invalid model action")
        revision = self.validate_integer(expected_revision, 0, 2**63 - 1)
        try:
            self._catalog.transition_model_state(model_id, action=action, expected_revision=revision)
        except StaleCatalogError:
            raise CatalogStaleError("Catalog changed. Reload the form.") from None
        except KeyError:
            raise CatalogNotFoundError("Model not found") from None
        except (sqlite3.IntegrityError, ValueError):
            raise CatalogConflictError("Model transition unavailable") from None

    def get_provider_backup(self, provider_id):
        provider_id = self.validate_id(provider_id)
        revision, rows = self._catalog.backup_catalog_snapshot()
        providers = {row["provider_id"]: row for row in rows}
        if provider_id not in providers:
            raise CatalogNotFoundError("Provider not found")

        provider = providers[provider_id]
        chain = [provider]
        seen = {provider_id}
        current = provider["backup_provider_id"]
        while current is not None and current in providers and current not in seen:
            seen.add(current)
            member = providers[current]
            chain.append(member)
            current = member["backup_provider_id"]

        choices = [
            row for row in rows
            if row["provider_id"] != provider_id and not row["is_archived"]
        ]
        return {
            "provider": provider,
            "chain": chain,
            "broken_chain": current is not None,
            "choices": choices,
            "catalog_revision": revision,
        }

    def update_provider_backup(self, provider_id, backup_id, expected_revision):
        provider_id = self.validate_id(provider_id)
        if backup_id is not None:
            backup_id = self.validate_id(backup_id)
        revision = self.validate_integer(expected_revision, 0, 2**63 - 1)
        try:
            return self._catalog.update_backup_provider(provider_id, backup_id, revision)
        except StaleCatalogError:
            raise CatalogStaleError("Catalog changed. Reload the form.") from None
        except KeyError:
            raise CatalogNotFoundError("Provider not found") from None
        except (sqlite3.IntegrityError, ValueError):
            raise CatalogConflictError("Backup change unavailable") from None

    def transition_provider(
        self,
        provider_id,
        *,
        action,
        expected_revision,
    ):
        provider_id = self.validate_id(provider_id)

        if (
            not isinstance(action, str)
            or action not in (
                "verify",
                "activate",
                "disable",
                "archive",
                "restore",
            )
        ):
            raise CatalogValidationError(
                "Invalid provider action"
            )

        expected_revision = self.validate_integer(
            expected_revision,
            0,
            2**63 - 1,
        )

        try:
            result = self._catalog.transition_provider_state(
                provider_id,
                action=action,
                expected_revision=expected_revision,
            )

        except StaleCatalogError:
            raise CatalogStaleError(
                "Catalog changed. Reload the form."
            ) from None

        except KeyError:
            raise CatalogNotFoundError(
                "Provider not found"
            ) from None

        except sqlite3.IntegrityError:
            raise CatalogConflictError(
                "Catalog constraint violation"
            ) from None

        except ValueError:
            raise CatalogConflictError(
                "Provider transition unavailable"
            ) from None

        return result
    def get_provider_for_transition(self, provider_id):
        provider_id = self.validate_id(provider_id)

        try:
            provider = (
                self._catalog.get_provider_configuration(
                    provider_id
                )
            )

        except KeyError:
            raise CatalogNotFoundError(
                "Provider not found"
            ) from None

        active = bool(provider["is_active"])
        archived = bool(provider["is_archived"])
        verified = bool(provider["verified"])

        if active and archived:
            raise CatalogConflictError(
                "Invalid provider state"
            )

        actions = []

        if archived:
            actions.append("restore")

        elif active:
            actions.append("disable")

        else:
            if verified:
                actions.append("activate")
            else:
                actions.append("verify")

            actions.append("archive")

        return {
            "provider_id": provider["provider_id"],
            "name": provider["name"],
            "is_active": active,
            "is_archived": archived,
            "verified": verified,
            "catalog_revision": provider["catalog_revision"],
            "available_actions": actions,
            "execution_allowed": False,
            "paid_requests_allowed": False,
        }