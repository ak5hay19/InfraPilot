"""The retry loop through run_generate, with a fake backend and a fake terraform (see
helpers_loop.py): attempt counting, feedback in the messages, best-attempt choice, gates."""

import json

import pytest

from helpers_loop import (
    BAD_PARSE, BOGUS, GOOD, SSH, SeqBackend, go, meta_of,
)
from infrapilot import pipeline
from infrapilot.backends import BackendError
from infrapilot.checks.scan import Finding, ScanResult
from infrapilot.loop.feedback import CLOSING, TRUNCATED_MESSAGE
from infrapilot.loop.loop import pick_best
from infrapilot.pipeline import AttemptResult, run_generate


def test_first_attempt_ok_uses_one_attempt(tmp_path, fake_tf):
    backend = SeqBackend(GOOD)
    result = go(tmp_path, backend)
    assert result.category == "ok" and len(backend.calls) == 1
    meta = meta_of(result)
    assert meta["attempt_count"] == 1 and meta["best_attempt"] == 1 and meta["max_attempts"] == 3
    assert meta["plan_ok"] is True and meta["attempts"][0]["gates_ok"] is True
    assert (result.run_dir / "main.tf").is_file() and (result.run_dir / "plan.json").is_file()
    assert (result.run_dir / "attempts" / "1" / "guard.json").is_file()
    assert (result.run_dir / "attempts" / "1" / "scan.json").is_file()
    assert json.loads((result.run_dir / "attempts" / "1" / "guard.json").read_text())["ok"] is True


def test_parse_error_is_retried_with_feedback(tmp_path, fake_tf):
    backend = SeqBackend(BAD_PARSE, GOOD)
    result = go(tmp_path, backend)
    assert result.category == "ok"
    meta = meta_of(result)
    assert meta["attempt_count"] == 2 and meta["best_attempt"] == 2
    assert [a["category"] for a in meta["attempts"]] == ["parse_error", "ok"]
    assert [a["blocked_by"] for a in meta["attempts"]] == ["parse_error", None]
    first, second = backend.calls
    assert [m["role"] for m in first] == ["system", "user"]
    assert [m["role"] for m in second] == ["system", "user", "assistant", "user"]
    assert second[:2] == first and second[2]["content"] == BAD_PARSE
    assert "no files found" in second[3]["content"] and second[3]["content"].endswith(CLOSING)
    saved = json.loads((result.run_dir / "messages_2.json").read_text(encoding="utf-8"))
    assert saved == second
    assert meta["tokens_in"] == 20 and meta["tokens_out"] == 40  # totals across attempts


def test_generation_prompt_is_unchanged_on_the_first_attempt(tmp_path, fake_tf):
    from infrapilot.generator.prompts import build_messages

    backend = SeqBackend(GOOD)
    go(tmp_path, backend)
    assert backend.calls[0] == build_messages("a queue")


def test_max_attempts_one_stops_after_one_failure(tmp_path, fake_tf):
    backend = SeqBackend(BAD_PARSE, GOOD)
    result = go(tmp_path, backend, max_attempts=1)
    assert result.category == "parse_error" and len(backend.calls) == 1
    assert not (result.run_dir / "attempts" / "2").exists()
    assert meta_of(result)["attempt_count"] == 1


def test_default_run_generate_is_single_attempt(tmp_path, fake_tf):
    backend = SeqBackend(BAD_PARSE, GOOD)
    result = run_generate("a queue", "fake", runs_dir=tmp_path, backend=backend)
    assert result.category == "parse_error" and len(backend.calls) == 1


def test_invalid_max_attempts(tmp_path, fake_tf):
    with pytest.raises(ValueError):
        go(tmp_path, SeqBackend(GOOD), max_attempts=0)
    assert list(tmp_path.iterdir()) == []


def test_validate_error_feedback_names_the_error(tmp_path, fake_tf):
    backend = SeqBackend(BOGUS, GOOD)
    result = go(tmp_path, backend)
    assert result.category == "ok"
    feedback = backend.calls[1][3]["content"]
    assert '- main.tf:3 Unsupported argument — An argument named "bogus" is not expected here.' in feedback


def test_truncated_is_retried_with_fixed_message(tmp_path, fake_tf):
    backend = SeqBackend("### main.tf\n```hcl\nresource", GOOD, stop_reasons={1: "length"})
    result = go(tmp_path, backend)
    assert result.category == "ok"
    assert backend.calls[1][3]["content"].startswith(TRUNCATED_MESSAGE)


