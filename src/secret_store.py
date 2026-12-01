"""Internal owner-side protected key vault. Never register as MCP tools.

Windows uses DPAPI. Linux uses an AES-256-GCM file vault whose master key is a
0600 file inside a 0700 directory. Both backends bind ciphertext to the provider
and reference through authenticated additional data.
"""
import ctypes as C
import os
import re
from pathlib import Path
from uuid import uuid4
from contextlib import closing

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

class SecretStoreUnavailableError(RuntimeError): pass


class StaleKeyRevisionError(SecretStoreUnavailableError):
    pass


FILE_MAGIC = b"MRFV1"
FILE_SUFFIX = ".vault"
DPAPI_SUFFIX = ".dpapi"


def default_backend():
    return "dpapi" if os.name == "nt" else "file"


def _mkdir_private(directory):
    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(directory, 0o700)


def _read_master_key(directory, *, create=False):
    path = Path(directory) / "vault.key"
    if path.is_symlink():
        raise SecretStoreUnavailableError("Invalid vault key")
    if path.exists():
        if not path.is_file():
            raise SecretStoreUnavailableError("Invalid vault key")
        data = path.read_bytes()
        if len(data) != 32:
            raise SecretStoreUnavailableError("Invalid vault key")
        return data
    if not create:
        raise SecretStoreUnavailableError("Vault key unavailable")
    _mkdir_private(Path(directory))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags, 0o600)
        try:
            os.write(descriptor, os.urandom(32))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if os.name != "nt":
            os.chmod(path, 0o600)
        return path.read_bytes()
    except FileExistsError:
        return _read_master_key(directory)
    except OSError:
        raise SecretStoreUnavailableError("Vault key write failed") from None


def _file_seal(data, entropy, directory):
    key = _read_master_key(directory, create=True)
    nonce = os.urandom(12)
    return FILE_MAGIC + nonce + AESGCM(key).encrypt(nonce, data, entropy)


def _file_open(blob, entropy, directory):
    if not blob.startswith(FILE_MAGIC) or len(blob) < len(FILE_MAGIC) + 12 + 16:
        raise SecretStoreUnavailableError("Invalid protected blob")
    key = _read_master_key(directory)
    nonce = blob[len(FILE_MAGIC):len(FILE_MAGIC) + 12]
    try:
        return AESGCM(key).decrypt(nonce, blob[len(FILE_MAGIC) + 12:], entropy)
    except Exception:
        raise SecretStoreUnavailableError("Protected blob failed authentication") from None

class _Blob(C.Structure):
    _fields_ = [('size', C.c_uint32), ('data', C.POINTER(C.c_ubyte))]

def _dpapi(data, entropy, decrypt=False):
    if os.name != 'nt':
        raise SecretStoreUnavailableError('DPAPI requires Windows')
    from ctypes import wintypes as W
    crypt = C.WinDLL('crypt32', use_last_error=True)
    kernel = C.WinDLL('kernel32', use_last_error=True)
    fn = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    P = C.POINTER(_Blob)
    fn.argtypes = [P, C.c_void_p, P, C.c_void_p, C.c_void_p, W.DWORD, P]
    fn.restype = W.BOOL
    kernel.LocalFree.argtypes = [C.c_void_p]
    kernel.LocalFree.restype = C.c_void_p
    buf = (C.c_ubyte * len(data)).from_buffer_copy(data)
    ent = (C.c_ubyte * len(entropy)).from_buffer_copy(entropy)
    source, extra, out = _Blob(len(data), buf), _Blob(len(entropy), ent), _Blob()
    try:
        if not fn(C.byref(source), None, C.byref(extra), None, None, 1, C.byref(out)):
            raise SecretStoreUnavailableError('DPAPI operation failed')
        return C.string_at(out.data, out.size)
    finally:
        C.memset(buf, 0, len(data))
        if out.data:
            C.memset(out.data, 0, out.size)
            kernel.LocalFree(out.data)

