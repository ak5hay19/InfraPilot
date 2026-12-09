"""Infracost wrapper: monthly cost of a plan.json. Never raises on infracost problems.

status: "ok" (monthly_usd is set), "skipped" (infracost is missing or has no API key, so
the cap is simply not checked), "error" (infracost ran and failed; `message` says why).
Prices come from Infracost's pricing data, never from the model.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

TIMEOUT_S = 120
_NO_KEY_HINTS = ("infracost_api_key", "api key", "infracost auth login", "not authenticated")


@dataclass(frozen=True)
class CostResult:
    status: str  # ok | skipped | error
    monthly_usd: float | None = None
    message: str = ""

    def to_dict(self) -> dict:
        return {"status": self.status, "monthly_usd": self.monthly_usd, "message": self.message}


def infracost_binary() -> str | None:
    return shutil.which("infracost")


def _no_key(text: str) -> bool:
    lowered = text.lower()
    return any(hint in lowered for hint in _NO_KEY_HINTS)


def parse_infracost_json(text: str) -> float:
    """The total monthly cost from `infracost breakdown --format json`. Raises ValueError."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("infracost output is not a JSON object")
    total = data.get("totalMonthlyCost")
    if total is None:
        # Older/newer layouts keep the total per project; add them up.
        projects = data.get("projects") or []
        costs = [
            (p.get("breakdown") or {}).get("totalMonthlyCost")
            for p in projects
            if isinstance(p, dict)
        ]
        costs = [c for c in costs if c is not None]
        if not costs:
            raise ValueError("no totalMonthlyCost in infracost output")
        return round(sum(float(c) for c in costs), 4)
    return round(float(total), 4)


def cost_result_from_output(returncode: int, stdout: str, stderr: str) -> CostResult:
    if returncode != 0:
        combined = f"{stderr}\n{stdout}"
        if _no_key(combined):
            return CostResult(status="skipped", message="infracost has no API key (not authenticated)")
        return CostResult(
            status="error", message=f"infracost exited with code {returncode}: {combined.strip()[-300:]}"
        )
    try:
        return CostResult(status="ok", monthly_usd=parse_infracost_json(stdout))
    except (ValueError, TypeError) as exc:
        if _no_key(f"{stderr}\n{stdout}"):
            return CostResult(status="skipped", message="infracost has no API key (not authenticated)")
        return CostResult(status="error", message=f"unreadable infracost output: {exc}")


def run_infracost(plan_json_path: Path) -> CostResult:
    binary = infracost_binary()
    if binary is None:
        return CostResult(status="skipped", message="infracost is not installed (not on PATH)")
    env = dict(os.environ)
    env["INFRACOST_SKIP_UPDATE_CHECK"] = "true"
    try:
        proc = subprocess.run(
            [binary, "breakdown", "--path", str(plan_json_path), "--format", "json", "--no-color"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return CostResult(status="error", message=f"infracost timed out after {TIMEOUT_S}s")
    except Exception as exc:
        return CostResult(status="error", message=f"infracost could not run: {exc!r}")
    return cost_result_from_output(proc.returncode, proc.stdout, proc.stderr)
