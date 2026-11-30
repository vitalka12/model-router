"""Deprecated fail-closed key store.

Plaintext in-memory storage was removed. Provider keys must use
``src.secret_store.SecretStore`` with an explicit DPAPI directory.
"""

from __future__ import annotations


class KeyStoreUnavailableError(RuntimeError):
    pass


class KeyStore:
    """Compatibility surface that always refuses key operations."""

    def __init__(self, storage_backend: str = "dpapi") -> None:
        self.backend = storage_backend

    def save_key(self, provider_id: str, key_value: str) -> None:
        raise KeyStoreUnavailableError("Plaintext key store is disabled")

    def get_key(self, provider_id: str):
        raise KeyStoreUnavailableError("Plaintext key store is disabled")

    def delete_key(self, provider_id: str) -> None:
        raise KeyStoreUnavailableError("Plaintext key store is disabled")

    def has_key(self, provider_id: str) -> bool:
        return False

    def is_available(self) -> bool:
        return False
