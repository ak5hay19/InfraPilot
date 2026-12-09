"""Retry feedback builder (infrapilot/loop/feedback.py)."""

import json
from pathlib import Path
from types import SimpleNamespace

from infrapilot.loop.feedback import (
    CLOSING,
    MAX_CHARS,
    MAX_PROBLEMS,
    TRUNCATED_MESSAGE,
    attempt_problems,
    build_feedback,
    count_problems,
    parse_plan_errors,
    strip_ansi,
)

FIXTURES = Path(__file__).parent / "fixtures"


def attempt(category, **kw):
    base = dict(
        category=category,
        category_detail=None,
        validate_diagnostics=[],
        plan_log="",
        guard_violations=[],
        scan_blocking=[],
    )
    base.update(kw)
    return SimpleNamespace(**base)


def diag(summary, detail="", line=1, severity="error", filename="main.tf"):
    return {"severity": severity, "summary": summary, "detail": detail, "filename": filename, "line": line}


# ---- generic caps -------------------------------------------------------------


def test_truncated_message_is_exact_and_ends_with_closing():
    text = build_feedback(attempt("truncated"))
    assert text.splitlines()[0] == TRUNCATED_MESSAGE
    assert text.endswith(CLOSING)
    assert CLOSING == "Reply with the complete corrected main.tf and outputs.tf in the same format."


def test_at_most_eight_problems():
    diags = [diag(f"problem {i}", line=i) for i in range(20)]
    text = build_feedback(attempt("validate_error", validate_diagnostics=diags))
    assert text.count("\n- ") + (1 if text.startswith("- ") else 0) == MAX_PROBLEMS
    assert "problem 7" in text and "problem 8" not in text


def test_total_length_is_capped_at_2000():
    diags = [diag(f"problem {i}", detail="x" * 900, line=i) for i in range(8)]
    text = build_feedback(attempt("validate_error", validate_diagnostics=diags))
    assert len(text) <= MAX_CHARS
    assert text.endswith(CLOSING)
    assert "problem 0" in text


def test_detail_is_cut_at_300_characters():
    text = build_feedback(attempt("validate_error", validate_diagnostics=[diag("bad", "y" * 1000)]))
    assert "y" * 300 in text and "y" * 301 not in text


def test_duplicates_removed_by_summary_and_first_detail_line():
    diags = [
        diag("Unsupported argument", "An argument named \"x\" is not expected here.", line=3),
        diag("Unsupported argument", "An argument named \"x\" is not expected here.", line=9),
        diag("Unsupported argument", "An argument named \"y\" is not expected here.", line=4),
    ]
    problems = attempt_problems(attempt("validate_error", validate_diagnostics=diags))
    assert len(problems) == 3
    assert count_problems(attempt("validate_error", validate_diagnostics=diags)) == 2
    text = build_feedback(attempt("validate_error", validate_diagnostics=diags))
    assert text.count("Unsupported argument") == 2
    assert "main.tf:3 " in text and "main.tf:9 " not in text


def test_warnings_are_not_sent_back():
    diags = [diag("Argument is deprecated", severity="warning"), diag("Invalid resource type")]
    text = build_feedback(attempt("validate_error", validate_diagnostics=diags))
    assert "deprecated" not in text and "Invalid resource type" in text


# ---- each category --------------------------------------------------------------


def test_parse_error_message_and_format_rule():
    text = build_feedback(attempt("parse_error", category_detail="main.tf is missing (found only: outputs.tf)"))
    assert "main.tf is missing" in text
    assert "### <filename>" in text and "only main.tf and outputs.tf" in text
    assert text.endswith(CLOSING)


def test_provider_block_message_and_rule():
    detail = "main.tf line 1: model wrote a provider/terraform block (provider \"aws\" {); the runner owns providers.tf"
    text = build_feedback(attempt("provider_block_written", category_detail=detail))
    assert "provider" in text and "variables.tf are provided" in text


def test_init_error():
    text = build_feedback(attempt("init_error", category_detail="terraform init failed with exit code 1 (see init.log)"))
    assert "terraform init failed" in text and "exit code 1" in text


def test_validate_error_line_format():
    d = diag("Invalid resource type", "The provider hashicorp/aws does not support resource type \"aws_s3_bucket_cors\".", line=16)
    text = build_feedback(attempt("validate_error", validate_diagnostics=[d]))
    assert (
        '- main.tf:16 Invalid resource type — The provider hashicorp/aws does not support '
        'resource type "aws_s3_bucket_cors".'
    ) in text
    assert text.splitlines()[0].startswith("terraform validate")


