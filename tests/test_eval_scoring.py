"""Tests for infrapilot.evaluation.scoring. Plans are built by hand: no terraform, no AWS."""

from __future__ import annotations

import json

import pytest

from infrapilot.evaluation.prompts import EvalPrompt, PlanCheck, load_prompts
from infrapilot.evaluation.scoring import (
    MISSING,
    NO_CONFIGURATION_NOTE,
    collect_references,
    get_path,
    score_plan,
    score_run_dir,
)

# ---------------------------------------------------------------- helpers


def rc(address, rtype, after=None, mode="managed"):
    return {
        "address": address,
        "mode": mode,
        "type": rtype,
        "change": {"actions": ["create"], "after": after if after is not None else {}},
    }


def cfg(address, expressions=None, mode="managed"):
    return {"address": address, "mode": mode, "expressions": expressions or {}}


def refs(*names):
    return {"references": list(names)}


def make_plan(changes, config=None):
    plan = {"resource_changes": changes}
    if config is not None:
        plan["configuration"] = {"root_module": {"resources": config}}
    return plan


def check(cid, types, attrs=None, matches=None, references=None):
    if isinstance(types, str):
        types = (types,)
    return PlanCheck(
        id=cid,
        types=tuple(types),
        attrs=attrs or {},
        matches=matches or {},
        references=references,
    )


def prompt(expected, *checks):
    return EvalPrompt(
        id="T01",
        difficulty="easy",
        seen_in_phase2=False,
        request="test",
        expected_resources=expected,
        behaviours=("b",),
        plan_checks=tuple(checks),
    )


def passes(chk, plan):
    result = score_plan(prompt({"aws_x": 1}, chk), plan)
    return result.checks[chk.id]


# ---------------------------------------------------------------- get_path / collect_references


def test_get_path_nested_with_list_index():
    obj = {"rule": [{"sse": [{"algo": "AES256"}]}]}
    assert get_path(obj, "rule.0.sse.0.algo") == "AES256"


@pytest.mark.parametrize(
    "path",
    ["nope", "rule.1", "rule.0.nope", "rule.name", "a.0", "rule.0.sse.0.algo.x"],
)
def test_get_path_missing_never_raises(path):
    obj = {"rule": [{"sse": [{"algo": "AES256"}]}], "a": {"0": "dict key, not index"}}
    assert get_path(obj, path) is MISSING


def test_get_path_wrong_container_and_none_values():
    assert get_path({"a": None}, "a") is None  # null is a value, not MISSING
    assert get_path(None, "a") is MISSING
    assert get_path("text", "0") is MISSING
    assert get_path({"a": [1]}, "a.x") is MISSING


def test_collect_references_recursive():
    expressions = {
        "name": {"constant_value": "x"},
        "rule": [{"filter": [{"prefix": refs("aws_a.b", "aws_a.b.id")}]}],
        "policy": refs("aws_c.d.arn"),
    }
    assert sorted(collect_references(expressions)) == ["aws_a.b", "aws_a.b.id", "aws_c.d.arn"]
    assert collect_references(None) == []


# ---------------------------------------------------------------- counting


def test_counting_ignores_data_sources():
    plan = make_plan(
        [
            rc("aws_sqs_queue.q", "aws_sqs_queue"),
            rc("data.aws_sqs_queue.other", "aws_sqs_queue", mode="data"),
        ]
    )
    result = score_plan(prompt({"aws_sqs_queue": 2}), plan)
    assert result.resource_counts == {"aws_sqs_queue": (1, 2)}
    assert not result.resources_ok
    assert not result.static_ok


def test_count_resources_count_individually():
    plan = make_plan(
        [rc("aws_sqs_queue.q[0]", "aws_sqs_queue"), rc("aws_sqs_queue.q[1]", "aws_sqs_queue")]
    )
    result = score_plan(prompt({"aws_sqs_queue": 2}), plan)
    assert result.resource_counts == {"aws_sqs_queue": (2, 2)}
    assert result.resources_ok and result.static_ok


