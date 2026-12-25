"""Secret scanning with gitleaks before anything is stored or served.

Findings are reported by path, lines and rule only; the matched text is never
read back (gitleaks runs with --redact) or logged.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

log = logging.getLogger(__name__)

# Files per gitleaks run, so a full index never writes the whole repository at once.
BATCH = 2000


class SecretScanError(RuntimeError):
    pass


@dataclass(frozen=True)
class Finding:
    path: str
    start_line: int
    end_line: int
    rule: str


def _safe_relative(path: str) -> PurePosixPath:
    p = PurePosixPath(path)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError(f"unsafe path: {path}")
    return p


def scan(files: dict[str, str], gitleaks_bin: str = "gitleaks") -> list[Finding]:
    """Scans file contents (path -> text) and returns the findings."""
    if not files:
        return []
    if shutil.which(gitleaks_bin) is None:
        raise SecretScanError(
            f"gitleaks not found ({gitleaks_bin}); install it (brew install gitleaks) or set GITLEAKS_BIN"
        )
    findings: list[Finding] = []
    items = list(files.items())
    for i in range(0, len(items), BATCH):
        findings.extend(_scan_batch(dict(items[i : i + BATCH]), gitleaks_bin))
    return findings


def _scan_batch(files: dict[str, str], gitleaks_bin: str) -> list[Finding]:
    with tempfile.TemporaryDirectory(prefix="mirrorbase-scan-") as tmp:
        root = Path(tmp) / "src"
        for path, text in files.items():
            target = root / _safe_relative(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        report = Path(tmp) / "report.json"
        result = subprocess.run(
            [
                gitleaks_bin,
                "dir",
                str(root),
                "--report-format",
                "json",
                "--report-path",
                str(report),
                "--redact",
                "--no-banner",
                "--exit-code",
                "0",
                "--log-level",
                "error",
            ],
            capture_output=True,
            text=True,
            timeout=600,
        )
        if result.returncode != 0:
            raise SecretScanError(f"gitleaks failed ({result.returncode}): {result.stderr.strip()[:500]}")
        raw = json.loads(report.read_text() or "[]") if report.exists() else []
    findings: list[Finding] = []
    for item in raw:
        file = str(item.get("File", ""))
        rel = Path(file).relative_to(root) if file.startswith(str(root)) else Path(file)
        findings.append(
            Finding(
                path=PurePosixPath(*rel.parts).as_posix(),
                start_line=int(item.get("StartLine", 0)),
                end_line=int(item.get("EndLine", item.get("StartLine", 0))),
                rule=str(item.get("RuleID", "unknown")),
            )
        )
    return findings


def redact_lines(text: str, findings: list[Finding], first_line: int = 1) -> str:
    """Replaces lines with a finding; `first_line` is the line number of text's first line."""
    flagged = {n for f in findings for n in range(f.start_line, f.end_line + 1)}
    if not flagged:
        return text
    out = []
    for offset, line in enumerate(text.split("\n")):
        out.append("[redacted: possible secret]" if first_line + offset in flagged else line)
    return "\n".join(out)
