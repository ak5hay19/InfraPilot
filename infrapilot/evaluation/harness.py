"""The eval harness: run every prompt through the pipeline and record the results.

Design decisions live in docs/eval_set.md (decisions 9-13). One call to run_eval is
one pass. It writes eval/results/<stamp>-<backend>-<sha>[-dirty][-partial]/ holding
results.jsonl (one row per prompt, appended as it goes) and summary.json.
"""

from __future__ import annotations

import hashlib
import json
import statistics
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from infrapilot.backends import get_backend
from infrapilot.evaluation.prompts import DEFAULT_PROMPTS_PATH, DIFFICULTIES, EvalPrompt
from infrapilot.evaluation.scoring import score_run_dir
from infrapilot.pipeline import RunResult, _git_commit, _git_dirty, _write_json, run_generate

DEFAULT_RESULTS_ROOT = Path("eval/results")

# What each category proves, as a ladder: each step needs the one before it.
# guard_blocked and scan_blocked are plan-valid runs that a gate stopped (Phase 4), so
# "plan-valid" keeps the meaning it had in the Phase 3 baseline.
PARSE_OK = frozenset({"init_error", "validate_error", "plan_error", "ok", "guard_blocked", "scan_blocked"})
VALIDATE_OK = frozenset({"plan_error", "ok", "guard_blocked", "scan_blocked"})
PLAN_OK = frozenset({"ok", "guard_blocked", "scan_blocked"})
# Infrastructure failures, not model failures: retried once, then excluded (decision 9).
RETRY_CATEGORIES = frozenset({"backend_error", "internal_error"})

RunFn = Callable[..., RunResult]


class EvalRefused(Exception):
    """The eval was not started (dirty tree, unknown git state, results dir taken)."""


def _results_dir_name(
    started: datetime, backend_name: str, dirty: bool | None, partial: bool, max_attempts: int = 1
) -> str:
    sha = _git_commit() or "nogit"
    name = f"{started.strftime('%Y%m%d-%H%M%S')}-{backend_name}-{sha}"
    if dirty:
        name += "-dirty"
    if partial:
        name += "-partial"
    if max_attempts > 1:
        name += f"-a{max_attempts}"
    return name


def _attempt(run_fn: RunFn, prompt: EvalPrompt, backend_name: str, max_attempts: int = 1):
    """One call of run_fn. An exception counts as an internal_error, not a crash."""
    try:
        result = run_fn(prompt.request, backend_name, do_plan=True, max_attempts=max_attempts)
    except Exception as exc:
        return None, "internal_error", repr(exc)
    return result, result.category, result.meta.get("category_detail")


def _run_prompt(run_fn: RunFn, prompt: EvalPrompt, backend_name: str, max_attempts: int = 1):
    """Returns (result or None, category, detail, retried, excluded)."""
    result, category, detail = _attempt(run_fn, prompt, backend_name, max_attempts)
    retried = False
    if category in RETRY_CATEGORIES:
        retried = True
        result, category, detail = _attempt(run_fn, prompt, backend_name, max_attempts)
    return result, category, detail, retried, category in RETRY_CATEGORIES


def _best_record(meta: dict) -> dict | None:
    """The best attempt's record from meta["attempts"] (None for runs without attempts)."""
    best = meta.get("best_attempt")
    return next((a for a in meta.get("attempts") or [] if a.get("n") == best), None)


def _gate_fields(meta: dict) -> dict:
    records = meta.get("attempts") or []
    best = _best_record(meta)
    scan = (best or {}).get("scan")
    guard = (best or {}).get("guard")
    cost = (best or {}).get("cost")
    review = meta.get("review")
    ok_review = review if review and review.get("status") == "ok" else None
    return {
        "attempts": meta.get("attempt_count") or 1,
        "blocked_by": [a.get("blocked_by") for a in records],
        "guard_ok": None if guard is None else guard["ok"],
        "scan_ok": None if scan is None or scan["status"] != "ok" else scan["blocking"] == 0,
        "cost_usd_month": None if cost is None or cost["status"] != "ok" else cost["monthly_usd"],
        "review_missing": None if ok_review is None else list(ok_review["missing"]),
        "review_extra": None if ok_review is None else list(ok_review["extra"]),
    }


