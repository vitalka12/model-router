"""Reference Python client for the MODEL-ROUTER integration gateway.

Only the signed envelope is sent. The service secret must come from a local
secret store, never from browser code or a repository.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
import urllib.request

VERSION = 1


def canonical(body):
    data = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return data, hashlib.sha256(data).hexdigest()


def signature(secret, project_id, method, path, timestamp, nonce, digest):
    message = json.dumps({
        "project_id": project_id, "method": method, "path": path,
        "timestamp": timestamp, "nonce": nonce, "body_sha256": digest,
    }, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


class HTTPTransport:
    def __init__(self, base_url, timeout=30):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def __call__(self, envelope):
        request = urllib.request.Request(
            self.base_url + envelope["path"],
            data=json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Project-Id": envelope["project_id"],
                "X-Timestamp": str(envelope["timestamp"]),
                "X-Nonce": envelope["nonce"],
                "X-Signature": envelope["signature"],
                "X-Body-SHA256": envelope["body_sha256"],
            },
            method=envelope["method"],
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))


class IntegrationClient:
    def __init__(self, project_id, secret, transport, *, version=VERSION, timeout=30):
        self.project_id, self.secret = project_id, secret
        self.transport, self.version, self.timeout = transport, version, timeout

    def call(self, path, body, *, method="POST", deadline=None):
        _data, digest = canonical(body)
        now = int(time.time())
        envelope = {
            "version": self.version, "project_id": self.project_id,
            "method": method, "path": path, "timestamp": now,
            "nonce": secrets.token_hex(16), "body": body,
            "body_sha256": digest,
        }
        envelope["signature"] = signature(
            self.secret, self.project_id, method, path, now,
            envelope["nonce"], digest,
        )
        if deadline is not None:
            envelope["deadline"] = deadline
        return self.transport(envelope)
