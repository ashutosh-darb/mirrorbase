"""Settings from the environment, and the registered repositories from repos.yaml."""

from __future__ import annotations

import os
import shutil
import subprocess
from functools import cached_property
from pathlib import Path, PurePosixPath

import yaml
from pydantic import BaseModel, Field, field_validator

# Never indexed or served, whatever a repository's own patterns say.
SECRET_PATTERNS: tuple[str, ...] = (
    "**/.env",
    "**/.env.*",
    "**/*.pem",
    "**/*.key",
    "**/*.p12",
    "**/*.pfx",
    "**/*.jks",
    "**/*.keystore",
    "**/*.kdbx",
    "**/id_rsa*",
    "**/id_ed25519*",
    "**/.npmrc",
    "**/.netrc",
)

# Noise that would only crowd the results: lockfiles, build output, binaries.
DEFAULT_EXCLUDES: tuple[str, ...] = (
    "**/node_modules/**",
    "**/dist/**",
    "**/build/**",
    "**/.next/**",
    "**/coverage/**",
    "**/vendor/**",
    "**/__generated__/**",
    "**/package-lock.json",
    "**/pnpm-lock.yaml",
    "**/yarn.lock",
    "**/*.lock",
    "**/*.min.js",
    "**/*.map",
    "**/*.snap",
    "**/*.png",
    "**/*.jpg",
    "**/*.jpeg",
    "**/*.gif",
    "**/*.webp",
    "**/*.ico",
    "**/*.svg",
    "**/*.pdf",
    "**/*.zip",
    "**/*.gz",
    "**/*.jar",
    "**/*.woff",
    "**/*.woff2",
    "**/*.ttf",
    "**/*.otf",
    "**/*.mp3",
    "**/*.mp4",
    "**/*.mov",
)

# Bigger files are generated or data, not code worth reading.
MAX_FILE_BYTES = 512 * 1024


def _matches(path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    # A leading "**/" also matches at the root: "**/.env" matches ".env".
    p = PurePosixPath(path)
    for pattern in patterns:
        if p.full_match(pattern):
            return True
        if pattern.startswith("**/") and p.full_match(pattern[3:]):
            return True
    return False


def is_secret_path(path: str) -> bool:
    return _matches(path, SECRET_PATTERNS)


class RepoConfig(BaseModel):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,62}$")
    url: str
    branch: str = "main"
    include: list[str] = Field(default_factory=lambda: ["**"])
    exclude: list[str] = Field(default_factory=list)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        if not value.startswith(("https://", "file://")):
            raise ValueError("url must be https:// or file://")
        return value

    def wants(self, path: str) -> bool:
        """True when this path should be indexed."""
        if is_secret_path(path) or _matches(path, DEFAULT_EXCLUDES):
            return False
        if self.exclude and _matches(path, self.exclude):
            return False
        return _matches(path, self.include)


class RepoFile(BaseModel):
    repos: list[RepoConfig]

    @field_validator("repos")
    @classmethod
    def _unique(cls, repos: list[RepoConfig]) -> list[RepoConfig]:
        names = [r.name for r in repos]
        if len(names) != len(set(names)):
            raise ValueError("repository names must be unique")
        return repos


def load_repos(path: Path) -> list[RepoConfig]:
    with path.open() as f:
        data = yaml.safe_load(f) or {}
    return RepoFile.model_validate(data).repos


class Settings(BaseModel):
    repos_file: Path = Path("repos.yaml")
    # Mirrors and state.json: the container's /data volume.
    data_dir: Path = Path("/data")
    qdrant_url: str = "http://localhost:6333"
    # Prefix for the Qdrant collection and alias names; tests use their own.
    collection_prefix: str = ""
    sync_interval_seconds: int = 3600
    mcp_host: str = "127.0.0.1"
    mcp_port: int = 8080
    # Host headers the MCP server accepts (DNS rebinding protection).
    mcp_allowed_hosts: list[str] = Field(default_factory=lambda: ["localhost:*", "127.0.0.1:*"])
    gitleaks_bin: str = "gitleaks"
    # Self-hosted embedding model for hybrid search. Off by default: it added no accuracy
    # in testing for 2.3x the memory (docs/adr/0002-hybrid-search.md).
    dense_model: str = ""
    dense_max_tokens: int = 384
    github_token_env: str | None = None

    @classmethod
    def from_env(cls) -> Settings:
        env = os.environ
        values: dict[str, object] = {}
        if v := env.get("MIRRORBASE_REPOS_FILE"):
            values["repos_file"] = Path(v)
        if v := env.get("MIRRORBASE_DATA_DIR"):
            values["data_dir"] = Path(v)
        if v := env.get("QDRANT_URL"):
            values["qdrant_url"] = v
        if v := env.get("MIRRORBASE_COLLECTION_PREFIX"):
            values["collection_prefix"] = v
        if v := env.get("SYNC_INTERVAL_SECONDS"):
            values["sync_interval_seconds"] = int(v)
        if v := env.get("MCP_HOST"):
            values["mcp_host"] = v
        if v := env.get("MCP_PORT"):
            values["mcp_port"] = int(v)
        if v := env.get("MCP_ALLOWED_HOSTS"):
            values["mcp_allowed_hosts"] = [h.strip() for h in v.split(",") if h.strip()]
        if v := env.get("GITLEAKS_BIN"):
            values["gitleaks_bin"] = v
        if "MIRRORBASE_DENSE_MODEL" in env:
            values["dense_model"] = env["MIRRORBASE_DENSE_MODEL"].strip()
        if v := env.get("MIRRORBASE_DENSE_MAX_TOKENS"):
            values["dense_max_tokens"] = int(v)
        values["github_token_env"] = env.get("GITHUB_TOKEN") or None
        return cls.model_validate(values)

    @cached_property
    def github_token(self) -> str | None:
        """GITHUB_TOKEN, or the gh CLI's token on a laptop. Never logged."""
        if self.github_token_env:
            return self.github_token_env
        if shutil.which("gh") is None:
            return None
        try:
            out = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10, check=True)
        except (subprocess.SubprocessError, OSError):
            return None
        return out.stdout.strip() or None

    def repos(self) -> list[RepoConfig]:
        return load_repos(self.repos_file)