def _build_row(prompt: EvalPrompt, result: RunResult | None, category, detail, retried, excluded) -> dict:
    meta = result.meta if result is not None else {}
    records = meta.get("attempts") or []
    row = {
        "prompt_id": prompt.id,
        "difficulty": prompt.difficulty,
        "seen_in_phase2": prompt.seen_in_phase2,
        "run_id": result.run_dir.name if result is not None else None,
        "category": category,
        "category_detail": detail,
        "first_category": records[0]["category"] if records else category,
        "final_category": category,
        "retried": retried,
        "excluded": excluded,
        "parse_ok": None,
        "validate_ok": None,
        "validate_clean": None,
        "plan_ok": None,
        "static_ok": None,
        "static_correct": None,
        "resources_ok": None,
        "failed_checks": None,
        **_gate_fields(meta),
        "tokens_in": meta.get("tokens_in"),
        "tokens_out": meta.get("tokens_out"),
        "latency_s": meta.get("latency_s"),
        "cost_usd": meta.get("cost_usd"),
        "total_duration_s": meta.get("total_duration_s"),
    }
    if excluded:
        return row

    row["parse_ok"] = category in PARSE_OK
    row["validate_ok"] = category in VALIDATE_OK
    row["validate_clean"] = bool(meta.get("validate_clean"))
    row["plan_ok"] = category in PLAN_OK
    row["static_correct"] = False
    if row["plan_ok"]:
        score = score_run_dir(prompt, result.run_dir)
        if score is not None:
            row["static_ok"] = score.static_ok
            row["resources_ok"] = score.resources_ok
            row["failed_checks"] = list(score.failed_checks)
            row["static_correct"] = score.static_ok
    return row


def _append_row(path: Path, row: dict) -> None:
    # Reopened per row so a crash keeps every earlier row on disk.
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
        f.flush()


def _by_difficulty(rows: list[dict]) -> dict[str, dict[str, int]]:
    table = {}
    for difficulty in DIFFICULTIES:
        mine = [r for r in rows if r["difficulty"] == difficulty]
        kept = [r for r in mine if not r["excluded"]]
        table[difficulty] = {
            "n": len(mine),
            "excluded": len(mine) - len(kept),
            "parse_ok": sum(1 for r in kept if r["parse_ok"]),
            "validate_ok": sum(1 for r in kept if r["validate_ok"]),
            "plan_ok": sum(1 for r in kept if r["plan_ok"]),
            "first_plan_ok": sum(1 for r in kept if r["first_category"] in PLAN_OK),
            "gates_ok": sum(1 for r in kept if r["category"] == "ok"),
            "validate_clean": sum(1 for r in kept if r["validate_clean"]),
            "static_correct": sum(1 for r in kept if r["static_correct"]),
        }
    return table


def _build_summary(
    *,
    rows: list[dict],
    metas: list[dict],
    started_at: str,
    complete: bool,
    partial: bool,
    dirty: bool | None,
    prompts_sha256: str,
    backend_name: str,
    backend_config: dict,
    max_attempts: int = 1,
) -> dict:
    categories: dict[str, int] = {}
    for row in rows:
        categories[row["category"]] = categories.get(row["category"], 0) + 1
    latencies = [r["latency_s"] for r in rows if not r["excluded"] and r["latency_s"] is not None]
    kept = [r for r in rows if not r["excluded"]]
    model = next((m["model"] for m in metas if m.get("model")), backend_config.get("model"))
    return {
        "started_at": started_at,
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "complete": complete,
        "partial": partial,
        "git_commit": _git_commit(),
        "git_dirty": dirty,
        "prompts_sha256": prompts_sha256,
        "system_prompt_sha256s": sorted({m["system_prompt_sha256"] for m in metas if m.get("system_prompt_sha256")}),
        "backend": backend_name,
        "model": model,
        "backend_config": backend_config,
        "n_prompts": len(rows),
        "n_excluded": sum(1 for r in rows if r["excluded"]),
        "max_attempts": max_attempts,
        "mean_attempts": round(statistics.mean(r["attempts"] for r in kept), 3) if kept else None,
        "categories": categories,
        "by_difficulty": _by_difficulty(rows),
        "median_latency_s": round(statistics.median(latencies), 3) if latencies else None,
        "tokens_in_total": sum(r["tokens_in"] or 0 for r in rows),
        "tokens_out_total": sum(r["tokens_out"] or 0 for r in rows),
    }


