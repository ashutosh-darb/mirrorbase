"""What has been indexed per repository: a small JSON file next to the mirrors."""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel


class RepoState(BaseModel):
    commit: str | None = None
    # When the index last moved to a new commit, and when the remote was last checked.
    synced_at: str | None = None
    checked_at: str | None = None
    files: int = 0
    chunks: int = 0
    average_length: float = 100.0
    error: str | None = None


def now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


class StateFile:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> dict[str, RepoState]:
        if not self.path.exists():
            return {}
        raw = json.loads(self.path.read_text() or "{}")
        return {name: RepoState.model_validate(v) for name, v in raw.items()}

    def get(self, repo: str) -> RepoState:
        with self._lock:
            return self._load().get(repo, RepoState())

    def all(self) -> dict[str, RepoState]:
        with self._lock:
            return self._load()

    def put(self, repo: str, state: RepoState) -> None:
        with self._lock:
            data = self._load()
            data[repo] = state
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({k: v.model_dump() for k, v in data.items()}, indent=2))
            os.replace(tmp, self.path)

    def remove(self, repo: str) -> None:
        with self._lock:
            data = self._load()
            if data.pop(repo, None) is not None:
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps({k: v.model_dump() for k, v in data.items()}, indent=2))
                os.replace(tmp, self.path)