class SecretStore:
    def __init__(self, backend=None, *, db=None, directory=None):
        self.backend = backend or default_backend()
        if self.backend not in {"dpapi", "file"}:
            raise SecretStoreUnavailableError("Unsupported protected storage")
        self.db, self.directory = db, Path(directory) if directory is not None else None

    def is_available(self):
        if self.db is None or self.directory is None:
            return False
        if self.backend == "dpapi":
            return os.name == "nt"
        return self.backend == "file"

    def _require(self):
        if not self.is_available():
            raise SecretStoreUnavailableError('Protected storage unavailable')

    def selftest(self):
        """Encrypt and decrypt a random probe; never persists or returns it."""
        self._require()
        probe = os.urandom(16)
        entropy = b'MODEL-ROUTER/v1/selftest'
        try:
            encrypted = self._seal(probe, entropy)
            return self._open(encrypted, entropy) == probe
        except SecretStoreUnavailableError:
            return False

    def dpapi_selftest(self):
        """Legacy name used by the owner panel; works for both backends."""
        return self.selftest()

    def _seal(self, data, entropy):
        if self.backend == "dpapi":
            return _dpapi(data, entropy)
        return _file_seal(data, entropy, self.directory)

    def _open(self, data, entropy):
        if self.backend == "dpapi":
            return _dpapi(data, entropy, decrypt=True)
        return _file_open(data, entropy, self.directory)

    def _suffix(self):
        return DPAPI_SUFFIX if self.backend == "dpapi" else FILE_SUFFIX

    def _path(self, ref):
        if not isinstance(ref, str) or not re.fullmatch(r'[0-9a-f]{32}', ref):
            raise SecretStoreUnavailableError('Invalid protected reference')
        return self.directory / (ref + self._suffix())

    def _entropy(self, provider, ref):
        return ('MODEL-ROUTER/v1/' + provider + '/' + ref).encode('utf-8')

    def has_secret(self, reference_id):
        try:
            return self.is_available() and self._path(reference_id).is_file()
        except (OSError, SecretStoreUnavailableError):
            return False

    def _audit(self, c, action, provider):
        from src.provider_catalog import ProviderCatalog
        ProviderCatalog(self.db)._audit(c, action, 'provider', provider)

    @staticmethod
    def _check_revision(connection, expected_revision):
        if expected_revision is not None:
            actual = connection.execute("SELECT revision FROM catalog_revision WHERE id=1").fetchone()[0]
            if type(expected_revision) is not int or actual != expected_revision:
                raise StaleKeyRevisionError("Catalog changed")

    def provider_key_status(self, provider):
        self._require()
        with closing(self.db.connect()) as connection:
            row = connection.execute(
                """SELECT p.name, p.is_archived, k.encrypted_key_reference, r.revision
                   FROM providers AS p LEFT JOIN provider_api_keys AS k USING (provider_id)
                   CROSS JOIN catalog_revision AS r WHERE p.provider_id=? AND r.id=1""",
                (provider,),
            ).fetchone()
        if row is None:
            raise KeyError("provider")
        ref = row["encrypted_key_reference"]
        status = "absent"
        if ref is not None:
            try:
                path = self._path(ref)
                usable = not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= 65536
                status = "present" if usable else "unavailable"
            except (OSError, SecretStoreUnavailableError):
                status = "unavailable"
        return {"provider_id": provider, "name": row["name"], "archived": bool(row["is_archived"]),
                "catalog_revision": row["revision"], "status": status}

    def _write(self, provider, secret, replace, expected_revision):
        self._require()
        if not isinstance(secret, str) or not 1 <= len(secret) <= 8192 or any(ord(x)<33 or ord(x)==127 for x in secret):
            raise ValueError('Invalid secret format')
        ref = uuid4().hex
        path = self._path(ref)
        old = None
        try:
            encrypted = self._seal(secret.encode('utf-8'), self._entropy(provider, ref))
            _mkdir_private(self.directory)
            with self.db.transaction() as c:
                self._check_revision(c, expected_revision)
                if not c.execute('SELECT 1 FROM providers WHERE provider_id=? AND is_archived=0',(provider,)).fetchone():
                    raise SecretStoreUnavailableError('Provider unavailable')
                row = c.execute('SELECT encrypted_key_reference FROM provider_api_keys WHERE provider_id=?',(provider,)).fetchone()
                if bool(row) != replace:
                    raise SecretStoreUnavailableError('Invalid key operation')
                old = row[0] if row else None
                with path.open('xb') as f:
                    f.write(encrypted); f.flush(); os.fsync(f.fileno())
                if os.name != 'nt':
                    os.chmod(path, 0o600)
                c.execute("INSERT INTO provider_api_keys(provider_id,encrypted_key_reference) VALUES(?,?) ON CONFLICT(provider_id) DO UPDATE SET encrypted_key_reference=excluded.encrypted_key_reference,updated_at_utc=datetime('now')",(provider,ref))
                self._audit(c,'key_replace' if replace else 'key_add',provider)
        except StaleKeyRevisionError:
            raise
        except Exception:
            # Retain encrypted orphan on ambiguous commit; never delete a possibly committed key.
            raise SecretStoreUnavailableError('Protected key write failed') from None
        if old:
            self._cleanup(old)
        return ref

    def _cleanup(self, ref):
        try: self._path(ref).unlink(missing_ok=True)
        except (OSError, SecretStoreUnavailableError): pass

    def save_secret(self, provider_id, secret, *, expected_revision=None):
        return self._write(provider_id, secret, False, expected_revision)
    def replace_secret(self, provider_id, secret, *, expected_revision=None):
        return self._write(provider_id, secret, True, expected_revision)

    def delete_secret(self, provider_id, *, expected_revision=None):
        self._require()
        try:
            with self.db.transaction() as c:
                self._check_revision(c, expected_revision)
                row = c.execute('SELECT encrypted_key_reference FROM provider_api_keys WHERE provider_id=?',(provider_id,)).fetchone()
                if not row: raise SecretStoreUnavailableError('Key unavailable')
                c.execute('DELETE FROM provider_api_keys WHERE provider_id=?',(provider_id,))
                self._audit(c,'key_delete',provider_id)
            self._cleanup(row[0])
        except StaleKeyRevisionError:
            raise
        except Exception:
            raise SecretStoreUnavailableError('Protected key deletion failed') from None

    def inspect_recovery(self):
        """Owner-only, read-only recovery inventory. Never decrypt or delete files.

        Hold the database write lock to exclude concurrent vault mutations.
        Orphans are retained for explicit offline recovery, not auto-deleted.
        """
        self._require()
        try:
            with self.db.transaction() as c:
                refs = {row[0] for row in c.execute(
                    'SELECT encrypted_key_reference FROM provider_api_keys')}
                for ref in refs:
                    self._path(ref)  # reject malformed database references
                files = set()
                invalid = 0
                if self.directory.exists():
                    pattern = re.compile(r'[0-9a-f]{32}' + re.escape(self._suffix()))
                    for path in self.directory.iterdir():
                        if not pattern.fullmatch(path.name):
                            continue
                        if path.is_symlink() or not path.is_file():
                            invalid += 1
                            continue
                        if not 0 < path.stat().st_size <= 65536:
                            invalid += 1
                            continue
                        files.add(path.stem)
                return {'referenced_count': len(refs),
                        'missing_count': len(refs - files),
                        'orphan_count': len(files - refs),
                        'invalid_count': invalid,
                        'healthy': refs == files and invalid == 0}
        except Exception:
            raise SecretStoreUnavailableError('Protected storage inspection failed') from None

    def get_secret(self, provider_id):
        """Trusted execution only; no logging, serialization or MCP exposure."""
        self._require()
        try:
            with closing(self.db.connect()) as c:
                row = c.execute('SELECT k.encrypted_key_reference FROM provider_api_keys k JOIN providers p USING(provider_id) WHERE k.provider_id=? AND p.is_archived=0',(provider_id,)).fetchone()
                if not row: raise SecretStoreUnavailableError('Key unavailable')
                ref = row[0]
                path = self._path(ref)
                if path.is_symlink() or not path.is_file():
                    raise SecretStoreUnavailableError('Invalid protected file')
                with path.open('rb') as f: data = f.read(65537)
                if not data or len(data)>65536: raise SecretStoreUnavailableError('Invalid protected blob')
                return self._open(data, self._entropy(provider_id, ref)).decode('utf-8')
        except Exception:
            raise SecretStoreUnavailableError('Protected key unavailable') from None

