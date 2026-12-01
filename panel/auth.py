import hashlib
import secrets
import time
import threading

from dataclasses import dataclass
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from argon2.low_level import Type


AUTH_PATH = (
    Path(__file__).resolve().parents[1]
    / "data"
    / "panel_owner.hash"
)

COOKIE_NAME = "model_router_panel_session"

MAX_ATTEMPTS = 5
LOCK_SECONDS = 900
IDLE_SECONDS = 1800
SESSION_SECONDS = 28800
MAX_SESSIONS = 16

PASSWORD_HASHER = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


@dataclass
class Session:
    created_at: float
    last_seen: float
    csrf_token: str
    flash_message: str = ""
    project_secret: str = ""
    resume_confirmation: tuple[str, int, float] | None = None


class OwnerAuth:

    def __init__(self, password_path=AUTH_PATH, clock=time.monotonic):
        self.password_path = Path(password_path)
        self.clock = clock
        self.sessions = {}
        self.failed_attempts = 0
        self.locked_until = 0.0
        self.lock = threading.RLock()

    def _password_hash(self):
        try:
            value = self.password_path.read_text(
                encoding="ascii"
            ).strip()

            if not value.startswith("$argon2id$"):
                return None

            return value
        except (OSError, UnicodeError):
            return None

    def configured(self):
        return self._password_hash() is not None

    @staticmethod
    def _digest(token):
        return hashlib.sha256(
            token.encode("utf-8")
        ).hexdigest()

    def _cleanup(self, now):
        expired = [
            key for key, session in self.sessions.items()
            if now - session.created_at >= SESSION_SECONDS
            or now - session.last_seen >= IDLE_SECONDS
        ]

        for key in expired:
            self.sessions.pop(key, None)

    def _check_password(self, password):
        now = self.clock()

        if now < self.locked_until:
            return "locked"

        if self.locked_until:
            self.locked_until = 0.0
            self.failed_attempts = 0

        stored_hash = self._password_hash()

        if stored_hash is None:
            return "not_configured"

        valid = False

        if isinstance(password, str) and len(password) <= 256:
            try:
                valid = PASSWORD_HASHER.verify(
                    stored_hash, password
                )
            except (VerificationError, ValueError):
                valid = False

        if not valid:
            self.failed_attempts += 1

            if self.failed_attempts >= MAX_ATTEMPTS:
                self.locked_until = self.clock() + LOCK_SECONDS
                return "locked"

            return "invalid_credentials"

        self.failed_attempts = 0
        return "success"

    def login(self, password):
        with self.lock:
            result = self._check_password(password)
            if result != "success":
                return None, result

            self.failed_attempts = 0
            now = self.clock()
            self._cleanup(now)

            if len(self.sessions) >= MAX_SESSIONS:
                oldest = min(
                    self.sessions,
                    key=lambda key: self.sessions[key].last_seen,
                )
                self.sessions.pop(oldest, None)

            token = secrets.token_urlsafe(32)

            self.sessions[self._digest(token)] = Session(
                created_at=now,
                last_seen=now,
                csrf_token=secrets.token_urlsafe(32),
            )

            return token, "success"

    def get_session(self, token):
        if not token or len(token) > 128:
            return None

        with self.lock:
            now = self.clock()
            self._cleanup(now)

            session = self.sessions.get(self._digest(token))

            if session is None:
                return None

            session.last_seen = now
            return session


    def verify_csrf(self, token, csrf_token):
        if not isinstance(csrf_token, str):
            return False

        if len(csrf_token) != 43:
            return False

        if not csrf_token.isascii():
            return False

        session = self.get_session(token)

        if session is None:
            return False

        return secrets.compare_digest(
            session.csrf_token,
            csrf_token,
        )

    def issue_resume_confirmation(self, token, revision):
        with self.lock:
            session = self.get_session(token)
            if session is None:
                return None
            challenge = secrets.token_urlsafe(32)
            session.resume_confirmation = (self._digest(challenge), revision, self.clock() + 180)
            return challenge

    def confirm_resume(self, token, challenge, revision, password):
        with self.lock:
            session = self.get_session(token)
            if session is None or not session.resume_confirmation:
                return False
            digest, issued_revision, expires = session.resume_confirmation
            if (len(challenge) != 43 or not secrets.compare_digest(digest, self._digest(challenge))
                    or revision != issued_revision or self.clock() >= expires):
                return False
            session.resume_confirmation = None
            return self._check_password(password) == "success"

    def set_flash(self, token, message):
        if not isinstance(token, str):
            return False

        if message not in (
            "provider_updated",
            "provider_verify",
            "provider_activate",
            "provider_disable",
            "provider_archive",
            "provider_restore",
            "provider_backup_updated",
            "provider_backup_removed",
        ):
            return False
        with self.lock:
            session = self.get_session(token)

            if session is None:
                return False

            session.flash_message = message
            return True

    def set_project_secret(self, token, secret):
        """Keep a newly issued project secret for one redirect, never in the URL."""
        if not isinstance(token, str) or not isinstance(secret, str) or not secret:
            return False
        with self.lock:
            session = self.get_session(token)
            if session is None:
                return False
            session.project_secret = secret
            return True

    def consume_project_secret(self, token):
        if not isinstance(token, str):
            return ""
        with self.lock:
            session = self.get_session(token)
            if session is None:
                return ""
            secret = session.project_secret
            session.project_secret = ""
            return secret

    def consume_flash(self, token):
        if not isinstance(token, str):
            return ""

        with self.lock:
            session = self.get_session(token)

            if session is None:
                return ""

            message = session.flash_message
            session.flash_message = ""

            return message

    def logout(self, token):
        if token and len(token) <= 128:
            with self.lock:
                self.sessions.pop(self._digest(token), None)

