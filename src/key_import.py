"""Trusted owner-side import of a provider API key into DPAPI.

This module is never exposed through the panel or MCP. The key is read with a
hidden prompt, encrypted with Windows DPAPI and written to a local vault file;
only the provider metadata is stored in SQLite. No network request is made.
"""

from __future__ import annotations

import getpass
from pathlib import Path
import re
import secrets

from src.database import DatabaseManager
from src.secret_store import SecretStore, SecretStoreUnavailableError

_PROVIDER = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MAX_KEY_LENGTH = 8192


class KeyImportError(ValueError):
    pass


class KeyStorageUnavailable(KeyImportError):
    pass


class KeyAlreadyPresent(KeyImportError):
    pass


class KeyFormatError(KeyImportError):
    pass


class KeyProviderMissing(KeyImportError):
    pass


_SAFE_MESSAGES = {
    "invalid provider id": "Некорректный идентификатор провайдера.",
    "invalid replace flag": "Некорректный признак замены ключа.",
    "invalid key length": "Ключ пустой или слишком длинный.",
    "key must not contain spaces or control characters":
        "Ключ содержит пробелы или управляющие символы.",
    "Windows DPAPI is unavailable":
        "Windows DPAPI недоступен в текущем окружении.",
    "provider not found": "Провайдер не найден.",
    "provider is archived": "Провайдер архивирован.",
    "key already present; use replace":
        "Ключ уже сохранён. Установите галочку «Заменить существующий ключ».",
    "key not present": "Ключ не зарегистрирован; удалять нечего.",
    "protected storage is unavailable":
        "Защищённое хранилище DPAPI недоступно. Проверьте профиль Windows и права на vault.",
    "provider unavailable": "Провайдер недоступен для записи ключа.",
}


def describe_key_error(error):
    """Safe diagnostic text. Never contains key material."""
    if isinstance(error, KeyStorageUnavailable):
        return "Защищённое хранилище DPAPI недоступно. Проверьте профиль Windows и права на vault."
    if isinstance(error, KeyAlreadyPresent):
        return "Ключ уже сохранён. Установите галочку «Заменить существующий ключ»."
    if isinstance(error, KeyFormatError):
        return "Ключ пустой, слишком длинный или содержит пробелы/управляющие символы."
    if isinstance(error, KeyProviderMissing):
        return "Провайдер не найден или архивирован."
    message = str(error) if isinstance(error, KeyImportError) else ""
    return _SAFE_MESSAGES.get(message, "Не удалось сохранить ключ. Проверьте провайдера и окружение DPAPI.")


def _key(value):
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_KEY_LENGTH:
        raise KeyFormatError("invalid key length")
    if any(ord(character) < 33 or ord(character) == 127 for character in value):
        raise KeyFormatError("key must not contain spaces or control characters")
    return value


def import_provider_key(database, vault, provider_id, *, replace=False,
                        prompt=None):
    """Import one provider key. Returns metadata only, never the key."""
    if not isinstance(provider_id, str) or not _PROVIDER.fullmatch(provider_id):
        raise KeyImportError("invalid provider id")
    if not isinstance(replace, bool):
        raise KeyImportError("invalid replace flag")
    prompt = prompt if callable(prompt) else getpass.getpass

    store = SecretStore("dpapi", db=DatabaseManager(str(database)),
                        directory=Path(vault))
    if not store.is_available():
        raise KeyImportError("Windows DPAPI is unavailable")

    try:
        status = store.provider_key_status(provider_id)
    except KeyError:
        raise KeyImportError("provider not found") from None
    except SecretStoreUnavailableError:
        raise KeyImportError("protected storage is unavailable") from None

    if status["status"] != "absent" and not replace:
        raise KeyImportError("key already present; use replace")
    if status["archived"]:
        raise KeyImportError("provider is archived")

    first = _key(prompt("API key (hidden): "))
    second = _key(prompt("Repeat API key (hidden): "))
    if not secrets.compare_digest(first, second):
        raise KeyImportError("keys do not match")

    try:
        if replace:
            store.replace_secret(provider_id, first,
                                 expected_revision=status["catalog_revision"])
        else:
            store.save_secret(provider_id, first,
                              expected_revision=status["catalog_revision"])
    except SecretStoreUnavailableError:
        raise KeyImportError("protected key write failed") from None
    finally:
        first = second = None

    return store.provider_key_status(provider_id)


def store_provider_key_value(database, vault, provider_id, value, *, replace=False,
                             expected_revision=None):
    """Store a key entered by the owner in the local panel.

    The caller must already be authenticated as the local owner. The value is
    validated, encrypted with DPAPI and never returned or logged.
    """
    if not isinstance(provider_id, str) or not _PROVIDER.fullmatch(provider_id):
        raise KeyFormatError("invalid provider id")
    if not isinstance(replace, bool):
        raise KeyFormatError("invalid replace flag")
    secret = _key(value)
    store = SecretStore("dpapi", db=DatabaseManager(str(database)),
                        directory=Path(vault))
    if not store.is_available():
        raise KeyStorageUnavailable("Windows DPAPI is unavailable")
    try:
        status = store.provider_key_status(provider_id)
        if status["archived"]:
            raise KeyProviderMissing("provider is archived")
        if status["status"] != "absent" and not replace:
            raise KeyAlreadyPresent("key already present; use replace")
        if replace:
            store.replace_secret(provider_id, secret, expected_revision=expected_revision)
        else:
            store.save_secret(provider_id, secret, expected_revision=expected_revision)
    except KeyError:
        raise KeyProviderMissing("provider not found") from None
    except SecretStoreUnavailableError:
        raise KeyStorageUnavailable("protected storage is unavailable") from None
    finally:
        secret = None
    return store.provider_key_status(provider_id)


def delete_provider_key(database, vault, provider_id, *, expected_revision=None):
    """Delete one provider key from DPAPI and its SQLite reference."""
    if not isinstance(provider_id, str) or not _PROVIDER.fullmatch(provider_id):
        raise KeyFormatError("invalid provider id")
    store = SecretStore("dpapi", db=DatabaseManager(str(database)),
                        directory=Path(vault))
    if not store.is_available():
        raise KeyStorageUnavailable("Windows DPAPI is unavailable")
    try:
        status = store.provider_key_status(provider_id)
        if status["status"] == "absent":
            raise KeyProviderMissing("key not present")
        store.delete_secret(provider_id, expected_revision=expected_revision)
    except KeyError:
        raise KeyProviderMissing("provider not found") from None
    except SecretStoreUnavailableError:
        raise KeyStorageUnavailable("protected storage is unavailable") from None
    return store.provider_key_status(provider_id)


def provider_key_status(database, vault, provider_id):
    if not isinstance(provider_id, str) or not _PROVIDER.fullmatch(provider_id):
        raise KeyImportError("invalid provider id")
    store = SecretStore("dpapi", db=DatabaseManager(str(database)),
                        directory=Path(vault))
    if not store.is_available():
        raise KeyImportError("Windows DPAPI is unavailable")
    try:
        return store.provider_key_status(provider_id)
    except KeyError:
        raise KeyImportError("provider not found") from None
    except SecretStoreUnavailableError:
        raise KeyImportError("protected storage is unavailable") from None
