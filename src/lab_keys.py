"""Synthetic DPAPI provisioning split across executor and controller."""

import os
import re
import secrets
from uuid import uuid4

from src.ipc_protocol import validate_message_id
from src.secret_store import _dpapi
from src.trusted_launch import _sid, lab_root, regular_path


def _require_sid(expected):
    import win32api
    import win32con
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        if _sid(token) != expected:
            raise PermissionError("Unexpected fixture provisioning SID")
    finally:
        token.Close()


def create_executor_fixture(vault, provider, executor_sid):
    _require_sid(executor_sid)
    if type(provider) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", provider):
        raise ValueError("Invalid provider")
    directory = regular_path(vault, directory=True)
    if directory.name != "vault":
        raise ValueError("Fixture vault must be the lab vault")
    lab_root(directory.parent, require_marker=False)
    reference = uuid4().hex
    entropy = f"MODEL-ROUTER/v1/{provider}/{reference}".encode()
    protected = _dpapi(("synthetic-lab-" + secrets.token_hex(24)).encode(), entropy)
    with (directory / (reference + ".dpapi")).open("xb") as stream:
        stream.write(protected)
        stream.flush()
        os.fsync(stream.fileno())
    return reference


def register_controller_fixture(db, provider, reference, controller_sid):
    from src.provider_catalog import ProviderCatalog

    _require_sid(controller_sid)
    validate_message_id(reference)
    path = regular_path(db.db_path)
    if path.parent.name != "finance" or path.name != "router.sqlite":
        raise ValueError("Fixture database must be the lab finance database")
    lab_root(path.parent.parent, require_marker=False)
    with db.transaction() as conn:
        conn.execute("INSERT INTO provider_api_keys(provider_id,encrypted_key_reference) VALUES (?,?)",
                     (provider, reference))
        ProviderCatalog(db)._audit(conn, "synthetic_key_registered", "provider", provider)
