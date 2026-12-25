"""Directory → account mappings for `cswap run` auto-resolution.

Maps a normalized absolute directory path to a stored account identity
(email + organizationUuid). `cswap run` with no account argument resolves the
current working directory to the nearest mapped ancestor and launches that
account in session mode.

Persisted to ``<backup_dir>/mappings.json``. Identity is stored as the stable
(email, organizationUuid) composite rather than the slot number, since slot
numbers are reused when accounts are removed and re-added. This module is
deliberately decoupled from ``switcher`` (it never imports it): callers resolve
an entry's (email, org) to a live slot via the switcher themselves.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from claude_swap.exceptions import ConfigError
from claude_swap.fsutil import atomic_write_text
from claude_swap.locking import FileLock
from claude_swap.models import get_timestamp

SCHEMA_VERSION = 1


def normalize_path(p: str | Path) -> str:
    """Normalize a path to a stable, comparable mapping key.

    Expands ``~``, makes the path absolute, resolves symlinks, and applies
    ``os.path.normcase`` (case-folding on Windows, a no-op on POSIX) so the
    same directory always produces the same key regardless of how it was typed.
    """
    resolved = Path(p).expanduser().resolve()
    return os.path.normcase(str(resolved))


class MappingStore:
    """Reads and writes ``<backup_dir>/mappings.json``."""

    def __init__(self, backup_dir: Path):
        self.path = Path(backup_dir) / "mappings.json"
        self._lock_path = Path(backup_dir) / ".mappings.lock"

    def load(self) -> dict[str, dict]:
        """Return the normalized-path → entry map (empty on missing/corrupt)."""
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            return {}
        if not isinstance(data, dict):
            return {}
        mappings = data.get("mappings", {})
        return mappings if isinstance(mappings, dict) else {}

    def _load_for_write(self) -> dict[str, dict]:
        """Like :meth:`load`, but a table it cannot read errors, never ``{}``.

        A change starting from ``{}`` would replace every other mapping.
        """
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (ValueError, OSError) as e:
            raise ConfigError(
                f"could not read {self.path} ({e}); fix or delete it before "
                "changing mappings"
            ) from e
        mappings = data.get("mappings", {}) if isinstance(data, dict) else None
        if not isinstance(mappings, dict):
            raise ConfigError(
                f"{self.path} is not a mapping table; fix or delete it before "
                "changing mappings"
            )
        return mappings

    def all(self) -> dict[str, dict]:
        """Public alias for the full mapping table."""
        return self.load()

    def get(self, path: str | Path) -> dict | None:
        """Exact-match lookup for a normalized path (no ancestor walk)."""
        return self.load().get(normalize_path(path))

    def set(self, path: str | Path, email: str, org_uuid: str) -> None:
        """Upsert a mapping for ``path`` and persist atomically."""
        with FileLock(self._lock_path):
            mappings = self._load_for_write()
            mappings[normalize_path(path)] = {
                "email": email,
                "organizationUuid": org_uuid or "",
                "added": get_timestamp(),
            }
            self._write(mappings)

    def remove(self, path: str | Path) -> bool:
        """Delete the mapping for ``path``; return whether one was removed."""
        with FileLock(self._lock_path):
            mappings = self._load_for_write()
            if mappings.pop(normalize_path(path), None) is None:
                return False
            self._write(mappings)
            return True

    def prune_account(self, email: str, org_uuid: str) -> int:
        """Drop every mapping pointing at (email, org_uuid). Return count removed."""
        if not self.path.exists():
            return 0
        with FileLock(self._lock_path):
            return self._prune_account_locked(email, org_uuid)

    def _prune_account_locked(self, email: str, org_uuid: str) -> int:
        mappings = self.load()
        org = org_uuid or ""
        doomed = [
            key
            for key, entry in mappings.items()
            if entry.get("email") == email
            and (entry.get("organizationUuid", "") or "") == org
        ]
        for key in doomed:
            del mappings[key]
        if doomed:
            self._write(mappings)
        return len(doomed)

    def resolve(self, cwd: str | Path) -> tuple[str, dict] | None:
        """Return (key, entry) of the longest mapped ancestor of ``cwd``.

        A mapping matches when its directory equals ``cwd`` or is an ancestor
        of it. The most specific (longest path) match wins, so nested folders
        inherit the closest mapping. All candidates lie on the single
        root→cwd chain, so the longest key string is the deepest match.
        """
        target = Path(normalize_path(cwd))
        best: tuple[str, dict] | None = None
        best_len = -1
        for key, entry in self.load().items():
            candidate = Path(key)
            if candidate == target or candidate in target.parents:
                if len(key) > best_len:
                    best = (key, entry)
                    best_len = len(key)
        return best

    def _write(self, mappings: dict[str, dict]) -> None:
        """Atomically write the mappings file (temp beside it + rename)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32":
            os.chmod(self.path.parent, 0o700)
        payload = json.dumps(
            {"schemaVersion": SCHEMA_VERSION, "mappings": mappings}, indent=2
        )
        atomic_write_text(self.path, payload)
