"""Private headless credentials; external provisioning always remains authoritative."""

from __future__ import annotations



import json
import os
import re
import stat
import tempfile
from collections import Counter
from pathlib import Path
from threading import RLock

from app.credentials import (
    CREDENTIAL_LABELS, MAX_CREDENTIAL_LENGTH, CredentialError, CredentialManager, CredentialName,
)


def write_private_json(path: Path, data: object) -> None:
    """Atomically replace an owner-only JSON file inside an owner-only directory."""
    temporary = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix":
            os.chmod(path.parent, 0o700)
        descriptor, filename = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        temporary = Path(filename)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(data, output, ensure_ascii=True)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class ServerCredentialStore:
    """One bounded, atomic secret document in the private persistent profile.

    This is access-controlled storage, not encryption at rest. Never use ordinary
    configuration recovery/backups here: those have different disclosure rules.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = RLock()

    def _check_path(self) -> None:
        if any(path.is_symlink() for path in (self.path, *self.path.parents)):
            raise CredentialError("server_credentials.private_credential_storage_not_use_symbolic")

    def _read(self) -> dict[str, str]:
        try:
            self._check_path()
            descriptor = os.open(self.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                 | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(descriptor, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or (os.name == "posix" and
                        (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
                    raise ValueError
                raw = source.read(262145)
            if len(raw) > 262144:
                raise ValueError
            def unique(pairs):
                result = {}
                for key, value in pairs:
                    if key in result:
                        raise ValueError
                    result[key] = value
                return result
            data = json.loads(raw, object_pairs_hook=unique)
            if not isinstance(data, dict):
                raise ValueError
            for name in data:
                CredentialManager.parse_stored_name(name)
            for value in data.values():
                self.validate(value)
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, UnicodeError):
            raise CredentialError("server_credentials.cannot_read_private_server_credentials_restore") from None

    @staticmethod
    def validate(value: object) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,8192}", value.strip()):
            raise CredentialError("server_credentials.use_nonempty_credential_most_visible_ascii", maximum=str(MAX_CREDENTIAL_LENGTH))
        return value.strip()

    def get(self, name: str) -> str | None:
        with self._lock:
            return self._read().get(str(name))

    def _write(self, data: dict[str, str]) -> None:
        try:
            self._check_path()
            write_private_json(self.path, data)
        except OSError:
            raise CredentialError("server_credentials.could_not_save_private_server_credentials") from None

    def replace(self, name: str, value: str) -> None:
        value = self.validate(value)
        with self._lock:
            self._write(self._read() | {str(name): value})

    def remove(self, name: str) -> bool:
        with self._lock:
            data = self._read()
            if str(name) not in data:
                return False
            del data[str(name)]
            self._write(data)
            return True


class ServerCredentialManager(CredentialManager):
    def __init__(self, external, store: ServerCredentialStore) -> None:
        super().__init__(external, store=store)
        self.validation = {name: "not_tested" for name in CredentialName}
        self._generation: Counter[str] = Counter()

    def reset_validation(self, name: str) -> None:
        self._generation[name] += 1
        self.validation[name] = "not_tested"

    async def test(self, name: object, *, http_client, twitch_client_id: str) -> None:
        parsed = self.parse_name(name)
        generation = self._generation[parsed]
        try:
            await super().test(parsed, http_client=http_client, twitch_client_id=twitch_client_id)
        except CredentialError:
            if generation == self._generation[parsed]:
                self.validation[parsed] = "validation_failed"
            raise
        if generation == self._generation[parsed]:
            self.validation[parsed] = "valid"

    def effective_value(self, name: CredentialName) -> str | None:
        # Unlike Desktop's fallback ordering, server external inputs cannot be
        # shadowed. Storage failures fail closed instead of hiding a broken file.
        return self._environment_fallbacks.get(name) or self._store.get(name)

    def statuses(self) -> tuple:
        # Server callers use the explicit projection below, never keyring status.
        return ()

    def server_status(self, name: str) -> dict:
        external = bool(self._environment_fallbacks.get(name))
        return {"name": str(name), "label": CREDENTIAL_LABELS.get(name, "AI provider API key"),
            "configured": bool(self.effective_value(name)),
            "source": "environment" if external else
                      "server_file" if self._store.get(name) else "missing",
            "secure_storage_available": True, "managed": not external,
            "validation_status": self.validation.get(name, "not_tested")}

    def server_statuses(self) -> list[dict]:
        # The custom key is shown with its connection in AI setup, not in this list.
        return [self.server_status(name) for name in (
                CredentialName.TWITCH_CLIENT_SECRET, CredentialName.GEMINI_API_KEY,
                CredentialName.DEEPSEEK_API_KEY, CredentialName.OPENAI_API_KEY)]

    def ai_key_status(self, connection_id: str) -> dict[str, object]:
        return self.server_status(self.ai_key_name(connection_id))

    def check_managed(self, name: object) -> str:
        parsed = self.parse_stored_name(name)
        if self._environment_fallbacks.get(parsed):
            raise CredentialError("server_credentials.credential_externally_managed_rotate_remove_environment")
        return parsed

    def replace(self, name: object, value: object) -> None:
        parsed = self.check_managed(name)
        self._store.replace(parsed, self._store.validate(value))
        self.reset_validation(parsed)

    def remove(self, name: object) -> bool:
        parsed = self.check_managed(name)
        changed = self._store.remove(parsed)
        self.reset_validation(parsed)
        return changed