def test_extras_allowed_and_under_minimum_fails():
    plan = make_plan([rc("aws_s3_bucket.b", "aws_s3_bucket"), rc("aws_sns_topic.t", "aws_sns_topic")])
    ok = score_plan(prompt({"aws_s3_bucket": 1}), plan)
    assert ok.resources_ok
    short = score_plan(prompt({"aws_s3_bucket": 1, "aws_sqs_queue": 1}), plan)
    assert short.resource_counts == {"aws_s3_bucket": (1, 1), "aws_sqs_queue": (0, 1)}
    assert not short.resources_ok and not short.static_ok


def test_resources_ok_but_failed_check_is_not_static_ok():
    plan = make_plan([rc("aws_x.a", "aws_x", {"v": 1})])
    result = score_plan(prompt({"aws_x": 1}, check("c", "aws_x", attrs={"v": 2})), plan)
    assert result.resources_ok
    assert result.failed_checks == ("c",)
    assert not result.static_ok


def test_no_checks_static_ok_follows_resources():
    result = score_plan(prompt({"aws_x": 1}), make_plan([rc("aws_x.a", "aws_x")]))
    assert result.checks == {} and result.failed_checks == () and result.static_ok


def test_checks_keep_prompt_order():
    plan = make_plan([rc("aws_x.a", "aws_x", {"v": 1})])
    chks = [check("z", "aws_x", attrs={"v": 1}), check("a", "aws_x", attrs={"v": 9}),
            check("m", "aws_x", attrs={"v": 1})]
    result = score_plan(prompt({"aws_x": 1}, *chks), plan)
    assert list(result.checks) == ["z", "a", "m"]
    assert result.failed_checks == ("a",)


@pytest.mark.parametrize("bad", [None, [], "x", {}, {"resource_changes": "nope"}])
def test_malformed_plan_does_not_raise(bad):
    result = score_plan(prompt({"aws_x": 1}, check("c", "aws_x", attrs={"v": 1})), bad)
    assert not result.static_ok
    assert result.notes


# ---------------------------------------------------------------- attrs


def test_attrs_nested_path_with_list_index():
    after = {"rule": [{"apply": [{"sse_algorithm": "AES256"}]}]}
    plan = make_plan([rc("aws_x.a", "aws_x", after)])
    assert passes(check("c", "aws_x", attrs={"rule.0.apply.0.sse_algorithm": "AES256"}), plan)
    assert not passes(check("c", "aws_x", attrs={"rule.0.apply.0.sse_algorithm": "aws:kms"}), plan)


def test_attrs_missing_path_and_none_fail():
    plan = make_plan([rc("aws_x.a", "aws_x", {"present": "yes", "nothing": None})])
    assert not passes(check("c", "aws_x", attrs={"absent": "yes"}), plan)
    assert not passes(check("c", "aws_x", attrs={"nothing": "yes"}), plan)
    assert not passes(check("c", "aws_x", attrs={"present.deeper": "yes"}), plan)


def test_attrs_unknown_after_apply_value_fails():
    # Terraform omits unknown values from `after` (they appear in after_unknown).
    change = rc("aws_x.a", "aws_x", {})
    change["change"]["after_unknown"] = {"policy": True}
    assert not passes(check("c", "aws_x", attrs={"policy": "x"}), make_plan([change]))


def test_attrs_true_vs_one_fails_both_ways():
    as_true = make_plan([rc("aws_x.a", "aws_x", {"flag": True})])
    as_one = make_plan([rc("aws_x.a", "aws_x", {"flag": 1})])
    assert passes(check("c", "aws_x", attrs={"flag": True}), as_true)
    assert not passes(check("c", "aws_x", attrs={"flag": 1}), as_true)
    assert not passes(check("c", "aws_x", attrs={"flag": True}), as_one)
    assert passes(check("c", "aws_x", attrs={"flag": 1}), as_one)


def test_attrs_false_vs_zero_fails_both_ways():
    as_false = make_plan([rc("aws_x.a", "aws_x", {"n": False})])
    as_zero = make_plan([rc("aws_x.a", "aws_x", {"n": 0})])
    assert not passes(check("c", "aws_x", attrs={"n": 0}), as_false)
    assert not passes(check("c", "aws_x", attrs={"n": False}), as_zero)
    assert passes(check("c", "aws_x", attrs={"n": False}), as_false)


