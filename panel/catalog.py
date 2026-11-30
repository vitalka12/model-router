
"""Read-only provider catalog for the owner panel."""

from src.database import DatabaseManager
from src.provider_catalog import ProviderCatalog


class CatalogService:
    def __init__(self, db_path):
        self._catalog = ProviderCatalog(
            DatabaseManager(str(db_path))
        )

    def get_providers(self):
        result = {
            "available": False,
            "providers": [],
            "total": None,
            "active": None,
            "verified": None,
            "archived": None,
        }

        try:
            providers = self._catalog.list_providers()

            result.update({
                "available": True,
                "providers": providers,
                "total": len(providers),
                "active": sum(
                    1 for p in providers
                    if p["is_active"] and not p["is_archived"]
                ),
                "verified": sum(
                    1 for p in providers
                    if p["verified"] and not p["is_archived"]
                ),
                "archived": sum(
                    1 for p in providers
                    if p["is_archived"]
                ),
            })

        except Exception:
            pass

        return result

    def get_models(self, provider_id=None, complexity_level=None):
        result = {
            "available": False,
            "models": [],
            "providers": [],
            "total": None,
            "active": None,
            "verified": None,
            "archived": None,
            "filtered_count": None,
            "selected_provider": provider_id,
            "selected_level": complexity_level,
        }

        if complexity_level not in (
            None, "L1", "L2", "L3", "L4", "L5"
        ):
            raise ValueError("Invalid complexity level")

        try:
            providers = self._catalog.list_providers()
            models = self._catalog.list_models()

            provider_map = {
                p["provider_id"]: p for p in providers
            }

            if any(
                m["provider_id"] not in provider_map
                for m in models
            ):
                return result

            filtered = []

            for model in models:
                if (
                    provider_id is not None
                    and model["provider_id"] != provider_id
                ):
                    continue

                if (
                    complexity_level is not None
                    and model["complexity_level"] != complexity_level
                ):
                    continue

                provider = provider_map[model["provider_id"]]

                item = dict(model)
                item["provider_name"] = provider["name"]
                item["provider_active"] = bool(
                    provider["is_active"]
                    and not provider["is_archived"]
                )
                item["provider_verified"] = bool(
                    provider["verified"]
                )

                filtered.append(item)

            result.update({
                "available": True,
                "models": filtered,
                "providers": [
                    {
                        "provider_id": p["provider_id"],
                        "name": p["name"],
                    }
                    for p in providers
                ],
                "total": len(models),
                "active": sum(
                    1 for m in models
                    if m["is_active"] and not m["is_archived"]
                ),
                "verified": sum(
                    1 for m in models
                    if m["verified"] and not m["is_archived"]
                ),
                "archived": sum(
                    1 for m in models
                    if m["is_archived"]
                ),
                "filtered_count": len(filtered),
            })

        except Exception:
            pass

        return result
