"""Run report (infrapilot/report.py) and the generate summary, via the fake-terraform loop."""

import json

import pytest

from infrapilot import cli
from infrapilot.checks.scan import Finding, ScanResult
from infrapilot.report import build_report, render_markdown
from helpers_loop import BAD_PARSE, GOOD, SSH, SeqBackend, go


def report_json(result):
    return json.loads((result.run_dir / "report.json").read_text(encoding="utf-8"))


def report_md(result):
    return (result.run_dir / "report.md").read_text(encoding="utf-8")


def test_ok_run_report(tmp_path, fake_tf):
    result = go(tmp_path, SeqBackend(BAD_PARSE, GOOD))
    r = report_json(result)
    assert r["category"] == "ok" and r["attempt_count"] == 2 and r["best_attempt"] == 2
    assert [a["category"] for a in r["attempts"]] == ["parse_error", "ok"]
    assert "main.tf" in r["files"] and "aws_sqs_queue" in r["files"]["main.tf"]
    assert r["guard"]["ok"] is True and r["scan"]["status"] == "skipped" and r["cost"]["status"] == "skipped"
    assert r["review"]["status"] == "ok"
    assert r["totals"]["tokens_in"] == 20 + 5  # two attempts + the review
    md = report_md(result)
    for heading in ("## Attempts", "## Files (best attempt)", "## Security scan", "## Plan guard",
                    "## Cost (Infracost)", "## Match review", "## Totals"):
        assert heading in md
    assert "| 1 | parse_error | parse_error |" in md and "| 2 | ok | - |" in md
    assert "Skipped: trivy" not in md or "Skipped:" in md
    assert "Skipped: no key. The cost cap was not checked." in md
    assert "Missing: a dead-letter queue" in md


def test_blocked_run_report_lists_violations_and_scan_findings(tmp_path, fake_tf):
    finding = Finding("AWS-0104", "CRITICAL", "open egress", "aws_security_group.web", "main.tf", 2, "x")
    low = Finding("AWS-0099", "LOW", "Missing description", "aws_security_group.web", "main.tf", 2, "y")
    fake_tf["scan"] = ScanResult(status="ok", findings=[finding, low], blocking=[finding])
    result = go(tmp_path, SeqBackend(SSH), max_attempts=1)
    md = report_md(result)
    assert result.category == "guard_blocked"
    assert "1 violation(s):" in md and "| open_ingress | aws_security_group.web |" in md
    assert "Blocking findings (1):" in md and "AWS-0104" in md
    assert "Recorded, not blocking (1):" in md and "AWS-0099" in md
    r = report_json(result)
    assert r["guard"]["ok"] is False and r["scan"]["blocking"][0]["id"] == "AWS-0104"


def test_early_failure_report_says_not_run(tmp_path, fake_tf):
    result = go(tmp_path, SeqBackend(BAD_PARSE), max_attempts=1)
    md = report_md(result)
    assert "Not run (no successful plan)." in md
    assert "No Terraform files" in md


def test_gates_off_report_says_so(tmp_path, fake_tf):
    result = go(tmp_path, SeqBackend(GOOD), gates=False)
    assert "Not run (gates are off)." in report_md(result)


def test_backend_error_report(tmp_path, fake_tf):
    from infrapilot.backends import BackendError

    result = go(tmp_path, SeqBackend(BackendError("down")))
    assert "No attempt completed" in report_md(result)
    assert report_json(result)["attempts"] == []


def test_review_error_in_report(tmp_path, fake_tf, monkeypatch):
    from infrapilot import pipeline

    monkeypatch.setattr(pipeline, "review_plan", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    result = go(tmp_path, SeqBackend(GOOD))
    assert "Review failed:" in report_md(result)


def test_render_pipe_in_cell_is_escaped():
    report = {
        "run_id": "r", "request": "q", "category": "ok", "category_detail": None, "backend": "b", "model": "m",
        "max_attempts": 1, "attempt_count": 1, "best_attempt": 1, "gates_enabled": True,
        "attempts": [{"n": 1, "category": "ok", "blocked_by": "a|b", "problem_count": 0, "tokens_in": 1,
                      "tokens_out": 2, "latency_s": 0.5, "detail": None}],
        "files": {}, "scan": None, "guard": None, "cost": None, "review": None,
        "totals": {"tokens_in": 1, "tokens_out": 2, "model_latency_s": 0.5, "total_duration_s": 1, "cost_usd": 0.0},
    }
    assert "a\\|b" in render_markdown(report)


def test_generate_prints_report_path_and_five_line_summary(tmp_path, fake_tf, monkeypatch, capsys):
    backend = SeqBackend(SSH, GOOD)
    monkeypatch.setattr(cli, "get_backend", lambda name: backend)
    monkeypatch.setattr(cli, "run_generate", lambda *a, **k: __import__("infrapilot.pipeline", fromlist=["x"]).run_generate(
        *a, runs_dir=tmp_path, **k))
    code = cli.main(["generate", "a queue", "--backend", "fake"])
    out = capsys.readouterr().out
    assert code == 0
    for label in ("report:", "attempts:", "scan:", "guard:", "cost:", "review:"):
        assert label in out
    assert "attempts:   2 of 3 (best: 2; 1=guard_blocked, 2=ok)" in out
    assert "report.md" in out and "review:     1 missing, 0 extra" in out