def test_guard_and_scan_problems_one_line_each_with_address():
    text = build_feedback(
        attempt(
            "guard_blocked",
            guard_violations=[
                {"rule": "open_ingress", "address": "aws_security_group.web", "message": "ingress[0] allows 0.0.0.0/0 on ports 22-22"},
                {"rule": "cost", "address": "(plan)", "message": "estimated $9.00/month is above the $5.00 cap"},
            ],
            scan_blocking=[
                {"id": "AWS-0096", "title": "Unencrypted SQS queue.", "resource": "aws_sqs_queue.q", "file": "main.tf", "line": 4, "message": "Queue is not encrypted"},
            ],
        )
    )
    assert "- aws_security_group.web: [open_ingress] ingress[0] allows 0.0.0.0/0 on ports 22-22" in text
    assert "- (plan): [cost]" in text
    assert "- main.tf:4 AWS-0096 Unencrypted SQS queue. — aws_sqs_queue.q: Queue is not encrypted" in text
    assert "policy checks" in text.splitlines()[0]


def test_scan_blocked_only():
    text = build_feedback(
        attempt("scan_blocked", scan_blocking=[{"id": "AWS-0104", "title": "open egress", "resource": "aws_security_group.sg", "file": "main.tf", "line": None, "message": "x"}])
    )
    assert "- main.tf AWS-0104 open egress" in text


def test_ok_attempt_has_no_problems():
    assert attempt_problems(attempt("ok")) == []


# ---- plan.log parsing -----------------------------------------------------------


def test_parse_plan_log_fixture():
    problems = parse_plan_errors((FIXTURES / "plan_error.log").read_text(encoding="utf-8"))
    assert len(problems) == 1  # the deprecation Warning is not an error
    p = problems[0]
    assert p.summary.startswith("all indexes must match a defined attribute")
    assert (p.file, p.line) == ("main.tf", 1)
    assert "hash_key" not in p.render()


def test_plan_error_feedback_from_fixture():
    log = (FIXTURES / "plan_error.log").read_text(encoding="utf-8")
    text = build_feedback(attempt("plan_error", plan_log=log))
    assert "- main.tf:1 all indexes must match a defined attribute" in text
    assert text.splitlines()[0].startswith("terraform plan failed")


def test_plan_log_with_ansi_and_box_drawing():
    log = (
        "\x1b[31m╷\x1b[0m\n"
        "\x1b[31m│\x1b[0m \x1b[1m\x1b[31mError: \x1b[0m\x1b[0m\x1b[1mInvalid value\x1b[0m\n"
        "│ \n"
        "│   on main.tf line 12, in resource \"aws_sqs_queue\" \"q\":\n"
        "│   12:   visibility_timeout_seconds = \"x\"\n"
        "│ \n"
        "│ The value must be a number.\n"
        "│ It was a string.\n"
        "╵\n"
    )
    problems = parse_plan_errors(log)
    assert len(problems) == 1
    p = problems[0]
    assert p.summary == "Invalid value"
    assert (p.file, p.line) == ("main.tf", 12)
    assert p.detail == "The value must be a number. It was a string."
    assert "\x1b" not in build_feedback(attempt("plan_error", plan_log=log))


def test_plan_log_multiple_errors_and_unparseable_log_falls_back_to_detail():
    log = "Error: first\n\n  on main.tf line 1, in resource \"a\" \"b\":\n   1: x\n\nsecond block\n\nError: second\n"
    assert [p.summary for p in parse_plan_errors(log)] == ["first", "second"]
    text = build_feedback(attempt("plan_error", plan_log="nothing useful", category_detail="terraform plan failed with exit code 1 (see plan.log)"))
    assert "exit code 1" in text


def test_strip_ansi():
    assert strip_ansi("\x1b[1m\x1b[31mError:\x1b[0m x") == "Error: x"


# ---- a real baseline sample -----------------------------------------------------


def test_real_validate_diagnostics_sample():
    meta = json.loads((FIXTURES / "validate_meta.json").read_text(encoding="utf-8"))
    a = attempt("validate_error", validate_diagnostics=meta["validate_diagnostics"])
    text = build_feedback(a)
    assert 'aws_s3_bucket_object_owner' in text and 'aws_s3_bucket_cors' in text
    assert "deprecated" not in text  # the warning in the sample is left out
    assert len(text) <= MAX_CHARS and text.endswith(CLOSING)
