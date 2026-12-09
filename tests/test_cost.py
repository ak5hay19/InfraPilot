"""Infracost wrapper (infrapilot/checks/cost.py). infracost is never run."""

import json
import subprocess

import pytest

from infrapilot.checks import cost
from infrapilot.checks.cost import cost_result_from_output, parse_infracost_json, run_infracost

OK_JSON = json.dumps(
    {"version": "0.2", "currency": "USD", "totalMonthlyCost": "3.4500", "projects": []}
)
PROJECT_JSON = json.dumps(
    {"projects": [{"breakdown": {"totalMonthlyCost": "1.5"}}, {"breakdown": {"totalMonthlyCost": "2"}}]}
)


def test_parse_total_and_per_project_sum():
    assert parse_infracost_json(OK_JSON) == 3.45
    assert parse_infracost_json(PROJECT_JSON) == 3.5
    assert parse_infracost_json('{"totalMonthlyCost": "0"}') == 0.0


@pytest.mark.parametrize("text", ["nope", "[]", "{}", '{"totalMonthlyCost": "abc"}'])
def test_parse_bad_output_raises_value_error(text):
    with pytest.raises(ValueError):
        parse_infracost_json(text)


def test_output_ok():
    result = cost_result_from_output(0, OK_JSON, "")
    assert result.status == "ok" and result.monthly_usd == 3.45


def test_output_unreadable_is_error():
    result = cost_result_from_output(0, "garbage", "")
    assert result.status == "error" and result.monthly_usd is None


@pytest.mark.parametrize(
    "stderr",
    [
        "Error: No INFRACOST_API_KEY environment variable is set.",
        "Please run: infracost auth login",
    ],
)
def test_output_no_api_key_is_skipped(stderr):
    result = cost_result_from_output(1, "", stderr)
    assert result.status == "skipped" and result.monthly_usd is None


def test_output_other_failure_is_error():
    result = cost_result_from_output(2, "", "plan.json is broken")
    assert result.status == "error" and "plan.json is broken" in result.message


def test_missing_binary_is_skipped(monkeypatch, tmp_path):
    monkeypatch.setattr(cost, "infracost_binary", lambda: None)
    result = run_infracost(tmp_path / "plan.json")
    assert result.status == "skipped" and "not installed" in result.message


def test_run_with_fake_process(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"], seen["timeout"] = cmd, kwargs["timeout"]
        return subprocess.CompletedProcess(cmd, 0, OK_JSON, "")

    monkeypatch.setattr(cost, "infracost_binary", lambda: "infracost")
    monkeypatch.setattr(cost.subprocess, "run", fake_run)
    result = run_infracost(tmp_path / "plan.json")
    assert result.status == "ok" and result.monthly_usd == 3.45
    assert seen["timeout"] == 120 and "breakdown" in seen["cmd"] and "auth" not in seen["cmd"]


def test_run_timeout_is_error(monkeypatch, tmp_path):
    def fake_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, 120)

    monkeypatch.setattr(cost, "infracost_binary", lambda: "infracost")
    monkeypatch.setattr(cost.subprocess, "run", fake_run)
    assert run_infracost(tmp_path / "plan.json").status == "error"


def test_to_dict():
    assert cost_result_from_output(0, OK_JSON, "").to_dict()["monthly_usd"] == 3.45
