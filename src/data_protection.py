"""Field whitelist and conservative secret masking."""

from __future__ import annotations

import re

FORBIDDEN_PATTERNS = (".env", "secret", "key", "token", "password", "personal_data")
REDACTED = "[REDACTED]"

_SECRET = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    r"|\b(?:sk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{16,}|xox[baprs]-[A-Za-z0-9-]{12,}"
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[A-Za-z0-9_-]{35})\b"
    r"|\bBearer[ \t]+[A-Za-z0-9._~+/=-]{8,}"
    r"|\b(?:api[_-]?key|access[_-]?token|client[_-]?secret|password)[\x22\x27]?[ \t]*[:=][ \t]*[\x22\x27]?[^\s\x22\x27,;]{4,}",
    re.IGNORECASE,
)


def is_allowed_field(field_name: str) -> bool:
    if not isinstance(field_name, str) or not field_name:
        return False
    lower = field_name.casefold()
    return not any(pattern in lower for pattern in FORBIDDEN_PATTERNS)


def mask_secrets(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("text required")
    return _SECRET.sub(REDACTED, text)
