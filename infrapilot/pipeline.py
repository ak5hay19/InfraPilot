"""The generate pipeline: request -> model -> parse -> init -> validate -> plan -> gates.

One attempt (`run_attempt`) stops at the first failure and lives in runs/<id>/attempts/<n>/.
After a successful plan the gates run: Trivy scan, Infracost estimate and the plan guard.
`run_generate` runs attempts through the retry loop (infrapilot/loop), keeps the best one
and copies its files to the run's top level. Every run, however it ends, gets a meta.json
and has its provider copies (attempts/*/tf/.terraform) deleted.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from infrapilot.backends import BackendError, ModelBackend, get_backend
from infrapilot.checks.cost import CostResult, run_infracost
from infrapilot.checks.guard import GuardConfig, GuardResult, check_plan, load_guard_config
from infrapilot.checks.review import ReviewResult, review_plan
from infrapilot.checks.scan import ScanPolicy, ScanResult, load_scan_policy, run_trivy
from infrapilot.generator.parser import ParseError, parse_reply
from infrapilot.loop.feedback import count_problems
from infrapilot.loop.loop import pick_best, run_attempts
from infrapilot.report import build_report, write_report
from infrapilot.runner.terraform import (
    cleanup_providers,
    terraform_init,
    terraform_plan,
    terraform_validate,
)
from infrapilot.runner.workspace import init_run_dir, write_tf_files

CATEGORIES = (
    "ok",
    "backend_error",
    "truncated",
    "parse_error",
    "provider_block_written",
    "init_error",
    "validate_error",
    "plan_error",
    "guard_blocked",
    "scan_blocked",
    "internal_error",
)

# What each category proves about the attempt (each step needs the one before it).
UNPARSED = frozenset({"truncated", "parse_error", "provider_block_written"})
VALIDATE_OK_CATEGORIES = frozenset({"plan_error", "ok", "guard_blocked", "scan_blocked"})
PLAN_OK_CATEGORIES = frozenset({"ok", "guard_blocked", "scan_blocked"})

REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class RunResult:
    run_dir: Path
    category: str
    meta: dict


@dataclass
class AttemptResult:
    """Everything one attempt produced. `meta` holds the per-attempt record."""

    n: int
    dir: Path
    category: str
    category_detail: str | None
    reply_text: str | None = None
    meta: dict = field(default_factory=dict)
    plan_log: str = ""
    guard: GuardResult | None = None
    scan: ScanResult | None = None
    cost: CostResult | None = None

    @property
    def parsed(self) -> bool:
        return self.category not in UNPARSED and self.category not in ("backend_error", "internal_error")

    @property
    def validate_ok(self) -> bool:
        return self.category in VALIDATE_OK_CATEGORIES

    @property
    def plan_ok(self) -> bool:
        return self.category in PLAN_OK_CATEGORIES

    @property
    def gates_ok(self) -> bool:
        return self.category == "ok"

    @property
    def validate_diagnostics(self) -> list[dict]:
        return self.meta.get("validate_diagnostics", [])

    @property
    def guard_violations(self) -> list[dict]:
        if self.guard is None:
            return []
        return [v._asdict() for v in self.guard.violations]

    @property
    def scan_blocking(self) -> list[dict]:
        return [f._asdict() for f in self.scan.blocking] if self.scan is not None else []

    @property
    def problem_count(self) -> int:
        if self.category == "ok":
            return 0
        return count_problems(self) or 1

    @property
    def blocked_by(self) -> str | None:
        """What stopped this attempt, short: a category, or guard:<rules> / scan:<ids>."""
        if self.category == "ok":
            return None
        if self.category in ("guard_blocked", "scan_blocked"):
            parts = []
            if self.guard is not None and self.guard.violations:
                parts.append("guard:" + ",".join(sorted({v.rule for v in self.guard.violations})))
            if self.scan is not None and self.scan.blocking:
                parts.append("scan:" + ",".join(sorted({f.id for f in self.scan.blocking})))
            return ";".join(parts) or self.category
        return self.category


def _git_commit() -> str | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
    except Exception:
        return None
    commit = proc.stdout.strip()
    return commit if proc.returncode == 0 and commit else None


def _git_dirty() -> bool | None:
    """True if the working tree has uncommitted or untracked (non-ignored) changes.

    eval/results is excluded: result files don't change behaviour, and without the
    exclusion a second eval pass would be refused after the first one wrote results.
    """
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--", ".", ":(exclude)eval/results"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


def _write_text(path: Path, text: str) -> None:
    # newline="" keeps the text byte-for-byte (no \n -> \r\n translation on Windows).
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def _write_json(path: Path, data) -> None:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def _initial_meta(
    run_dir: Path, request: str, backend_name: str, max_attempts: int = 1, gates: bool = True
) -> dict:
    return {
        "run_id": run_dir.name,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "request": request,
        "backend": backend_name,
        "model": None,
        "git_commit": _git_commit(),
        "git_dirty": _git_dirty(),
        "system_prompt_sha256": None,
        "tokens_in": None,
        "tokens_out": None,
        "latency_s": None,
        "cost_usd": None,
        "stop_reason": None,
        "parse_warnings": [],
        "files": [],
        "steps": {},
        "validate_diagnostics": [],
        "validate_clean": False,
        "plan_ran": False,
        "category": None,
        "category_detail": None,
        "total_duration_s": None,
        "max_attempts": max_attempts,
        "gates": gates,
        "attempt_count": 0,
        "best_attempt": None,
        "plan_ok": False,
        "attempts": [],
        "review": None,
    }




def _plan_failure_detail(plan) -> str:
    if not plan.plan_step.ok:
        step = plan.plan_step
    elif plan.show_step is not None and not plan.show_step.ok:
        step = plan.show_step
    else:
        return "terraform show produced unparseable JSON (see show.log)"
    if step.timed_out:
        return f"terraform {step.name} timed out (see {step.name}.log)"
    return f"terraform {step.name} failed with exit code {step.exit_code} (see {step.name}.log)"


def _new_attempt_meta() -> dict:
    return {
        "model": None,
        "tokens_in": None,
        "tokens_out": None,
        "latency_s": None,
        "cost_usd": None,
        "stop_reason": None,
        "parse_warnings": [],
        "files": [],
        "steps": {},
        "validate_diagnostics": [],
        "validate_clean": False,
        "plan_ran": False,
        "duration_s": None,
    }


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _run_gates(
    result: AttemptResult,
    attempt_dir: Path,
    guard_cfg: GuardConfig | None,
    scan_policy: ScanPolicy | None,
) -> tuple[str, str | None]:
    """Scan, cost and guard on a successful plan. Blocking: guard violations, scan findings."""
    scan = run_trivy(attempt_dir / "tf", scan_policy)
    cost = run_infracost(attempt_dir / "plan.json")
    plan_data = json.loads((attempt_dir / "plan.json").read_text(encoding="utf-8"))
    guard = check_plan(plan_data, cost.monthly_usd if cost.status == "ok" else None, guard_cfg)
    result.scan, result.cost, result.guard = scan, cost, guard
    _write_json(attempt_dir / "scan.json", scan.to_dict())
    _write_json(attempt_dir / "cost.json", cost.to_dict())
    _write_json(
        attempt_dir / "guard.json",
        {
            "ok": guard.ok,
            "violations": [v._asdict() for v in guard.violations],
            "notes": guard.notes,
        },
    )
    if guard.violations:
        first = guard.violations[0]
        return "guard_blocked", (
            f"{len(guard.violations)} guard violation(s); first: [{first.rule}] {first.address}: {first.message}"
        )
    if scan.blocking:
        first = scan.blocking[0]
        return "scan_blocked", (
            f"{len(scan.blocking)} blocking scan finding(s); first: {first.id} {first.title} ({first.resource})"
        )
    return "ok", None


def _execute_attempt(
    result: AttemptResult,
    messages: list[dict[str, str]],
    backend: ModelBackend,
    do_plan: bool,
    gates: bool,
    guard_cfg: GuardConfig | None,
    scan_policy: ScanPolicy | None,
) -> tuple[str, str | None]:
    """Run the steps, filling result.meta as it goes. Returns (category, category_detail)."""
    attempt_dir, meta = result.dir, result.meta
    try:
        response = backend.generate(messages)
    except BackendError as exc:
        return "backend_error", str(exc)

    meta.update(
        model=response.model,
        tokens_in=response.tokens_in,
        tokens_out=response.tokens_out,
        latency_s=response.latency_s,
        cost_usd=response.cost_usd,
        stop_reason=response.stop_reason,
    )
    result.reply_text = response.text
    _write_text(attempt_dir / "reply.md", response.text)
    if response.truncated:
        return "truncated", (
            f"model reply was cut off (stop_reason=length, {response.tokens_out} tokens out)"
        )

    try:
        parsed = parse_reply(response.text)
    except ParseError as exc:
        return exc.category, exc.message
    meta["parse_warnings"] = list(parsed.warnings)
    meta["files"] = list(parsed.files)

    write_tf_files(attempt_dir, parsed.files)

    init = terraform_init(attempt_dir)
    meta["steps"]["init"] = {
        "ok": init.ok,
        "exit_code": init.exit_code,
        "duration_s": round(init.duration_s, 3),
    }
    if not init.ok:
        how = "timed out" if init.timed_out else f"failed with exit code {init.exit_code}"
        return "init_error", f"terraform init {how} (see init.log)"

    validate = terraform_validate(attempt_dir)
    meta["steps"]["validate"] = {
        "valid": validate.valid,
        "error_count": validate.error_count,
        "warning_count": validate.warning_count,
        "duration_s": round(validate.step.duration_s, 3),
    }
    meta["validate_diagnostics"] = [
        {
            "severity": d["severity"],
            "summary": d["summary"],
            "detail": (d["detail"] or "")[:500],
            "filename": d["filename"],
            "line": d["line"],
        }
        for d in validate.diagnostics
    ]
    meta["validate_clean"] = (
        validate.valid and validate.error_count == 0 and validate.warning_count == 0
    )
    if not validate.valid:
        errors = [d for d in validate.diagnostics if d["severity"] == "error"]
        first = errors[0]["summary"] if errors else "validate reported the config invalid"
        return "validate_error", f"terraform validate found {validate.error_count} error(s): {first}"

    if do_plan:
        meta["plan_ran"] = True
        plan = terraform_plan(attempt_dir)
        meta["steps"]["plan"] = {
            "ok": plan.ok,
            "duration_s": round(
                plan.plan_step.duration_s
                + (plan.show_step.duration_s if plan.show_step is not None else 0.0),
                3,
            ),
            "resource_changes": [
                [rc["address"], rc["mode"], list(rc["actions"])] for rc in plan.resource_changes
            ],
        }
        # `show` is done: the provider copies are not needed, and the scanner should not read them.
        cleanup_providers(attempt_dir)
        if not plan.ok:
            result.plan_log = _read_text(attempt_dir / "plan.log")
            return "plan_error", _plan_failure_detail(plan)
        if gates:
            return _run_gates(result, attempt_dir, guard_cfg, scan_policy)

    return "ok", None


def run_attempt(
    n: int,
    attempt_dir: Path,
    messages: list[dict[str, str]],
    backend: ModelBackend,
    do_plan: bool = True,
    gates: bool = True,
    guard_cfg: GuardConfig | None = None,
    scan_policy: ScanPolicy | None = None,
) -> AttemptResult:
    """One attempt in <attempt_dir>. Exceptions propagate (the run records internal_error)."""
    started = time.monotonic()
    result = AttemptResult(n=n, dir=attempt_dir, category="internal_error", category_detail=None,
                           meta=_new_attempt_meta())
    try:
        result.category, result.category_detail = _execute_attempt(
            result, messages, backend, do_plan, gates, guard_cfg, scan_policy
        )
    finally:
        if (attempt_dir / "tf").exists():
            cleanup_providers(attempt_dir)
    result.meta["duration_s"] = round(time.monotonic() - started, 3)
    if result.category != "backend_error":
        _write_json(attempt_dir / "attempt.json", attempt_record(result))
    return result


def attempt_record(a: AttemptResult) -> dict:
    """The attempt as stored in meta.json["attempts"] and attempts/<n>/attempt.json."""
    return {
        "n": a.n,
        "dir": f"attempts/{a.n}",
        "category": a.category,
        "category_detail": a.category_detail,
        "blocked_by": a.blocked_by,
        "problem_count": a.problem_count,
        "plan_ok": a.plan_ok and bool(a.meta.get("plan_ran")),
        "gates_ok": a.gates_ok,
        "scan": None if a.scan is None else {
            "status": a.scan.status,
            "findings": len(a.scan.findings),
            "blocking": len(a.scan.blocking),
        },
        "guard": None if a.guard is None else {
            "ok": a.guard.ok,
            "violations": len(a.guard.violations),
            "notes": len(a.guard.notes),
        },
        "cost": None if a.cost is None else {"status": a.cost.status, "monthly_usd": a.cost.monthly_usd},
        **{k: a.meta.get(k) for k in (
            "model", "tokens_in", "tokens_out", "latency_s", "cost_usd", "stop_reason",
            "parse_warnings", "files", "steps", "validate_clean", "plan_ran", "duration_s",
        )},
    }


def _total(attempts: list[AttemptResult], key: str):
    values = [a.meta.get(key) for a in attempts if a.meta.get(key) is not None]
    return sum(values) if values else None


def _fill_meta(meta: dict, attempts: list[AttemptResult], best: AttemptResult | None) -> None:
    meta["attempt_count"] = len(attempts)
    meta["attempts"] = [attempt_record(a) for a in attempts]
    meta["best_attempt"] = best.n if best is not None else None
    meta["tokens_in"] = _total(attempts, "tokens_in")
    meta["tokens_out"] = _total(attempts, "tokens_out")
    latency = _total(attempts, "latency_s")
    meta["latency_s"] = None if latency is None else round(latency, 3)
    meta["cost_usd"] = _total(attempts, "cost_usd")
    meta["model"] = next((a.meta["model"] for a in attempts if a.meta.get("model")), None)
    if best is not None:
        for key in ("stop_reason", "parse_warnings", "files", "steps", "validate_diagnostics",
                    "validate_clean", "plan_ran"):
            meta[key] = best.meta[key]
        meta["plan_ok"] = best.plan_ok and bool(best.meta["plan_ran"])


def _copy_best_to_top(run_dir: Path, best: AttemptResult | None) -> None:
    """Copy the best attempt's reply, Terraform files and plan.json to the run's top level."""
    if best is None:
        return
    sources = [best.dir / "reply.md", best.dir / "plan.json"]
    sources += [best.dir / "tf" / name for name in ("main.tf", "outputs.tf")]
    for src in sources:
        if src.is_file():
            shutil.copyfile(src, run_dir / src.name)


def _run_review(request: str, best: AttemptResult | None, backend: ModelBackend) -> dict | None:
    """The match review of the best attempt's plan (report only). None if there is no plan."""
    if best is None or not best.plan_ok or not best.meta.get("plan_ran"):
        return None
    try:
        plan_data = json.loads((best.dir / "plan.json").read_text(encoding="utf-8"))
        result = review_plan(request, plan_data, backend)
    except Exception as exc:  # the review must never break a run
        result = ReviewResult(status="error", error=f"review failed: {exc!r}")
    return result.to_dict()


