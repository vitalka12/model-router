
"""Independent read-only executor vault."""

import os
import re
import stat
from pathlib import Path

from src.secret_store import (
    _dpapi,
    SecretStoreUnavailableError,
)


class ExecutorVault:
    MAX_BLOB_SIZE = 65536

    def __init__(self, directory):
        self.directory = Path(directory)

    @staticmethod
    def _check_path(path, *, directory=False):
        info = path.lstat()

        if stat.S_ISLNK(info.st_mode):
            raise SecretStoreUnavailableError(
                "Symbolic links forbidden"
            )

        attributes = getattr(
            info, "st_file_attributes", 0
        )

        if attributes & 0x400:
            raise SecretStoreUnavailableError(
                "Reparse points forbidden"
            )

        valid = (
            stat.S_ISDIR(info.st_mode)
            if directory
            else stat.S_ISREG(info.st_mode)
        )

        if not valid:
            raise SecretStoreUnavailableError(
                "Invalid protected path"
            )

        return info

    def get_secret(self, provider_id, reference_id):
        try:
            if os.name != "nt":
                raise ValueError("Windows required")

            if not isinstance(provider_id, str):
                raise ValueError("Invalid provider")

            if not re.fullmatch(
                r"[A-Za-z0-9_.-]{1,128}", provider_id
            ):
                raise ValueError("Invalid provider")

            if not isinstance(reference_id, str):
                raise ValueError("Invalid reference")

            if not re.fullmatch(
                r"[0-9a-f]{32}", reference_id
            ):
                raise ValueError("Invalid reference")

            if not self.directory.is_absolute():
                raise ValueError("Absolute path required")

            for parent in reversed(
                self.directory.parents
            ):
                self._check_path(parent, directory=True)

            self._check_path(
                self.directory, directory=True
            )

            path = self.directory / (
                reference_id + ".dpapi"
            )

            info = self._check_path(path)

            if not 0 < info.st_size <= self.MAX_BLOB_SIZE:
                raise ValueError("Invalid blob size")

            with path.open("rb") as handle:
                data = handle.read(
                    self.MAX_BLOB_SIZE + 1
                )

            if not 0 < len(data) <= self.MAX_BLOB_SIZE:
                raise ValueError("Invalid blob")

            entropy = (
                "MODEL-ROUTER/v1/"
                + provider_id
                + "/"
                + reference_id
            ).encode("utf-8")

            secret = _dpapi(
                data, entropy, True
            ).decode("utf-8")

            if not 1 <= len(secret) <= 8192:
                raise ValueError("Invalid secret")

            if any(
                ord(char) < 33 or ord(char) == 127
                for char in secret
            ):
                raise ValueError("Invalid secret")

            return secret

        except Exception:
            raise SecretStoreUnavailableError(
                "Executor key unavailable"
            ) from None
