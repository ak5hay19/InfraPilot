"""Shared fakes for the loop and report tests: a scripted backend and a fake terraform (no
terraform binary, no AWS, no trivy). Replies containing "bogus" fail validate; replies
containing "ssh" produce a plan that opens port 22 to the world."""

import json

import pytest

from infrapilot import pipeline
from infrapilot.backends import BackendError, ModelBackend, ModelResponse
from infrapilot.checks.cost import CostResult
from infrapilot.checks.review import load_review_prompt
from infrapilot.checks.scan import Finding, ScanResult
from infrapilot.loop.feedback import CLOSING, TRUNCATED_MESSAGE
from infrapilot.loop.loop import pick_best
from infrapilot.pipeline import AttemptResult, run_generate
from infrapilot.runner.terraform import PlanResult, StepResult, ValidateResult

GOOD = '### main.tf\n```hcl\nresource "aws_sqs_queue" "main" {\n  name = "${var.name_prefix}-q"\n}\n```\n'
BAD_PARSE = "Sure, here you go! (no files)"
BOGUS = '### main.tf\n```hcl\nresource "aws_sqs_queue" "main" {\n  bogus = 1\n}\n```\n'
SSH = '### main.tf\n```hcl\nresource "aws_security_group" "web" {\n  # ssh\n}\n```\n'

CLEAN_PLAN = {
    "resource_changes": [
        {
            "address": "aws_sqs_queue.main", "mode": "managed", "type": "aws_sqs_queue",
            "change": {"actions": ["create"], "after": {"region": "ap-south-1", "tags_all": {"project": "infrapilot"}}, "after_unknown": {}},
        }
    ]
}
REVIEW_REPLY = '{"missing": ["a dead-letter queue"], "extra": [], "notes": "n"}'
SSH_PLAN = {
    "resource_changes": [
        {
            "address": "aws_security_group.web", "mode": "managed", "type": "aws_security_group",
            "change": {
                "actions": ["create"],
                "after": {
                    "region": "ap-south-1", "tags_all": {"project": "infrapilot"},
                    "ingress": [{"from_port": 22, "to_port": 22, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/0"], "ipv6_cidr_blocks": None}],
                },
                "after_unknown": {},
            },
        }
    ]
}


class SeqBackend(ModelBackend):
    """Returns the items in order: a string is a reply, an Exception is raised."""

    def __init__(self, *items, stop_reasons=None):
        super().__init__("fake", {})
        self.items = list(items)
        self.stop_reasons = stop_reasons or {}
        self.calls: list[list[dict]] = []
        self.review_calls: list[list[dict]] = []

    def generate(self, messages, **opts):
        if messages[0]["content"] == load_review_prompt():  # the match review, not an attempt
            self.review_calls.append(messages)
            return ModelResponse(text=REVIEW_REPLY, tokens_in=5, tokens_out=6, latency_s=0.1, cost_usd=0.0,
                                 model="fake-model", backend="fake", stop_reason="stop")
        self.calls.append(messages)
        item = self.items[len(self.calls) - 1]
        if isinstance(item, Exception):
            raise item
        return ModelResponse(
            text=item, tokens_in=10, tokens_out=20, latency_s=1.0, cost_usd=0.0, model="fake-model",
            backend="fake", stop_reason=self.stop_reasons.get(len(self.calls), "stop"),
        )


def _step(name, ok=True):
    return StepResult(name=name, command=[name], exit_code=0 if ok else 1, duration_s=0.0, stdout="", stderr="", timed_out=False)


@pytest.fixture
def fake_tf(monkeypatch):
    state = {"scan": ScanResult(status="skipped"), "init": 0}

    def init(run_dir, *a, **kw):
        (run_dir / "tf" / ".terraform").mkdir()
        state["init"] += 1
        return _step("init")

    def validate(run_dir, *a, **kw):
        text = (run_dir / "tf" / "main.tf").read_text(encoding="utf-8")
        if "bogus" in text:
            diag = {"severity": "error", "summary": "Unsupported argument", "detail": 'An argument named "bogus" is not expected here.', "filename": "main.tf", "line": 3}
            return ValidateResult(valid=False, error_count=1, warning_count=0, diagnostics=(diag,), step=_step("validate", False))
        return ValidateResult(valid=True, error_count=0, warning_count=0, diagnostics=(), step=_step("validate"))

    def plan(run_dir, *a, **kw):
        text = (run_dir / "tf" / "main.tf").read_text(encoding="utf-8")
        data = SSH_PLAN if "ssh" in text else CLEAN_PLAN
        (run_dir / "plan.json").write_text(json.dumps(data), encoding="utf-8")
        change = data["resource_changes"][0]
        rc = {"address": change["address"], "type": change["type"], "mode": "managed", "actions": ("create",)}
        return PlanResult(ok=True, plan_step=_step("plan"), show_step=_step("show"), resource_changes=(rc,))

    monkeypatch.setattr(pipeline, "terraform_init", init)
    monkeypatch.setattr(pipeline, "terraform_validate", validate)
    monkeypatch.setattr(pipeline, "terraform_plan", plan)
    monkeypatch.setattr(pipeline, "run_trivy", lambda tf_dir, policy=None: state["scan"])
    monkeypatch.setattr(pipeline, "run_infracost", lambda p: CostResult(status="skipped", message="no key"))
    return state


def go(tmp_path, backend, max_attempts=3, **kw):
    return run_generate("a queue", "fake", runs_dir=tmp_path, backend=backend, max_attempts=max_attempts, **kw)


def meta_of(result):
    return json.loads((result.run_dir / "meta.json").read_text(encoding="utf-8"))