def _cleanup_all_providers(run_dir: Path) -> None:
    for tf_dir in sorted((run_dir / "attempts").glob("*")):
        if (tf_dir / "tf").exists():
            cleanup_providers(tf_dir)


def run_generate(
    request: str,
    backend_name: str,
    do_plan: bool = True,
    runs_dir: Path | None = None,
    backend: ModelBackend | None = None,
    max_attempts: int = 1,
    gates: bool = True,
) -> RunResult:
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    started = time.monotonic()
    if backend is None:
        # Before the run folder exists: an unknown backend leaves no folder behind.
        backend = get_backend(backend_name)
    run_dir = init_run_dir(runs_dir=runs_dir)
    meta = _initial_meta(run_dir, request, backend_name, max_attempts, gates)

    category, detail = "internal_error", None
    error: BaseException | None = None
    attempts: list[AttemptResult] = []
    try:
        _write_text(run_dir / "request.txt", request)
        guard_cfg = load_guard_config() if gates and do_plan else None
        scan_policy = load_scan_policy() if gates and do_plan else None

        def attempt_fn(n: int, attempt_dir: Path, messages: list) -> AttemptResult:
            if n == 1:
                meta["system_prompt_sha256"] = hashlib.sha256(
                    messages[0]["content"].encode("utf-8")
                ).hexdigest()
            return run_attempt(n, attempt_dir, messages, backend, do_plan, gates, guard_cfg, scan_policy)

        backend_failure = run_attempts(run_dir, request, max_attempts, attempt_fn, attempts)
        best = pick_best(attempts)
        if backend_failure is not None:
            category, detail = "backend_error", backend_failure
        elif best is not None:
            category, detail = best.category, best.category_detail
        _copy_best_to_top(run_dir, best)
        if backend_failure is None:
            meta["review"] = _run_review(request, best, backend)
    except BaseException as exc:
        category, detail, error = "internal_error", repr(exc), exc
        exc.add_note(f"run dir: {run_dir}")
    finally:
        try:
            _cleanup_all_providers(run_dir)
        except Exception as exc:
            if error is None:
                category, detail, error = "internal_error", repr(exc), exc
                exc.add_note(f"run dir: {run_dir}")
        _fill_meta(meta, attempts, pick_best(attempts))
        meta["category"] = category
        meta["category_detail"] = detail
        meta["total_duration_s"] = round(time.monotonic() - started, 3)
        _write_json(run_dir / "meta.json", meta)
        try:
            write_report(run_dir, build_report(run_dir, meta, attempts, pick_best(attempts)))
        except Exception as exc:  # a report problem must not hide the run's own result or error
            if error is None:
                meta["report_error"] = repr(exc)
                _write_json(run_dir / "meta.json", meta)

    if error is not None:
        raise error
    return RunResult(run_dir=run_dir, category=category, meta=meta)