def test_attrs_int_float_equal():
    plan_int = make_plan([rc("aws_x.a", "aws_x", {"n": 100})])
    plan_float = make_plan([rc("aws_x.a", "aws_x", {"n": 100.0})])
    for plan in (plan_int, plan_float):
        assert passes(check("c", "aws_x", attrs={"n": 100}), plan)
        assert passes(check("c", "aws_x", attrs={"n": 100.0}), plan)
    assert not passes(check("c", "aws_x", attrs={"n": 101}), plan_int)


def test_attrs_number_vs_string_fails():
    plan = make_plan([rc("aws_x.a", "aws_x", {"n": "30"})])
    assert not passes(check("c", "aws_x", attrs={"n": 30}), plan)


def test_attrs_strings_exact():
    plan = make_plan([rc("aws_x.a", "aws_x", {"s": "Enabled"})])
    assert passes(check("c", "aws_x", attrs={"s": "Enabled"}), plan)
    assert not passes(check("c", "aws_x", attrs={"s": "enabled"}), plan)


def test_attrs_list_order_matters():
    plan = make_plan([rc("aws_x.a", "aws_x", {"l": ["a", "b"]})])
    assert passes(check("c", "aws_x", attrs={"l": ["a", "b"]}), plan)
    assert not passes(check("c", "aws_x", attrs={"l": ["b", "a"]}), plan)
    assert not passes(check("c", "aws_x", attrs={"l": ["a"]}), plan)


def test_attrs_all_must_hold():
    plan = make_plan([rc("aws_x.a", "aws_x", {"a": 1, "b": 2})])
    assert passes(check("c", "aws_x", attrs={"a": 1, "b": 2}), plan)
    assert not passes(check("c", "aws_x", attrs={"a": 1, "b": 3}), plan)


# ---------------------------------------------------------------- matches


def test_matches_regex_search_not_fullmatch():
    plan = make_plan([rc("aws_x.a", "aws_x", {"expr": "rate(15 minutes)"})])
    assert passes(check("c", "aws_x", matches={"expr": r"15 minutes"}), plan)
    assert passes(check("c", "aws_x", matches={"expr": r"^rate\(\d+ minutes\)$"}), plan)
    assert not passes(check("c", "aws_x", matches={"expr": r"^15"}), plan)


@pytest.mark.parametrize("value", [15, True, None, ["rate"], {"a": 1}])
def test_matches_non_string_fails(value):
    plan = make_plan([rc("aws_x.a", "aws_x", {"expr": value})])
    assert not passes(check("c", "aws_x", matches={"expr": r".*"}), plan)


def test_matches_missing_path_fails():
    plan = make_plan([rc("aws_x.a", "aws_x", {})])
    assert not passes(check("c", "aws_x", matches={"expr": r".*"}), plan)


def test_attrs_and_matches_combined():
    plan = make_plan([rc("aws_x.a", "aws_x", {"n": 1, "s": "abc"})])
    assert passes(check("c", "aws_x", attrs={"n": 1}, matches={"s": "b"}), plan)
    assert not passes(check("c", "aws_x", attrs={"n": 2}, matches={"s": "b"}), plan)
    assert not passes(check("c", "aws_x", attrs={"n": 1}, matches={"s": "z"}), plan)


# ---------------------------------------------------------------- references


def ref_check(to="aws_sqs_queue", attr="redrive_policy", types="aws_sqs_queue"):
    return check("c", types, references={"attr": attr, "to": to} if attr else {"to": to})


def test_references_direct():
    plan = make_plan(
        [rc("aws_sqs_queue.main", "aws_sqs_queue")],
        [cfg("aws_sqs_queue.main", {"redrive_policy": refs("aws_sqs_queue.dlq.arn", "aws_sqs_queue.dlq")})],
    )
    assert passes(ref_check(), plan)
    assert not passes(ref_check(to="aws_sns_topic"), plan)


def test_references_wrong_attr_fails():
    plan = make_plan(
        [rc("aws_sqs_queue.main", "aws_sqs_queue")],
        [cfg("aws_sqs_queue.main", {"redrive_allow_policy": refs("aws_sqs_queue.dlq.arn")})],
    )
    assert not passes(ref_check(), plan)


