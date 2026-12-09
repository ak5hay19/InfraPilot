"""Read an eval results directory and print it (decision 13: counts and percentages).

Everything is computed from summary.json and results.jsonl; nothing here runs a model
or terraform. Rates leave excluded prompts out of the denominator (decision 9).
"""

from __future__ import annotations

import json
from pathlib import Path

from infrapilot.evaluation.prompts import DIFFICULTIES


def load_results(results_dir: Path | str) -> tuple[dict, list[dict]]:
    """Returns (summary dict, list of result rows). Raises FileNotFoundError/ValueError."""
    results_dir = Path(results_dir)
    summary_path = results_dir / "summary.json"
    rows_path = results_dir / "results.jsonl"
    if not summary_path.is_file():
        raise FileNotFoundError(
            f"{summary_path} not found (not a results directory, or the run was killed "
            "before it could write its summary)"
        )
    if not rows_path.is_file():
        raise FileNotFoundError(f"{rows_path} not found")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    rows = [
        json.loads(line)
        for line in rows_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return summary, rows


def _percent(k: int, d: int) -> float | None:
    return None if d == 0 else 100 * k / d


def _pct_text(value: float | None) -> str:
    return "n/a" if value is None else f"{int(value + 0.5)}%"


def _rate(k: int, d: int) -> str:
    """'6/10 (60%)'."""
    return f"{k}/{d} ({_pct_text(_percent(k, d))})"


def _yes_no(value: bool | None) -> str:
    return "unknown" if value is None else ("yes" if value else "no")


def _header(summary: dict) -> str:
    parts = [
        f"backend: {summary.get('backend')}",
        f"model: {summary.get('model')}",
        f"commit: {summary.get('git_commit')}",
        f"dirty: {_yes_no(summary.get('git_dirty'))}",
        f"complete: {_yes_no(summary.get('complete'))}",
    ]
    if summary.get("partial"):
        parts.append("partial: yes")
    return " | ".join(parts)


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    widths = [max(len(line[i]) for line in [header, *rows]) for i in range(len(header))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip()
        for line in [header, *rows]
    ]


_OPTIONAL_KEYS = ("first_plan_ok", "gates_ok")  # absent in results from before Phase 4


def _totals(by_difficulty: dict[str, dict]) -> dict[str, int]:
    keys = ("n", "excluded", "parse_ok", "validate_ok", "plan_ok", "validate_clean", "static_correct")
    totals = {k: sum(by_difficulty.get(d, {}).get(k, 0) for d in DIFFICULTIES) for k in keys}
    present = [by_difficulty[d] for d in DIFFICULTIES if d in by_difficulty]
    for k in _OPTIONAL_KEYS:
        if present and all(k in c for c in present):
            totals[k] = sum(c[k] for c in present)
    return totals


def _max_attempts(summary: dict) -> int:
    return summary.get("max_attempts") or 1


def _first_plan_ok(c: dict) -> int | None:
    """Plan-valid on the first attempt. Old results had one attempt, so it equals plan_ok."""
    return c.get("first_plan_ok", c["plan_ok"])


def _levels(summary: dict) -> list[tuple[str, dict]]:
    by_difficulty = summary["by_difficulty"]
    levels = [(d, by_difficulty[d]) for d in DIFFICULTIES if d in by_difficulty]
    levels.append(("all", _totals(by_difficulty)))
    return levels


def format_summary(results_dir: Path | str) -> str:
    summary, _rows = load_results(results_dir)
    lines = [_header(summary), ""]

    retries = _max_attempts(summary) > 1
    has_gates = all("gates_ok" in c for _n, c in _levels(summary))
    header = ["difficulty", "prompts", "excluded"]
    if retries:
        header.append("plan-valid (1st attempt)")
    header.append("plan-valid (final)" if retries else "plan-valid")
    header += ["static-correct", "validate-clean"]
    if has_gates:
        header.append("gates-passed")
    table_rows = []
    for name, c in _levels(summary):
        kept = c["n"] - c["excluded"]
        row = [name, str(c["n"]), str(c["excluded"])]
        if retries:
            row.append(_rate(_first_plan_ok(c), kept))
        row += [_rate(c["plan_ok"], kept), _rate(c["static_correct"], kept), _rate(c["validate_clean"], kept)]
        if has_gates:
            row.append(_rate(c["gates_ok"], kept))
        table_rows.append(row)
    lines += _table(header, table_rows)
    if retries:
        mean = summary.get("mean_attempts")
        lines += [
            "",
            f"max attempts: {_max_attempts(summary)} | mean attempts used: "
            + ("n/a" if mean is None else f"{mean:.2f}"),
        ]

    categories = sorted(summary["categories"].items(), key=lambda kv: (-kv[1], kv[0]))
    lines += [
        "",
        "categories: " + (", ".join(f"{name}={count}" for name, count in categories) or "none"),
        f"excluded: {summary['n_excluded']} of {summary['n_prompts']} "
        "(backend_error/internal_error after one retry; left out of the rates above)",
    ]
    return "\n".join(lines)


def _mean_text(rate_a: float | None, rate_b: float | None) -> str:
    if rate_a is None or rate_b is None:
        return "n/a"
    return _pct_text((rate_a + rate_b) / 2)


def _count(c: dict, key: str) -> int | None:
    return _first_plan_ok(c) if key == "first_plan_ok" else c.get(key)


def _rate_or_na(k: int | None, d: int) -> str:
    return "n/a" if k is None else _rate(k, d)


def _metric_block(title: str, key: str, levels_a, levels_b) -> list[str]:
    rows = []
    for (name, a), (_name, b) in zip(levels_a, levels_b):
        kept_a, kept_b = a["n"] - a["excluded"], b["n"] - b["excluded"]
        ka, kb = _count(a, key), _count(b, key)
        rows.append(
            [
                name,
                _rate_or_na(ka, kept_a),
                _rate_or_na(kb, kept_b),
                "n/a" if ka is None or kb is None else _mean_text(_percent(ka, kept_a), _percent(kb, kept_b)),
            ]
        )
    return [title, *_table(["difficulty", "A", "B", "mean"], rows)]


def _mean_attempts(summary: dict) -> str:
    mean = summary.get("mean_attempts")
    return "1.00" if mean is None and _max_attempts(summary) == 1 else ("n/a" if mean is None else f"{mean:.2f}")


def _warnings(sum_a: dict, sum_b: dict) -> list[str]:
    out = []
    if sum_a.get("prompts_sha256") != sum_b.get("prompts_sha256"):
        out.append("WARNING: prompts_sha256 differs; the runs used different prompt sets")
    if sum_a.get("system_prompt_sha256s") != sum_b.get("system_prompt_sha256s"):
        out.append("WARNING: system_prompt_sha256s differ; the runs used different system prompts")
    for label, s in (("A", sum_a), ("B", sum_b)):
        if s.get("partial"):
            out.append(f"WARNING: run {label} is partial (--only); it covers a subset of the prompts")
        if not s.get("complete"):
            out.append(f"WARNING: run {label} is incomplete (it was interrupted)")
    return out


def compare(dir_a: Path | str, dir_b: Path | str) -> str:
    sum_a, rows_a = load_results(dir_a)
    sum_b, rows_b = load_results(dir_b)

    lines = [
        f"A: {Path(dir_a).name}",
        f"   {_header(sum_a)}",
        f"B: {Path(dir_b).name}",
        f"   {_header(sum_b)}",
    ]
    warnings = _warnings(sum_a, sum_b)
    if warnings:
        lines += ["", *warnings]

    levels_a, levels_b = _levels(sum_a), _levels(sum_b)
    retries = _max_attempts(sum_a) > 1 or _max_attempts(sum_b) > 1
    attempts_a, attempts_b = _max_attempts(sum_a), _max_attempts(sum_b)
    if retries:
        lines += [
            "",
            f"max attempts: A={attempts_a}, B={attempts_b} | mean attempts used: "
            f"A={_mean_attempts(sum_a)}, B={_mean_attempts(sum_b)}",
        ]
        lines += ["", *_metric_block("plan-valid, first attempt", "first_plan_ok", levels_a, levels_b)]
        lines += ["", *_metric_block("plan-valid, final", "plan_ok", levels_a, levels_b)]
    else:
        lines += ["", *_metric_block("plan-valid", "plan_ok", levels_a, levels_b)]
    lines += ["", *_metric_block("static-correct", "static_correct", levels_a, levels_b)]
    if any("gates_ok" in c for _n, c in levels_a + levels_b):
        lines += ["", *_metric_block("gates-passed", "gates_ok", levels_a, levels_b)]

    by_id_a = {r["prompt_id"]: r for r in rows_a}
    by_id_b = {r["prompt_id"]: r for r in rows_b}
    both = [
        pid
        for pid in by_id_a
        if pid in by_id_b and not by_id_a[pid]["excluded"] and not by_id_b[pid]["excluded"]
    ]
    changed = [pid for pid in both if by_id_a[pid]["category"] != by_id_b[pid]["category"]]
    lines += [
        "",
        f"category agreement: {_rate(len(both) - len(changed), len(both))} "
        "(prompts present and not excluded in both runs)",
    ]
    if changed:
        lines.append("category changed (A -> B):")
        lines += [f"  {pid}: {by_id_a[pid]['category']} -> {by_id_b[pid]['category']}" for pid in changed]
    else:
        lines.append("category changed (A -> B): none")
    return "\n".join(lines)
