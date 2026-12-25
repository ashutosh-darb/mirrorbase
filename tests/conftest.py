import os
import subprocess
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from mirrorbase.config import Settings
from mirrorbase.indexer import Indexer
from mirrorbase.state import StateFile
from mirrorbase.store import Store


def git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env).stdout


@pytest.fixture
def source_repo(tmp_path: Path) -> Callable[[dict[str, str | None], str], Path]:
    """A local git repository; call it with {path: text or None to delete} and a message to commit."""
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")

    def commit(files: dict[str, str | None], message: str = "change") -> Path:
        for rel, text in files.items():
            target = repo / rel
            if text is None:
                git(repo, "rm", "-q", rel)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
            git(repo, "add", rel)
        git(repo, "commit", "-q", "-m", message)
        return repo

    return commit


@pytest.fixture
def qdrant_url() -> str:
    url = os.environ.get("QDRANT_URL")
    if not url:
        pytest.fail(
            "QDRANT_URL is not set. Start Qdrant (docker compose up -d qdrant) and set "
            "QDRANT_URL=http://localhost:6333, or deselect these tests with -m 'not qdrant'."
        )
    return url


@pytest.fixture
def indexer_for(tmp_path: Path, qdrant_url: str) -> Iterator[Callable[[Path], Indexer]]:
    stores: list[Store] = []

    def make(source: Path) -> Indexer:
        repos_file = tmp_path / "repos.yaml"
        repos_file.write_text(f"repos:\n  - name: demo\n    url: file://{source}\n    branch: main\n")
        prefix = f"test_{uuid.uuid4().hex[:8]}_"
        settings = Settings(
            repos_file=repos_file,
            data_dir=tmp_path / "data",
            qdrant_url=qdrant_url,
            collection_prefix=prefix,
        )
        store = Store(qdrant_url, prefix)
        stores.append(store)
        return Indexer(settings, store, StateFile(settings.data_dir / "state.json"))

    yield make
    for store in stores:
        store.drop()