def test_references_via_data_source_one_level():
    # aws_iam_policy_document style: the policy references the document, the document
    # references the queue.
    plan = make_plan(
        [rc("aws_iam_role_policy.p", "aws_iam_role_policy")],
        [
            cfg("aws_iam_role_policy.p", {"policy": refs("data.aws_iam_policy_document.doc.json",
                                                          "data.aws_iam_policy_document.doc")}),
            cfg(
                "data.aws_iam_policy_document.doc",
                {"statement": [{"resources": refs("aws_sqs_queue.q.arn", "aws_sqs_queue.q")}]},
                mode="data",
            ),
        ],
    )
    chk = check("c", ["aws_iam_role_policy", "aws_iam_policy"],
                references={"attr": "policy", "to": "aws_sqs_queue"})
    assert passes(chk, plan)


def test_references_data_source_with_index_and_not_followed_twice():
    base = [
        rc("aws_iam_role_policy.p", "aws_iam_role_policy"),
    ]
    indexed = make_plan(
        base,
        [
            cfg("aws_iam_role_policy.p", {"policy": refs("data.aws_iam_policy_document.doc[0].json")}),
            cfg("data.aws_iam_policy_document.doc",
                {"statement": [{"resources": refs("aws_sqs_queue.q.arn")}]}, mode="data"),
        ],
    )
    chk = check("c", "aws_iam_role_policy", references={"attr": "policy", "to": "aws_sqs_queue"})
    assert passes(chk, indexed)

    # policy -> data.a -> data.b -> queue: the second data source is not followed.
    two_levels = make_plan(
        base,
        [
            cfg("aws_iam_role_policy.p", {"policy": refs("data.aws_iam_policy_document.a.json")}),
            cfg("data.aws_iam_policy_document.a",
                {"source_policy_documents": refs("data.aws_iam_policy_document.b.json")}, mode="data"),
            cfg("data.aws_iam_policy_document.b",
                {"statement": [{"resources": refs("aws_sqs_queue.q.arn")}]}, mode="data"),
        ],
    )
    assert not passes(chk, two_levels)


def test_references_data_source_missing_from_config_is_ignored():
    plan = make_plan(
        [rc("aws_iam_role_policy.p", "aws_iam_role_policy")],
        [cfg("aws_iam_role_policy.p", {"policy": refs("data.aws_iam_policy_document.gone.json")})],
    )
    chk = check("c", "aws_iam_role_policy", references={"attr": "policy", "to": "aws_sqs_queue"})
    assert not passes(chk, plan)


def test_references_data_source_only_managed_types_count():
    # The data source itself is not a managed type, even if `to` looks the same.
    plan = make_plan(
        [rc("aws_iam_role_policy.p", "aws_iam_role_policy")],
        [
            cfg("aws_iam_role_policy.p", {"policy": refs("data.aws_sqs_queue.q.arn")}),
            cfg("data.aws_sqs_queue.q", {"name": refs("var.queue_name")}, mode="data"),
        ],
    )
    chk = check("c", "aws_iam_role_policy", references={"attr": "policy", "to": "aws_sqs_queue"})
    assert not passes(chk, plan)


@pytest.mark.parametrize("ref", ["local.queue_arn", "var.queue_arn", "module.q.arn", "each.value",
                                 "count.index", "path.module", "self.arn"])
def test_references_through_locals_vars_and_friends_fail(ref):
    plan = make_plan(
        [rc("aws_sqs_queue.main", "aws_sqs_queue")],
        [cfg("aws_sqs_queue.main", {"redrive_policy": refs(ref)})],
    )
    assert not passes(ref_check(), plan)


def test_references_ignored_prefix_does_not_hide_other_references():
    plan = make_plan(
        [rc("aws_sqs_queue.main", "aws_sqs_queue")],
        [cfg("aws_sqs_queue.main", {"redrive_policy": refs("var.max", "aws_sqs_queue.dlq.arn")})],
    )
    assert passes(ref_check(), plan)


