"""Match review (infrapilot/checks/review.py) with a fake backend."""

import hashlib

import pytest

from infrapilot.backends import BackendError, ModelBackend, ModelResponse
from infrapilot.checks.review import (
    build_review_messages,
    load_review_prompt,
    parse_review_reply,
    planned_resources,
    review_plan,
)

PLAN = {
    "resource_changes": [
        {"address": "aws_sqs_queue.main", "mode": "managed", "type": "aws_sqs_queue"},
        {"address": "data.archive_file.x", "mode": "data", "type": "archive_file"},
        {"address": "aws_sns_topic.t", "mode": "managed", "type": "aws_sns_topic"},
    ]
}


class Reply(ModelBackend):
    def __init__(self, text=None, error=None):
        super().__init__("fake", {})
        self.text, self.error, self.calls = text, error, []

    def generate(self, messages, **opts):
        self.calls.append(messages)
        if self.error:
            raise self.error
        return ModelResponse(text=self.text, tokens_in=50, tokens_out=20, latency_s=0.2, cost_usd=0.0,
                             model="m", backend="fake", stop_reason="stop")


GOOD = '{"missing": ["a dead-letter queue"], "extra": ["aws_sns_topic.t"], "notes": "ok"}'


def test_good_json():
    backend = Reply(GOOD)
    result = review_plan("a queue with a DLQ", PLAN, backend)
    assert result.status == "ok" and result.error is None
    assert result.missing == ["a dead-letter queue"] and result.extra == ["aws_sns_topic.t"]
    assert result.notes == "ok" and result.tokens_in == 50
    assert result.prompt_sha256 == hashlib.sha256(load_review_prompt().encode("utf-8")).hexdigest()


def test_messages_hold_request_and_managed_resources_only():
    backend = Reply(GOOD)
    review_plan("a queue with a DLQ", PLAN, backend)
    system, user = backend.calls[0]
    assert system["role"] == "system" and system["content"] == load_review_prompt()
    assert "a queue with a DLQ" in user["content"]
    assert "- aws_sqs_queue.main (aws_sqs_queue)" in user["content"]
    assert "archive_file" not in user["content"]


def test_json_inside_a_fence():
    text = "Here is the review:\n```json\n" + GOOD + "\n```\nHope that helps."
    result = review_plan("x", PLAN, Reply(text))
    assert result.status == "ok" and result.missing == ["a dead-letter queue"]


def test_json_with_prose_around_it_and_empty_lists():
    result = review_plan("x", PLAN, Reply('Sure: {"missing": [], "extra": [], "notes": ""} done'))
    assert result.status == "ok" and result.missing == [] and result.extra == []


@pytest.mark.parametrize(
    "text",
    ["I think it is fine.", "{not json}", '["a"]', '{"missing": "none", "extra": []}', '{"missing": [], "extra": [1]}', '{"extra": []}'],
)
def test_bad_json_records_review_error(text):
    result = review_plan("x", PLAN, Reply(text))
    assert result.status == "error" and result.error and "unusable review reply" in result.error
    assert result.missing == [] and result.raw == text


def test_backend_error_is_a_review_error_not_an_exception():
    result = review_plan("x", PLAN, Reply(error=BackendError("down")))
    assert result.status == "error" and "down" in result.error


def test_parse_notes_optional():
    assert parse_review_reply('{"missing": [], "extra": []}') == ([], [], "")


def test_planned_resources_and_empty_listing():
    assert planned_resources(PLAN) == [("aws_sqs_queue.main", "aws_sqs_queue"), ("aws_sns_topic.t", "aws_sns_topic")]
    assert planned_resources({}) == []
    assert "(none)" in build_review_messages("x", [])[1]["content"]


def test_to_dict_names_the_recorded_fields():
    d = review_plan("x", PLAN, Reply("nope")).to_dict()
    assert d["review_error"] and d["review_prompt_sha256"]
