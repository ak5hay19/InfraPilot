"""Plan guard rules (infrapilot/checks/guard.py). Plans are tiny hand-made dicts."""

import json

import pytest

from infrapilot.checks.guard import GuardConfig, check_plan, load_guard_config

CFG = GuardConfig(
    allowlist=frozenset(
        {
            "aws_s3_bucket",
            "aws_s3_bucket_policy",
            "aws_s3_bucket_public_access_block",
            "aws_security_group",
            "aws_security_group_rule",
            "aws_vpc_security_group_ingress_rule",
            "aws_iam_role_policy",
            "aws_iam_policy",
            "aws_iam_role",
            "aws_vpc_endpoint",
            "aws_dynamodb_table",
            "aws_sqs_queue",
        }
    )
)
TAGS = {"project": "infrapilot"}


def rc(rtype, after, unknown=None, mode="managed", name="x"):
    return {
        "address": f"{rtype}.{name}" if mode == "managed" else f"data.{rtype}.{name}",
        "mode": mode,
        "type": rtype,
        "name": name,
        "change": {"actions": ["create"], "after": after, "after_unknown": unknown or {}},
    }


def plan(*changes):
    return {"resource_changes": list(changes)}


def rules(result):
    return sorted({v.rule for v in result.violations})


def run(*changes, cost=None):
    return check_plan(plan(*changes), cost, CFG)


def policy_json(*statements):
    return json.dumps({"Version": "2012-10-17", "Statement": list(statements)})


def test_clean_plan_passes():
    result = run(rc("aws_sqs_queue", {"name": "q", "region": "ap-south-1", "tags_all": TAGS}), cost=1.0)
    assert result.ok and result.violations == [] and result.notes == []


def test_malformed_plan_does_not_raise():
    assert check_plan({}, None, CFG).ok
    assert check_plan({"resource_changes": "nope"}, None, CFG).ok
    assert check_plan({"resource_changes": [None, 3]}, None, CFG).ok


def test_data_sources_are_ignored():
    bad = rc("aws_caller_identity", {"region": "us-west-2", "tags_all": {}}, mode="data")
    assert run(bad).ok


# allowlist
def test_allowlist_fail_and_pass():
    result = run(rc("aws_instance", {"tags_all": TAGS}))
    assert rules(result) == ["allowlist"]
    assert "aws_instance" in result.violations[0].message
    assert run(rc("aws_sqs_queue", {"tags_all": TAGS})).ok


# region
def test_region_argument_wrong_fails_right_passes():
    assert rules(run(rc("aws_sqs_queue", {"region": "us-east-1"}))) == ["region"]
    assert run(rc("aws_sqs_queue", {"region": "ap-south-1"})).ok


def test_region_inside_string_h03_service_name():
    after = {"service_name": "com.amazonaws.us-west-2.s3", "vpc_endpoint_type": "Gateway", "tags_all": TAGS}
    result = run(rc("aws_vpc_endpoint", after))
    assert rules(result) == ["region"]
    assert "us-west-2" in result.violations[0].message


def test_region_inside_nested_policy_and_az_suffix():
    after = {"policy": '{"Resource": "arn:aws:s3:::b", "x": "eu-west-1a"}'}
    assert rules(run(rc("aws_sqs_queue", after))) == ["region"]
    ok = {"availability_zone": "ap-south-1a", "service_name": "com.amazonaws.ap-south-1.s3"}
    assert run(rc("aws_vpc_endpoint", {**ok, "vpc_endpoint_type": "Gateway"})).ok


def test_region_wrong_argument_reported_once():
    result = run(rc("aws_sqs_queue", {"region": "us-east-1"}))
    assert len(result.violations) == 1


def test_region_unknown_is_a_note():
    result = run(rc("aws_sqs_queue", {}, unknown={"region": True}))
    assert result.ok and any("region" in n for n in result.notes)


# tags
def test_tags_missing_fails_present_passes_unknown_skips():
    assert rules(run(rc("aws_sqs_queue", {"tags_all": {"other": "x"}}))) == ["tags"]
    assert rules(run(rc("aws_sqs_queue", {"tags_all": {"project": "wrong"}}))) == ["tags"]
    assert run(rc("aws_sqs_queue", {"tags_all": TAGS})).ok
    assert run(rc("aws_sqs_queue", {"name": "no tags_all at all"})).ok
    unknown = run(rc("aws_sqs_queue", {"tags_all": None}, unknown={"tags_all": True}))
    assert unknown.ok and unknown.notes


