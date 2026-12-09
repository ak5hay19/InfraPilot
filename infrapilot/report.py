"""Per-run report (decision D9): report.md for people, report.json for programs.

`build_report` is pure: it only reads the run's meta, the attempts and the best attempt.
"""

from __future__ import annotations

import json
from pathlib import Path

REPORT_FILES = ("main.tf", "outputs.tf")


def _read_files(run_dir: Path) -> dict[str, str]:
    files = {}
    for name in REPORT_FILES:
        path = run_dir / name
        if path.is_file():
            files[name] = path.read_text(encoding="utf-8")
    return files


def _gate_sections(best) -> dict:
    scan = guard = cost = None
    if best is not None:
        if best.scan is not None:
            scan = best.scan.to_dict()
        if best.guard is not None:
            guard = {
                "ok": best.guard.ok,
                "violations": [v._asdict() for v in best.guard.violations],
                "notes": list(best.guard.notes),
            }
        if best.cost is not None:
            cost = best.cost.to_dict()
    return {"scan": scan, "guard": guard, "cost": cost}


def build_report(run_dir: Path, meta: dict, attempts: list, best) -> dict:
    review = meta.get("review")
    review_tokens_in = (review or {}).get("tokens_in") or 0
    review_tokens_out = (review or {}).get("tokens_out") or 0
    review_latency = (review or {}).get("latency_s") or 0.0
    return {
        "run_id": meta.get("run_id"),
        "request": meta.get("request"),
        "category": meta.get("category"),
        "category_detail": meta.get("category_detail"),
        "backend": meta.get("backend"),
        "model": meta.get("model"),
        "max_attempts": meta.get("max_attempts"),
        "attempt_count": meta.get("attempt_count"),
        "best_attempt": meta.get("best_attempt"),
        "plan_ok": meta.get("plan_ok"),
        "gates_enabled": meta.get("gates"),
        "attempts": [
            {
                "n": a.n,
                "category": a.category,
                "blocked_by": a.blocked_by,
                "problem_count": a.problem_count,
                "tokens_in": a.meta.get("tokens_in"),
                "tokens_out": a.meta.get("tokens_out"),
                "latency_s": a.meta.get("latency_s"),
                "detail": a.category_detail,
            }
            for a in attempts
        ],
        "files": _read_files(run_dir),
        **_gate_sections(best),
        "review": review,
        "totals": {
            "tokens_in": (meta.get("tokens_in") or 0) + review_tokens_in,
            "tokens_out": (meta.get("tokens_out") or 0) + review_tokens_out,
            "model_latency_s": round((meta.get("latency_s") or 0.0) + review_latency, 3),
            "total_duration_s": meta.get("total_duration_s"),
            "cost_usd": meta.get("cost_usd"),
        },
    }


def _cell(value) -> str:
    return "-" if value is None else str(value).replace("|", "\\|")


def _table(header: list[str], rows: list[list]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    lines += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in rows]
    return lines


def _scan_lines(scan: dict | None, gates_enabled) -> list[str]:
    if scan is None:
        return ["Not run (" + ("gates are off" if gates_enabled is False else "no successful plan") + ")."]
    if scan["status"] == "skipped":
        return [f"Skipped: {scan['message']}."]
    if scan["status"] == "error":
        return [f"Scan failed (not blocking): {scan['message']}"]
    lines = []

    def rows(findings):
        return [[f["id"], f["severity"], f["resource"], f"{f['file']}:{f['line']}" if f["line"] else f["file"], f["title"]]
                for f in findings]

    header = ["id", "severity", "resource", "where", "title"]
    if scan["blocking"]:
        lines += [f"Blocking findings ({len(scan['blocking'])}):", ""] + _table(header, rows(scan["blocking"])) + [""]
    else:
        lines += ["No blocking findings.", ""]
    ids = {f["id"] for f in scan["blocking"]} | {f["id"] for f in scan["ignored"]}
    rest = [f for f in scan["findings"] if f["id"] not in ids or f["severity"] not in ("HIGH", "CRITICAL")]
    rest = [f for f in rest if f not in scan["blocking"]]
    if scan["ignored"]:
        lines += [f"Ignored by policy ({len(scan['ignored'])}, config/scan_policy.yaml):", ""]
        lines += _table(header, rows(scan["ignored"])) + [""]
    if rest:
        lines += [f"Recorded, not blocking ({len(rest)}):", ""] + _table(header, rows(rest))
    return lines


