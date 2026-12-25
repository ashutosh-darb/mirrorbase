from collections.abc import Callable
from pathlib import Path

from mirrorbase.git import Mirror


def test_mirror_fetches_lists_diffs_and_reads(tmp_path: Path, source_repo: Callable[..., Path]) -> None:
    source = source_repo({"a.ts": "export const a = 1\n", "lib/b.ts": "export const b = 2\n"}, "one")
    mirror = Mirror(tmp_path / "mirror.git", f"file://{source}", "main")
    mirror.ensure()

    first = mirror.remote_head()
    assert mirror.fetch() == first
    assert sorted(e.path for e in mirror.list_files(first)) == ["a.ts", "lib/b.ts"]
    assert mirror.read_blobs(first, ["a.ts", "lib/b.ts", "missing.ts"]) == {
        "a.ts": b"export const a = 1\n",
        "lib/b.ts": b"export const b = 2\n",
    }

    source_repo({"a.ts": "export const a = 10\n", "lib/b.ts": None, "c.ts": "export const c = 3\n"}, "two")
    second = mirror.fetch()
    assert second != first
    changes = {(c.status, c.path) for c in mirror.changes(first, second)}
    assert changes == {("M", "a.ts"), ("D", "lib/b.ts"), ("A", "c.ts")}
    assert mirror.has_commit(first)
    assert [e.path for e in mirror.list_dir(second, "")] == ["a.ts", "c.ts"]


def test_renames_are_reported_with_the_old_path(tmp_path: Path, source_repo: Callable[..., Path]) -> None:
    body = "".join(f"export const v{i} = {i}\n" for i in range(20))
    source = source_repo({"old.ts": body}, "one")
    mirror = Mirror(tmp_path / "mirror.git", f"file://{source}", "main")
    first = mirror.fetch()
    source_repo({"old.ts": None, "new.ts": body}, "rename")
    second = mirror.fetch()
    [change] = mirror.changes(first, second)
    assert (change.status, change.path, change.old_path) == ("R", "new.ts", "old.ts")