def _progress_line(index: int, total: int, prompt: EvalPrompt, row: dict, seconds: float) -> str:
    if row["excluded"]:
        flag = "-  (excluded)"
    else:
        flag = "yes" if row["static_correct"] else "no"
    width = max(2, len(str(total)))
    return (
        f"[{index:0{width}d}/{total:0{width}d}] {prompt.id:<3} {prompt.difficulty:<8}"
        f"{row['category']:<15} static={flag}  {seconds:.1f}s"
    )


def run_eval(
    backend_name: str,
    prompts: list[EvalPrompt],
    results_root: Path = DEFAULT_RESULTS_ROOT,
    allow_dirty: bool = False,
    only: set[str] | None = None,
    run_fn: RunFn = run_generate,
    prompts_path: Path | None = None,
    max_attempts: int = 1,
) -> Path:
    """Run each prompt through run_fn and write one results directory. Returns it.

    `prompts_path` is the file `prompts` came from; its bytes are hashed into
    summary.json so two passes can be checked against the same prompt set.
    """
    if max_attempts < 1:
        raise ValueError("--max-attempts must be at least 1")
    if only is not None:
        if not only:
            raise ValueError("--only must name at least one prompt id")
        unknown = sorted(only - {p.id for p in prompts})
        if unknown:
            raise ValueError(f"unknown prompt id(s): {', '.join(unknown)}")
        selected = [p for p in prompts if p.id in only]
    else:
        selected = list(prompts)

    backend_config = dict(get_backend(backend_name).config)  # ValueError if unknown

    dirty = _git_dirty()
    if not allow_dirty:
        if dirty is None:
            raise EvalRefused(
                "cannot tell whether the working tree is clean (git status failed); "
                "fix git or pass --allow-dirty"
            )
        if dirty:
            raise EvalRefused("working tree is dirty; commit first or pass --allow-dirty")

    prompts_file = Path(prompts_path) if prompts_path is not None else DEFAULT_PROMPTS_PATH
    prompts_sha256 = hashlib.sha256(prompts_file.read_bytes()).hexdigest()

    started = datetime.now()
    partial = only is not None
    results_root = Path(results_root)
    results_root.mkdir(parents=True, exist_ok=True)
    results_dir = results_root / _results_dir_name(started, backend_name, dirty, partial, max_attempts)
    try:
        results_dir.mkdir()
    except FileExistsError:
        raise EvalRefused(f"results directory already exists: {results_dir}") from None
    jsonl_path = results_dir / "results.jsonl"
    jsonl_path.touch()

    rows: list[dict] = []
    metas: list[dict] = []
    complete = False
    try:
        for index, prompt in enumerate(selected, start=1):
            t0 = time.monotonic()
            result, category, detail, retried, excluded = _run_prompt(run_fn, prompt, backend_name, max_attempts)
            row = _build_row(prompt, result, category, detail, retried, excluded)
            rows.append(row)
            if result is not None:
                metas.append(result.meta)
            _append_row(jsonl_path, row)
            print(_progress_line(index, len(selected), prompt, row, time.monotonic() - t0), flush=True)
        complete = True
    except KeyboardInterrupt as exc:
        exc.add_note(f"results dir: {results_dir}")
        raise
    finally:
        summary = _build_summary(
            rows=rows,
            metas=metas,
            started_at=started.isoformat(timespec="seconds"),
            complete=complete,
            partial=partial,
            dirty=dirty,
            prompts_sha256=prompts_sha256,
            backend_name=backend_name,
            backend_config=backend_config,
            max_attempts=max_attempts,
        )
        _write_json(results_dir / "summary.json", summary)
    return results_dir
