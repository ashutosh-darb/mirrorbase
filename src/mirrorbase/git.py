"""A bare, shallow mirror of one branch of one repository.

Each sync fetches the branch head with depth 1. Earlier heads stay in the object
store, so the diff between the last indexed commit and the new head is a tree
comparison that needs no history. The GitHub token, when there is one, is passed
to git through the environment for each command and never stored in a config
file or logged.
"""

from __future__ import annotations

import base64
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


class GitError(RuntimeError):
    pass


@dataclass(frozen=True)
class Change:
    # "A" added, "M" modified, "D" deleted, "R" renamed (old_path set), "C" copied, "T" type change.
    status: str
    path: str
    old_path: str | None = None


@dataclass(frozen=True)
class TreeEntry:
    path: str
    mode: str
    kind: str
    size: int | None


class Mirror:
    def __init__(self, directory: Path, url: str, branch: str, token: str | None = None) -> None:
        self.directory = directory
        self.url = url
        self.branch = branch
        self._token = token if url.startswith("https://") else None

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env.pop("GIT_DIR", None)
        if self._token:
            basic = base64.b64encode(f"x-access-token:{self._token}".encode()).decode()
            env["GIT_CONFIG_COUNT"] = "1"
            env["GIT_CONFIG_KEY_0"] = "http.extraHeader"
            env["GIT_CONFIG_VALUE_0"] = f"Authorization: Basic {basic}"
        return env

    def _git(self, *args: str, input: bytes | None = None, bare: bool = True, timeout: int = 900) -> bytes:
        cmd = ["git"]
        if bare:
            cmd += ["--git-dir", str(self.directory)]
        cmd += list(args)
        try:
            result = subprocess.run(cmd, input=input, capture_output=True, env=self._env(), timeout=timeout)
        except subprocess.TimeoutExpired as error:
            raise GitError(f"git {args[0]} timed out") from error
        if result.returncode != 0:
            stderr = result.stderr.decode(errors="replace").strip()
            raise GitError(f"git {args[0]} failed: {stderr[:500]}")
        return result.stdout

    def ensure(self) -> None:
        if (self.directory / "HEAD").exists():
            return
        self.directory.parent.mkdir(parents=True, exist_ok=True)
        self._git("init", "--bare", "--quiet", str(self.directory), bare=False)

    def remote_head(self) -> str:
        out = self._git("ls-remote", self.url, f"refs/heads/{self.branch}", bare=False, timeout=120)
        line = out.decode().strip()
        if not line:
            raise GitError(f"branch {self.branch} not found at the remote")
        return line.split()[0]

    def fetch(self) -> str:
        self.ensure()
        ref = f"refs/heads/{self.branch}"
        self._git("fetch", "--quiet", "--no-tags", "--depth", "1", self.url, f"+{ref}:{ref}")
        return self.head()

    def head(self) -> str:
        return self._git("rev-parse", f"refs/heads/{self.branch}").decode().strip()

    def has_commit(self, commit: str) -> bool:
        try:
            self._git("cat-file", "-e", f"{commit}^{{commit}}")
        except GitError:
            return False
        return True

    def list_files(self, commit: str) -> list[TreeEntry]:
        out = self._git("ls-tree", "-r", "-z", "--long", commit)
        return [e for e in _parse_tree(out) if e.kind == "blob" and e.mode in ("100644", "100755")]

    def list_dir(self, commit: str, path: str) -> list[TreeEntry]:
        spec = f"{commit}:{path}" if path else commit
        out = self._git("ls-tree", "-z", "--long", spec)
        prefix = f"{path.rstrip('/')}/" if path else ""
        return [TreeEntry(prefix + e.path, e.mode, e.kind, e.size) for e in _parse_tree(out)]

    def changes(self, old: str, new: str) -> list[Change]:
        out = self._git("diff", "--name-status", "-z", "-M", old, new)
        parts = out.decode(errors="surrogateescape").split("\0")
        changes: list[Change] = []
        i = 0
        while i < len(parts) and parts[i]:
            status = parts[i][0]
            if status in ("R", "C"):
                changes.append(Change(status, parts[i + 2], parts[i + 1]))
                i += 3
            else:
                changes.append(Change(status, parts[i + 1]))
                i += 2
        return changes

    def read_blobs(self, commit: str, paths: list[str]) -> dict[str, bytes]:
        """Contents of many files at a commit, in one git process."""
        if not paths:
            return {}
        request = "".join(f"{commit}:{p}\n" for p in paths).encode()
        out = self._git("cat-file", "--batch", input=request)
        blobs: dict[str, bytes] = {}
        pos = 0
        for path in paths:
            header_end = out.index(b"\n", pos)
            header = out[pos:header_end].decode(errors="replace").split()
            pos = header_end + 1
            if len(header) < 3 or header[1] == "missing":
                continue
            size = int(header[2])
            blobs[path] = out[pos : pos + size]
            pos += size + 1
        return blobs

    def read_file(self, commit: str, path: str) -> bytes | None:
        return self.read_blobs(commit, [path]).get(path)


def _parse_tree(out: bytes) -> list[TreeEntry]:
    entries: list[TreeEntry] = []
    for record in out.decode(errors="surrogateescape").split("\0"):
        if not record:
            continue
        meta, path = record.split("\t", 1)
        mode, kind, _sha, size = meta.split()
        entries.append(TreeEntry(path, mode, kind, None if size == "-" else int(size)))
    return entries
