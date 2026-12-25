import secrets
import shutil
import string

import pytest

from mirrorbase import secret_scan
from mirrorbase.config import RepoConfig, is_secret_path


def test_secret_paths() -> None:
    assert is_secret_path(".env")
    assert is_secret_path("apps/web/.env.production")
    assert is_secret_path("keys/server.pem")
    assert not is_secret_path("src/env.ts")


def test_repo_wants() -> None:
    repo = RepoConfig(name="r", url="file:///tmp/r", exclude=["**/migrations/**"])
    assert repo.wants("lib/issue.ts")
    assert not repo.wants("node_modules/x/index.js")
    assert not repo.wants("package-lock.json")
    assert not repo.wants("prisma/migrations/2026/migration.sql")
    assert not repo.wants("assets/logo.png")
    assert not repo.wants(".env")


def test_repo_names_are_checked() -> None:
    with pytest.raises(ValueError):
        RepoConfig(name="../evil", url="file:///tmp/r")
    with pytest.raises(ValueError):
        RepoConfig(name="ok", url="ssh://host/repo")


def fake_github_token() -> str:
    alphabet = string.ascii_letters + string.digits
    return "ghp_" + "".join(secrets.choice(alphabet) for _ in range(36))


@pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks is not installed")
def test_gitleaks_finds_a_token_and_redacts_its_line() -> None:
    text = f"const a = 1\nconst token = '{fake_github_token()}'\nconst b = 2\n"
    findings = secret_scan.scan({"src/config.ts": text})
    assert [(f.path, f.start_line) for f in findings] == [("src/config.ts", 2)]
    redacted = secret_scan.redact_lines(text, findings)
    assert "ghp_" not in redacted
    assert "const a = 1" in redacted


def test_scan_refuses_unsafe_paths() -> None:
    if shutil.which("gitleaks") is None:
        pytest.skip("gitleaks is not installed")
    with pytest.raises(ValueError):
        secret_scan.scan({"../outside.ts": "x"})