def test_guard_violation_blocks_then_is_fixed(tmp_path, fake_tf):
    backend = SeqBackend(SSH, GOOD)
    result = go(tmp_path, backend)
    assert result.category == "ok"
    meta = meta_of(result)
    first = meta["attempts"][0]
    assert first["category"] == "guard_blocked" and first["blocked_by"] == "guard:open_ingress"
    assert first["plan_ok"] is True and first["guard"]["violations"] == 1
    assert "aws_security_group.web: [open_ingress]" in backend.calls[1][3]["content"]
    assert "main.tf" in result.meta["files"]


def test_guard_blocked_on_every_attempt_keeps_the_last_equal_attempt(tmp_path, fake_tf):
    backend = SeqBackend(SSH, SSH, SSH)
    result = go(tmp_path, backend)
    assert result.category == "guard_blocked"
    meta = meta_of(result)
    assert meta["attempt_count"] == 3 and meta["best_attempt"] == 3  # same rank: later wins
    assert meta["category_detail"].startswith("1 guard violation(s)")


def test_scan_blocking_finding_blocks_and_feeds_back(tmp_path, fake_tf, monkeypatch):
    finding = Finding("AWS-0096", "HIGH", "Unencrypted SQS queue.", "aws_sqs_queue.main", "main.tf", 1, "Queue is not encrypted")
    scans = iter([ScanResult(status="ok", findings=[finding], blocking=[finding]), ScanResult(status="ok")])
    monkeypatch.setattr(pipeline, "run_trivy", lambda tf_dir, policy=None: next(scans))
    backend = SeqBackend(GOOD, GOOD)
    result = go(tmp_path, backend)
    assert result.category == "ok"
    meta = meta_of(result)
    assert meta["attempts"][0]["category"] == "scan_blocked"
    assert meta["attempts"][0]["blocked_by"] == "scan:AWS-0096"
    assert "- main.tf:1 AWS-0096 Unencrypted SQS queue. — aws_sqs_queue.main: Queue is not encrypted" in backend.calls[1][3]["content"]


def test_best_attempt_is_not_the_latest_when_the_latest_is_worse(tmp_path, fake_tf):
    # attempt 1 plans fine but is guard-blocked; attempt 2 and 3 fail to parse.
    backend = SeqBackend(SSH, BAD_PARSE, BAD_PARSE)
    result = go(tmp_path, backend)
    assert result.category == "guard_blocked"
    meta = meta_of(result)
    assert meta["best_attempt"] == 1 and meta["attempt_count"] == 3
    assert [a["category"] for a in meta["attempts"]] == ["guard_blocked", "parse_error", "parse_error"]
    assert "ssh" in (result.run_dir / "main.tf").read_text(encoding="utf-8")
    assert (result.run_dir / "plan.json").is_file()
    assert meta["plan_ok"] is True


def test_only_the_latest_attempt_is_in_the_messages(tmp_path, fake_tf):
    backend = SeqBackend(BAD_PARSE, BOGUS, GOOD)
    go(tmp_path, backend)
    third = backend.calls[2]
    assert len(third) == 4
    assert third[2]["content"] == BOGUS
    assert BAD_PARSE not in json.dumps(third)


def test_providers_are_deleted_after_every_attempt(tmp_path, fake_tf):
    result = go(tmp_path, SeqBackend(BOGUS, SSH, GOOD))
    assert fake_tf["init"] == 3
    for n in (1, 2, 3):
        assert (result.run_dir / "attempts" / str(n) / "tf" / "main.tf").is_file()
        assert not (result.run_dir / "attempts" / str(n) / "tf" / ".terraform").exists()


def test_backend_error_on_first_call_is_not_an_attempt(tmp_path, fake_tf):
    backend = SeqBackend(BackendError("connection refused"))
    result = go(tmp_path, backend)
    assert result.category == "backend_error"
    meta = meta_of(result)
    assert meta["attempt_count"] == 0 and meta["attempts"] == [] and meta["best_attempt"] is None
    assert meta["category_detail"] == "connection refused"
    assert not (result.run_dir / "attempts" / "1").exists()


def test_backend_error_on_a_later_call_ends_the_run_as_backend_error(tmp_path, fake_tf):
    backend = SeqBackend(BAD_PARSE, BackendError("down"), GOOD)
    result = go(tmp_path, backend)
    assert result.category == "backend_error"
    meta = meta_of(result)
    assert meta["attempt_count"] == 1 and meta["best_attempt"] == 1
    assert len(backend.calls) == 2  # no third call
    assert not (result.run_dir / "attempts" / "2").exists()