def _guard_lines(guard: dict | None, gates_enabled) -> list[str]:
    if guard is None:
        return ["Not run (" + ("gates are off" if gates_enabled is False else "no successful plan") + ")."]
    lines = ["Passed." if guard["ok"] else f"{len(guard['violations'])} violation(s):"]
    if guard["violations"]:
        lines += [""] + _table(
            ["rule", "resource", "message"], [[v["rule"], v["address"], v["message"]] for v in guard["violations"]]
        )
    if guard["notes"]:
        lines += ["", "Notes (not violations):"] + [f"- {n}" for n in guard["notes"]]
    return lines


def _cost_lines(cost: dict | None, gates_enabled) -> list[str]:
    if cost is None:
        return ["Not run (" + ("gates are off" if gates_enabled is False else "no successful plan") + ")."]
    if cost["status"] == "ok":
        return [f"Estimated ${cost['monthly_usd']:.2f} per month."]
    if cost["status"] == "skipped":
        return [f"Skipped: {cost['message']}. The cost cap was not checked."]
    return [f"Estimate failed (not blocking): {cost['message']}"]


def _review_lines(review: dict | None) -> list[str]:
    if review is None:
        return ["Not run (no successful plan)."]
    if review["status"] != "ok":
        return [f"Review failed: {review['review_error']}"]
    lines = []
    lines.append("Missing: " + ("; ".join(review["missing"]) if review["missing"] else "nothing"))
    lines.append("")
    lines.append("Extra: " + ("; ".join(review["extra"]) if review["extra"] else "nothing"))
    if review["notes"]:
        lines += ["", f"Notes: {review['notes']}"]
    lines += ["", "_This is a model's opinion from the resource list only; it never blocks a run._"]
    return lines


def render_markdown(report: dict) -> str:
    gates = report.get("gates_enabled")
    out = [
        f"# InfraPilot report: {report['run_id']}",
        "",
        f"**Request:** {report['request']}",
        "",
        f"**Result:** {report['category']}"
        + (f" ({report['category_detail']})" if report.get("category_detail") else ""),
        "",
        f"**Model:** {_cell(report.get('model'))} (backend: {report.get('backend')}) · "
        f"**Attempts:** {report['attempt_count']} of {report['max_attempts']} · "
        f"**Best attempt:** {_cell(report.get('best_attempt'))}",
        "",
        "## Attempts",
        "",
    ]
    if report["attempts"]:
        out += _table(
            ["n", "category", "blocked by", "problems", "tokens in/out", "latency (s)"],
            [
                [a["n"], a["category"], a["blocked_by"], a["problem_count"],
                 f"{_cell(a['tokens_in'])}/{_cell(a['tokens_out'])}",
                 "-" if a["latency_s"] is None else f"{a['latency_s']:.1f}"]
                for a in report["attempts"]
            ],
        )
    else:
        out.append("No attempt completed (the model could not be reached).")
    out += ["", "## Files (best attempt)", ""]
    if report["files"]:
        for name, text in report["files"].items():
            out += [f"### {name}", "", "```hcl", text.rstrip("\n"), "```", ""]
    else:
        out += ["No Terraform files (no attempt got past parsing).", ""]
    out += ["## Security scan (Trivy)", ""] + _scan_lines(report["scan"], gates)
    out += ["", "## Plan guard", ""] + _guard_lines(report["guard"], gates)
    out += ["", "## Cost (Infracost)", ""] + _cost_lines(report["cost"], gates)
    out += ["", "## Match review", ""] + _review_lines(report["review"])
    t = report["totals"]
    out += [
        "",
        "## Totals",
        "",
        f"- Tokens: {t['tokens_in']} in / {t['tokens_out']} out (attempts and review)",
        f"- Model latency: {t['model_latency_s']} s",
        f"- Run time: {_cell(t['total_duration_s'])} s",
        f"- Model cost: ${t['cost_usd'] if t['cost_usd'] is not None else 0:.2f}",
        "",
    ]
    return "\n".join(out)


def write_report(run_dir: Path, report: dict) -> Path:
    with open(run_dir / "report.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
        f.write("\n")
    path = run_dir / "report.md"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(render_markdown(report))
    return path