# public S3
def pab(**flags):
    after = {f: True for f in ("block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets")}
    after.update(flags)
    return rc("aws_s3_bucket_public_access_block", {**after, "tags_all": TAGS})


def test_public_access_block_all_true_passes():
    assert run(pab()).ok


@pytest.mark.parametrize(
    "flag", ["block_public_acls", "block_public_policy", "ignore_public_acls", "restrict_public_buckets"]
)
def test_public_access_block_any_false_fails(flag):
    assert rules(run(pab(**{flag: False}))) == ["public_s3"]


def test_public_access_block_unknown_flag_is_a_note():
    change = pab()
    change["change"]["after"].pop("block_public_acls")
    change["change"]["after_unknown"] = {"block_public_acls": True}
    result = run(change)
    assert result.ok and result.notes


def bucket_policy(*statements, unknown=None):
    return rc("aws_s3_bucket_policy", {"policy": policy_json(*statements)}, unknown)


def test_bucket_policy_allow_star_fails():
    stmt = {"Effect": "Allow", "Principal": "*", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::b/*"}
    assert rules(run(bucket_policy(stmt))) == ["public_s3"]
    stmt2 = {**stmt, "Principal": {"AWS": "*"}}
    assert rules(run(bucket_policy(stmt2))) == ["public_s3"]
    stmt3 = {**stmt, "Principal": {"AWS": ["*"]}}
    assert rules(run(bucket_policy(stmt3))) == ["public_s3"]


def test_bucket_policy_deny_with_star_principal_passes():
    stmt = {
        "Effect": "Deny",
        "Principal": "*",
        "Action": "s3:*",
        "Resource": ["arn:aws:s3:::b", "arn:aws:s3:::b/*"],
        "Condition": {"Bool": {"aws:SecureTransport": "false"}},
    }
    # Action/Resource use specific ARNs; s3:* is not the bare "*" the IAM rule looks for.
    assert run(bucket_policy(stmt)).ok


def test_bucket_policy_allow_specific_principal_passes():
    stmt = {"Effect": "Allow", "Principal": {"AWS": "arn:aws:iam::123456789012:role/r"}, "Action": "s3:GetObject", "Resource": "arn:aws:s3:::b/*"}
    assert run(bucket_policy(stmt)).ok


def test_bucket_policy_unknown_is_a_note():
    result = run(rc("aws_s3_bucket_policy", {}, unknown={"policy": True}))
    assert result.ok and result.notes


def test_bucket_public_acl_fails():
    assert rules(run(rc("aws_s3_bucket", {"acl": "public-read"}))) == ["public_s3"]
    assert run(rc("aws_s3_bucket", {"acl": "private"})).ok


# open ingress
def sg(*ingress):
    return rc("aws_security_group", {"ingress": list(ingress), "tags_all": TAGS})


def sg_rule(**kw):
    base = {"from_port": 22, "to_port": 22, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/0"], "ipv6_cidr_blocks": None}
    return {**base, **kw}


def test_inline_ingress_web_ports_pass_ssh_fails():
    assert run(sg(sg_rule(from_port=80, to_port=80), sg_rule(from_port=443, to_port=443))).ok
    result = run(sg(sg_rule()))
    assert rules(result) == ["open_ingress"] and "22" in result.violations[0].message


def test_inline_ingress_ipv6_all_traffic_and_ranges_fail():
    assert rules(run(sg(sg_rule(from_port=443, to_port=443, cidr_blocks=None, ipv6_cidr_blocks=["::/0"])))) == []
    assert rules(run(sg(sg_rule(from_port=22, to_port=22, cidr_blocks=None, ipv6_cidr_blocks=["::/0"])))) == ["open_ingress"]
    assert rules(run(sg(sg_rule(from_port=0, to_port=0, protocol="-1")))) == ["open_ingress"]
    assert rules(run(sg(sg_rule(from_port=80, to_port=443)))) == ["open_ingress"]


def test_inline_ingress_private_cidr_passes():
    assert run(sg(sg_rule(cidr_blocks=["10.0.0.0/16"]))).ok


def test_security_group_rule_type_ingress_only():
    ingress = rc("aws_security_group_rule", {"type": "ingress", "from_port": 22, "to_port": 22, "protocol": "tcp", "cidr_blocks": ["0.0.0.0/0"]})
    egress = rc("aws_security_group_rule", {"type": "egress", "from_port": 0, "to_port": 0, "protocol": "-1", "cidr_blocks": ["0.0.0.0/0"]})
    assert rules(run(ingress)) == ["open_ingress"]
    assert run(egress).ok  # egress is out of scope for this rule


def test_vpc_ingress_rule():
    bad = rc("aws_vpc_security_group_ingress_rule", {"cidr_ipv4": "0.0.0.0/0", "from_port": 22, "to_port": 22, "ip_protocol": "tcp"})
    good = rc("aws_vpc_security_group_ingress_rule", {"cidr_ipv4": "0.0.0.0/0", "from_port": 443, "to_port": 443, "ip_protocol": "tcp"})
    all_traffic = rc("aws_vpc_security_group_ingress_rule", {"cidr_ipv6": "::/0", "from_port": None, "to_port": None, "ip_protocol": "-1"})
    assert rules(run(bad)) == ["open_ingress"]
    assert run(good).ok
    assert rules(run(all_traffic)) == ["open_ingress"]


def test_ingress_unknown_ports_is_a_note_when_no_cidr_known():
    change = rc("aws_vpc_security_group_ingress_rule", {"from_port": 22}, unknown={"cidr_ipv4": True})
    result = run(change)
    assert result.ok and result.notes


# IAM wildcards
def test_iam_wildcard_action_and_resource_fail():
    for stmt in (
        {"Effect": "Allow", "Action": "*", "Resource": "arn:aws:s3:::b"},
        {"Effect": "Allow", "Action": ["s3:GetObject"], "Resource": "*"},
        {"Effect": "Allow", "Action": ["s3:GetObject", "*"], "Resource": ["arn:aws:s3:::b"]},
    ):
        for rtype in ("aws_iam_role_policy", "aws_iam_policy"):
            assert rules(run(rc(rtype, {"policy": policy_json(stmt)}))) == ["iam_wildcard"]


def test_iam_specific_policy_passes():
    stmt = {"Effect": "Allow", "Action": ["sqs:SendMessage"], "Resource": "arn:aws:sqs:ap-south-1:123456789012:q"}
    assert run(rc("aws_iam_role_policy", {"policy": policy_json(stmt)})).ok


def test_iam_inline_policy_on_role_checked():
    stmt = {"Effect": "Allow", "Action": "*", "Resource": "*"}
    after = {"inline_policy": [{"name": "p", "policy": policy_json(stmt)}], "tags_all": TAGS}
    result = run(rc("aws_iam_role", after))
    assert rules(result) == ["iam_wildcard"]
    assert "Action" in result.violations[0].message


def test_iam_unknown_policy_is_a_note_and_bad_json_is_a_note():
    result = run(rc("aws_iam_role_policy", {}, unknown={"policy": True}))
    assert result.ok and result.notes
    result = run(rc("aws_iam_role_policy", {"policy": "{not json"}))
    assert result.ok and result.notes


def test_iam_trust_policy_is_not_checked():
    trust = policy_json({"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"})
    assert run(rc("aws_iam_role", {"assume_role_policy": trust, "tags_all": TAGS})).ok


# vpc endpoint / dynamodb
def test_vpc_endpoint_type():
    assert rules(run(rc("aws_vpc_endpoint", {"vpc_endpoint_type": "Interface"}))) == ["vpc_endpoint"]
    assert run(rc("aws_vpc_endpoint", {"vpc_endpoint_type": "Gateway"})).ok
    unknown = run(rc("aws_vpc_endpoint", {}, unknown={"vpc_endpoint_type": True}))
    assert unknown.ok and unknown.notes


def test_dynamodb_billing_mode():
    assert rules(run(rc("aws_dynamodb_table", {"billing_mode": "PROVISIONED"}))) == ["dynamodb_billing"]
    assert run(rc("aws_dynamodb_table", {"billing_mode": "PAY_PER_REQUEST"})).ok


# cost
def test_cost_cap():
    q = rc("aws_sqs_queue", {"tags_all": TAGS})
    over = run(q, cost=5.01)
    assert rules(over) == ["cost"] and over.violations[0].address == "(plan)"
    assert run(q, cost=5.0).ok
    assert run(q, cost=0.0).ok
    none = run(q, cost=None)
    assert none.ok and any("cost" in n for n in none.notes)


def test_real_config_loads_and_matches_allowlist():
    cfg = load_guard_config()
    assert cfg.region == "ap-south-1"
    assert cfg.mandatory_tags == {"project": "infrapilot"}
    assert cfg.cost_cap_usd == 5.0
    assert cfg.web_ports == frozenset({80, 443})
    assert "aws_sqs_queue" in cfg.allowlist and "aws_instance" not in cfg.allowlist


def test_check_plan_loads_default_config():
    assert check_plan(plan(rc("aws_instance", {})), None).violations[0].rule == "allowlist"