def test_internal_error_mid_loop_keeps_the_earlier_attempts(tmp_path, fake_tf):
    backend = SeqBackend(BAD_PARSE, RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        go(tmp_path, backend)
    (run_dir,) = tmp_path.iterdir()
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["category"] == "internal_error" and meta["attempt_count"] == 1


def test_gates_off_skips_scan_cost_and_guard(tmp_path, fake_tf):
    result = go(tmp_path, SeqBackend(SSH), gates=False)
    assert result.category == "ok"
    assert not (result.run_dir / "attempts" / "1" / "guard.json").exists()
    assert meta_of(result)["gates"] is False


def test_no_plan_means_no_gates(tmp_path, fake_tf):
    result = run_generate("a queue", "fake", do_plan=False, runs_dir=tmp_path, backend=SeqBackend(SSH))
    assert result.category == "ok" and not (result.run_dir / "attempts" / "1" / "guard.json").exists()


# ---- ranking ----------------------------------------------------------------------


def att(n, category, tmp=None):
    return AttemptResult(n=n, dir=tmp, category=category, category_detail="x")


def test_rank_by_stage_reached(tmp_path):
    ok = att(1, "ok", tmp=tmp_path)
    guard = att(2, "guard_blocked", tmp=tmp_path)
    plan = att(3, "plan_error", tmp=tmp_path)
    val = att(4, "validate_error", tmp=tmp_path)
    parse = att(5, "parse_error", tmp=tmp_path)
    assert pick_best([parse, val, plan, guard, ok]) is ok
    assert pick_best([parse, val, plan, guard]) is guard
    assert pick_best([parse, val, plan]) is plan
    assert pick_best([parse, val]) is val
    assert pick_best([]) is None


def test_rank_fewer_problems_then_later(tmp_path):
    def validate(n, count):
        a = att(n, "validate_error", tmp=tmp_path)
        a.meta["validate_diagnostics"] = [
            {"severity": "error", "summary": f"e{i}", "detail": "", "filename": "main.tf", "line": i} for i in range(count)
        ]
        return a

    assert pick_best([validate(1, 3), validate(2, 1), validate(3, 2)]).n == 2
    assert pick_best([validate(1, 2), validate(2, 2)]).n == 2


def test_cli_flags_reach_run_generate(tmp_path, monkeypatch):
    from infrapilot import cli
    from infrapilot.pipeline import RunResult

    seen = {}
    meta = {"model": "m", "backend": "local", "tokens_in": 1, "tokens_out": 2, "latency_s": 0.5,
            "parse_warnings": [], "steps": {}, "validate_diagnostics": [], "category_detail": None}

    def fake(request, backend_name, do_plan, backend, max_attempts, gates):
        seen.update(max_attempts=max_attempts, gates=gates)
        return RunResult(run_dir=tmp_path, category="ok", meta=meta)

    monkeypatch.setattr(cli, "run_generate", fake)
    assert cli.main(["generate", "x", "--backend", "local", "--max-attempts", "5", "--no-gates"]) == 0
    assert seen == {"max_attempts": 5, "gates": False}
    with pytest.raises(SystemExit):
        cli.main(["generate", "x", "--backend", "local", "--max-attempts", "0"])


def test_review_runs_after_the_final_attempt_when_the_plan_is_ok(tmp_path, fake_tf):
    backend = SeqBackend(BAD_PARSE, GOOD)
    result = go(tmp_path, backend)
    assert len(backend.review_calls) == 1
    review = meta_of(result)["review"]
    assert review["status"] == "ok" and review["missing"] == ["a dead-letter queue"]
    assert review["review_prompt_sha256"]
    assert "a queue" in backend.review_calls[0][1]["content"]
    assert "aws_sqs_queue.main" in backend.review_calls[0][1]["content"]


def test_review_never_triggers_a_retry_and_runs_on_a_blocked_plan(tmp_path, fake_tf):
    backend = SeqBackend(SSH, SSH, SSH)
    result = go(tmp_path, backend)
    assert result.category == "guard_blocked" and len(backend.calls) == 3
    assert len(backend.review_calls) == 1 and meta_of(result)["review"]["status"] == "ok"


def test_no_review_without_a_plan(tmp_path, fake_tf):
    backend = SeqBackend(BAD_PARSE)
    result = go(tmp_path, backend, max_attempts=1)
    assert backend.review_calls == [] and meta_of(result)["review"] is None


def test_review_error_is_recorded_not_raised(tmp_path, fake_tf, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("review exploded")

    monkeypatch.setattr(pipeline, "review_plan", boom)
    result = go(tmp_path, SeqBackend(GOOD))
    assert result.category == "ok"
    assert "review exploded" in meta_of(result)["review"]["review_error"]