def test_references_attr_omitted_uses_all_expressions():
    plan = make_plan(
        [rc("aws_lambda_function.f", "aws_lambda_function")],
        [cfg("aws_lambda_function.f", {
            "function_name": {"constant_value": "f"},
            "environment": [{"variables": refs("aws_sqs_queue.q.url")}],
        })],
    )
    chk = check("c", "aws_lambda_function", references={"to": "aws_sqs_queue"})
    assert passes(chk, plan)
    # With an attr that does not hold the reference it fails.
    chk_attr = check("c", "aws_lambda_function", references={"attr": "function_name", "to": "aws_sqs_queue"})
    assert not passes(chk_attr, plan)


def test_references_attr_with_nested_path():
    plan = make_plan(
        [rc("aws_lambda_function.f", "aws_lambda_function")],
        [cfg("aws_lambda_function.f", {"environment": [{"variables": refs("aws_sqs_queue.q.url")}]})],
    )
    chk = check("c", "aws_lambda_function",
                references={"attr": "environment.0.variables", "to": "aws_sqs_queue"})
    assert passes(chk, plan)


@pytest.mark.parametrize("suffix", ["[0]", '["a"]', "[1][2]"])
def test_references_indexed_address_finds_config_entry(suffix):
    plan = make_plan(
        [rc(f"aws_sqs_queue.main{suffix}", "aws_sqs_queue")],
        [cfg("aws_sqs_queue.main", {"redrive_policy": refs("aws_sqs_queue.dlq.arn")})],
    )
    assert passes(ref_check(), plan)


def test_references_resource_without_config_entry_fails():
    plan = make_plan(
        [rc("aws_sqs_queue.main", "aws_sqs_queue")],
        [cfg("aws_sqs_queue.other", {"redrive_policy": refs("aws_sqs_queue.dlq.arn")})],
    )
    assert not passes(ref_check(), plan)


def test_references_no_configuration_section_fails_with_note():
    plan = make_plan([rc("aws_sqs_queue.main", "aws_sqs_queue", {"name": "m"})])  # no config
    result = score_plan(prompt({"aws_sqs_queue": 1}, ref_check()), plan)
    assert result.checks == {"c": False}
    assert NO_CONFIGURATION_NOTE in result.notes
    assert not result.static_ok


def test_no_configuration_note_only_when_a_check_needs_it():
    plan = make_plan([rc("aws_x.a", "aws_x", {"v": 1})])
    result = score_plan(prompt({"aws_x": 1}, check("c", "aws_x", attrs={"v": 1})), plan)
    assert result.static_ok
    assert result.notes == ()


@pytest.mark.parametrize("configuration", [None, "x", {}, {"root_module": None}, {"root_module": []}])
def test_references_malformed_configuration_fails(configuration):
    plan = make_plan([rc("aws_sqs_queue.main", "aws_sqs_queue")])
    plan["configuration"] = configuration
    assert not passes(ref_check(), plan)


def test_references_combined_with_attrs():
    plan = make_plan(
        [rc("aws_sqs_queue.main", "aws_sqs_queue", {"fifo_queue": False})],
        [cfg("aws_sqs_queue.main", {"redrive_policy": refs("aws_sqs_queue.dlq.arn")})],
    )
    chk = check("c", "aws_sqs_queue", attrs={"fifo_queue": True},
                references={"attr": "redrive_policy", "to": "aws_sqs_queue"})
    assert not passes(chk, plan)


# ---------------------------------------------------------------- types list / at-least-one


def test_types_list_second_type_matches():
    plan = make_plan([rc("aws_iam_policy.p", "aws_iam_policy", {"name": "p"})])
    chk = check("c", ["aws_iam_role_policy", "aws_iam_policy"], attrs={"name": "p"})
    assert passes(chk, plan)


def test_check_ignores_resources_of_other_types_and_data_sources():
    plan = make_plan(
        [
            rc("aws_y.a", "aws_y", {"v": 1}),
            rc("data.aws_x.d", "aws_x", {"v": 1}, mode="data"),
        ]
    )
    assert not passes(check("c", "aws_x", attrs={"v": 1}), plan)


