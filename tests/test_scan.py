"""Trivy wrapper (infrapilot/checks/scan.py). Uses recorded JSON; trivy is never run."""

import subprocess
from pathlib import Path

import pytest

from infrapilot.checks import scan
from infrapilot.checks.scan import (
    ScanPolicy,
    classify,
    load_scan_policy,
    parse_trivy_json,
    run_trivy,
    scan_result_from_json,
)

FIXTURES = Path(__file__).parent / "fixtures"
PROBE = (FIXTURES / "trivy_probe.json").read_text(encoding="utf-8")
E02 = (FIXTURES / "trivy_e02.json").read_text(encoding="utf-8")
POLICY = ScanPolicy(ignore={"AWS-0132": "KMS excluded on cost"})


def test_parse_probe_findings():
    findings = parse_trivy_json(PROBE)
    by_id = {f.id: f for f in findings}
    assert by_id["AWS-0104"].severity == "CRITICAL"
    assert by_id["AWS-0096"].resource == "aws_sqs_queue.q"
    assert by_id["AWS-0096"].file == "main.tf"
    assert isinstance(by_id["AWS-0096"].line, int)
    assert by_id["AWS-0096"].message


def test_parse_dedupes_same_id_resource_and_line():
    findings = parse_trivy_json(PROBE)
    keys = [(f.id, f.resource, f.file, f.line) for f in findings]
    assert len(keys) == len(set(keys))


def test_parse_ignores_passed_checks_and_empty_results():
    text = '{"Results": [{"Target": "main.tf", "Misconfigurations": [{"ID": "X-1", "Status": "PASS", "Severity": "HIGH"}]}]}'
    assert parse_trivy_json(text) == []
    assert parse_trivy_json('{"SchemaVersion": 2}') == []


def test_parse_rejects_non_json_and_non_object():
    with pytest.raises(ValueError):
        parse_trivy_json("not json")
    with pytest.raises(ValueError):
        parse_trivy_json("[1, 2]")


def test_classify_blocks_high_and_critical_except_ignored():
    findings = parse_trivy_json(PROBE)
    blocking, ignored = classify(findings, POLICY)
    ids = {f.id for f in blocking}
    assert "AWS-0104" in ids and "AWS-0096" in ids and "AWS-0086" in ids
    assert "AWS-0132" not in ids and {f.id for f in ignored} == {"AWS-0132"}
    assert all(f.severity in ("HIGH", "CRITICAL") for f in blocking)
    # MEDIUM and LOW are kept as findings but never block.
    assert any(f.severity == "MEDIUM" for f in findings)
    assert not any(f.severity in ("MEDIUM", "LOW") for f in blocking)


def test_result_from_real_run_fixture():
    result = scan_result_from_json(E02, POLICY)
    assert result.status == "ok"
    assert result.findings and {f.id for f in result.ignored} <= {"AWS-0132"}
    assert result.blocking == []  # E02's only HIGH finding is the ignored KMS one


def test_result_with_bad_output_is_error_not_exception():
    result = scan_result_from_json("garbage", POLICY)
    assert result.status == "error" and "unreadable" in result.message


def test_to_dict_is_json_friendly():
    import json

    d = scan_result_from_json(PROBE, POLICY).to_dict()
    json.dumps(d)
    assert d["status"] == "ok" and d["blocking"] and d["ignored"]


def test_policy_file_loads_and_every_ignore_has_a_reason():
    policy = load_scan_policy()
    assert policy.block_severities == frozenset({"HIGH", "CRITICAL"})
    assert all(policy.ignore.values())


def test_policy_without_reason_is_refused(tmp_path):
    path = tmp_path / "p.yaml"
    path.write_text("ignore:\n  - id: AWS-1\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_scan_policy(path)


def test_run_trivy_skipped_when_not_installed(monkeypatch, tmp_path):
    monkeypatch.setattr(scan, "trivy_binary", lambda: None)
    result = run_trivy(tmp_path, POLICY)
    assert result.status == "skipped" and "not installed" in result.message
    assert result.blocking == []


def _fake_run(returncode=0, stdout="", stderr="", raises=None):
    def run(cmd, **kwargs):
        assert kwargs["timeout"] == 120
        assert "config" in cmd and "--format" in cmd and "json" in cmd
        if raises:
            raise raises
        return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

    return run


def test_run_trivy_ok_with_fake_process(monkeypatch, tmp_path):
    monkeypatch.setattr(scan, "trivy_binary", lambda: "trivy")
    monkeypatch.setattr(scan.subprocess, "run", _fake_run(stdout=PROBE))
    result = run_trivy(tmp_path, POLICY)
    assert result.status == "ok" and result.blocking


def test_run_trivy_nonzero_exit_is_error(monkeypatch, tmp_path):
    monkeypatch.setattr(scan, "trivy_binary", lambda: "trivy")
    monkeypatch.setattr(scan.subprocess, "run", _fake_run(returncode=1, stderr="boom"))
    result = run_trivy(tmp_path, POLICY)
    assert result.status == "error" and "boom" in result.message


def test_run_trivy_timeout_and_oserror_are_errors(monkeypatch, tmp_path):
    monkeypatch.setattr(scan, "trivy_binary", lambda: "trivy")
    monkeypatch.setattr(scan.subprocess, "run", _fake_run(raises=subprocess.TimeoutExpired("trivy", 120)))
    assert run_trivy(tmp_path, POLICY).status == "error"
    monkeypatch.setattr(scan.subprocess, "run", _fake_run(raises=OSError("nope")))
    assert run_trivy(tmp_path, POLICY).status == "error"


def test_long_titles_are_shortened():
    long_title = "VPC Flow Logs " + "is a feature " * 30
    text = '{"Results": [{"Target": "main.tf", "Misconfigurations": [{"ID": "AWS-0178", "Status": "FAIL", "Severity": "MEDIUM", "Title": "%s"}]}]}' % long_title
    (finding,) = parse_trivy_json(text)
    assert len(finding.title) == 100 and finding.title.endswith("...")
