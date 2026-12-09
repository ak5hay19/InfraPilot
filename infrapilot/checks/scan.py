"""Trivy misconfiguration scan of a run's tf/ folder. Never raises on trivy problems.

status: "ok" (scan ran), "skipped" (trivy is not installed), "error" (trivy failed or
printed something unreadable; `message` says why). Only findings with a blocking severity
whose ID is not in the policy's ignore list end up in `blocking`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY_PATH = REPO_ROOT / "config" / "scan_policy.yaml"
TIMEOUT_S = 120


class Finding(NamedTuple):
    id: str
    severity: str
    title: str
    resource: str
    file: str
    line: int | None
    message: str = ""


@dataclass(frozen=True)
class ScanPolicy:
    block_severities: frozenset[str] = frozenset({"HIGH", "CRITICAL"})
    ignore: dict[str, str] = field(default_factory=dict)  # id -> reason


@dataclass(frozen=True)
class ScanResult:
    status: str  # ok | skipped | error
    findings: list[Finding] = field(default_factory=list)  # every failed check
    blocking: list[Finding] = field(default_factory=list)
    ignored: list[Finding] = field(default_factory=list)  # blocking severity but ignored by policy
    message: str = ""

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "message": self.message,
            "findings": [f._asdict() for f in self.findings],
            "blocking": [f._asdict() for f in self.blocking],
            "ignored": [f._asdict() for f in self.ignored],
        }


def load_scan_policy(path: Path | None = None) -> ScanPolicy:
    path = Path(path) if path is not None else DEFAULT_POLICY_PATH
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    ignore = {}
    for entry in data.get("ignore") or []:
        if not isinstance(entry, dict) or not entry.get("id") or not entry.get("reason"):
            raise ValueError(f"{path}: every ignore entry needs an id and a reason")
        ignore[str(entry["id"])] = str(entry["reason"])
    return ScanPolicy(
        block_severities=frozenset(str(s).upper() for s in data.get("block_severities", ("HIGH", "CRITICAL"))),
        ignore=ignore,
    )


def _short(title: str, limit: int = 100) -> str:
    """Some Trivy titles are paragraphs (e.g. AWS-0178); keep reports and feedback readable."""
    title = " ".join(title.split())
    return title if len(title) <= limit else title[: limit - 3] + "..."


def parse_trivy_json(text: str) -> list[Finding]:
    """Failed misconfiguration checks from `trivy config --format json`, deduplicated.

    Raises ValueError if the text is not a trivy report.
    """
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("trivy output is not a JSON object")
    findings: list[Finding] = []
    seen: set[tuple] = set()
    for result in data.get("Results") or []:
        if not isinstance(result, dict):
            continue
        target = str(result.get("Target") or "")
        for m in result.get("Misconfigurations") or []:
            if not isinstance(m, dict) or m.get("Status", "FAIL") != "FAIL":
                continue
            cause = m.get("CauseMetadata") or {}
            line = cause.get("StartLine")
            finding = Finding(
                id=str(m.get("ID") or m.get("AVDID") or "unknown"),
                severity=str(m.get("Severity") or "UNKNOWN").upper(),
                title=_short(str(m.get("Title") or "")),
                resource=str(cause.get("Resource") or ""),
                file=target,
                line=line if isinstance(line, int) and line > 0 else None,
                message=str(m.get("Message") or ""),
            )
            key = (finding.id, finding.resource, finding.file, finding.line)
            if key not in seen:
                seen.add(key)
                findings.append(finding)
    return findings


def classify(findings: list[Finding], policy: ScanPolicy) -> tuple[list[Finding], list[Finding]]:
    """(blocking, ignored) among the findings with a blocking severity."""
    blocking, ignored = [], []
    for f in findings:
        if f.severity not in policy.block_severities:
            continue
        (ignored if f.id in policy.ignore else blocking).append(f)
    return blocking, ignored


def trivy_binary() -> str | None:
    return shutil.which("trivy")


def run_trivy(tf_dir: Path, policy: ScanPolicy | None = None) -> ScanResult:
    binary = trivy_binary()
    if binary is None:
        return ScanResult(status="skipped", message="trivy is not installed (not on PATH)")
    try:
        if policy is None:
            policy = load_scan_policy()
        proc = subprocess.run(
            [binary, "config", "--format", "json", "--quiet", str(tf_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return ScanResult(status="error", message=f"trivy timed out after {TIMEOUT_S}s")
    except Exception as exc:  # never let a scanner problem break a run
        return ScanResult(status="error", message=f"trivy could not run: {exc!r}")
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-300:]
        return ScanResult(status="error", message=f"trivy exited with code {proc.returncode}: {tail}")
    return scan_result_from_json(proc.stdout, policy)


def scan_result_from_json(text: str, policy: ScanPolicy) -> ScanResult:
    try:
        findings = parse_trivy_json(text)
    except ValueError as exc:
        return ScanResult(status="error", message=f"unreadable trivy output: {exc}")
    blocking, ignored = classify(findings, policy)
    return ScanResult(status="ok", findings=findings, blocking=blocking, ignored=ignored)