def test_at_least_one_resource_passing_is_enough():
    plan = make_plan(
        [rc("aws_x.bad", "aws_x", {"v": 1}), rc("aws_x.good", "aws_x", {"v": 2})]
    )
    assert passes(check("c", "aws_x", attrs={"v": 2}), plan)


def test_every_condition_must_hold_on_the_same_resource():
    plan = make_plan(
        [rc("aws_x.one", "aws_x", {"a": 1, "b": 0}), rc("aws_x.two", "aws_x", {"a": 0, "b": 1})]
    )
    assert not passes(check("c", "aws_x", attrs={"a": 1, "b": 1}), plan)


def test_at_least_one_with_references_and_two_resources():
    plan = make_plan(
        [rc("aws_sqs_queue.dlq", "aws_sqs_queue"), rc("aws_sqs_queue.main", "aws_sqs_queue")],
        [
            cfg("aws_sqs_queue.dlq", {}),
            cfg("aws_sqs_queue.main", {"redrive_policy": refs("aws_sqs_queue.dlq.arn")}),
        ],
    )
    assert passes(ref_check(), plan)


# ---------------------------------------------------------------- the real E04 prompt


@pytest.fixture(scope="module")
def e04():
    return next(p for p in load_prompts() if p.id == "E04")


def two_queue_plan(main_expressions):
    return make_plan(
        [
            rc("aws_sqs_queue.dlq", "aws_sqs_queue", {"name": "dlq"}),
            rc("aws_sqs_queue.main", "aws_sqs_queue", {"name": "main"}),
        ],
        [
            cfg("aws_sqs_queue.dlq", {"name": {"constant_value": "dlq"}}),
            cfg("aws_sqs_queue.main", {"name": {"constant_value": "main"}, **main_expressions}),
        ],
    )


def test_e04_phase2_bug_redrive_allow_policy_fails(e04):
    plan = two_queue_plan({"redrive_allow_policy": refs("aws_sqs_queue.dlq.arn", "aws_sqs_queue.dlq")})
    result = score_plan(e04, plan)
    assert result.resource_counts == {"aws_sqs_queue": (2, 2)}
    assert result.resources_ok
    assert result.checks == {"dlq_wired": False}
    assert result.failed_checks == ("dlq_wired",)
    assert result.static_ok is False


def test_e04_redrive_policy_passes(e04):
    plan = two_queue_plan({"redrive_policy": refs("aws_sqs_queue.dlq.arn", "aws_sqs_queue.dlq")})
    result = score_plan(e04, plan)
    assert result.checks == {"dlq_wired": True}
    assert result.failed_checks == ()
    assert result.static_ok is True


def test_e04_separate_redrive_policy_resource_passes(e04):
    plan = make_plan(
        [
            rc("aws_sqs_queue.dlq", "aws_sqs_queue"),
            rc("aws_sqs_queue.main", "aws_sqs_queue"),
            rc("aws_sqs_queue_redrive_policy.r", "aws_sqs_queue_redrive_policy"),
        ],
        [
            cfg("aws_sqs_queue_redrive_policy.r",
                {"redrive_policy": refs("aws_sqs_queue.dlq.arn", "aws_sqs_queue.dlq"),
                 "queue_url": refs("aws_sqs_queue.main.url")}),
        ],
    )
    assert score_plan(e04, plan).static_ok


# ---------------------------------------------------------------- score_run_dir


def test_score_run_dir_missing_file_returns_none(tmp_path):
    assert score_run_dir(prompt({"aws_x": 1}), tmp_path) is None


def test_score_run_dir_reads_plan_json(tmp_path):
    (tmp_path / "plan.json").write_text(
        json.dumps(make_plan([rc("aws_x.a", "aws_x", {"v": 1})])), encoding="utf-8"
    )
    result = score_run_dir(prompt({"aws_x": 1}, check("c", "aws_x", attrs={"v": 1})), tmp_path)
    assert result is not None and result.static_ok


def test_score_run_dir_invalid_json_scores_as_failure(tmp_path):
    (tmp_path / "plan.json").write_text("Error: not json", encoding="utf-8")
    result = score_run_dir(prompt({"aws_x": 1}), tmp_path)
    assert result is not None
    assert not result.static_ok
    assert "plan.json is not valid JSON" in result.notes
