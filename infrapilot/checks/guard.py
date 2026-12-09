"""Plan guard: rules over `terraform show -json` output (plan.json). Pure, no I/O in check_plan.

Only managed resources are checked (data sources are skipped). A value that is unknown at
plan time is never a violation; it is recorded as a note instead.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GUARD_PATH = REPO_ROOT / "config" / "guard.yaml"
DEFAULT_ALLOWLIST_PATH = REPO_ROOT / "config" / "allowlist.yaml"

RULES = (
    "allowlist",
    "region",
    "tags",
    "public_s3",
    "open_ingress",
    "iam_wildcard",
    "vpc_endpoint",
    "dynamodb_billing",
    "cost",
)

# Any AWS region name; group 1 is the region without an availability-zone letter.
_REGION_RE = re.compile(
    r"\b((?:us-gov|us|eu|ap|sa|ca|me|af|il|mx|cn)"
    r"-(?:north|south|east|west|central|northeast|southeast|northwest|southwest)-\d)(?!\d)"
)

_PAB_FLAGS = (
    "block_public_acls",
    "block_public_policy",
    "ignore_public_acls",
    "restrict_public_buckets",
)
_PUBLIC_ACLS = ("public-read", "public-read-write", "authenticated-read")
_IAM_POLICY_TYPES = ("aws_iam_role_policy", "aws_iam_policy", "aws_iam_user_policy", "aws_iam_group_policy")


class Violation(NamedTuple):
    rule: str
    address: str
    message: str


@dataclass(frozen=True)
class GuardConfig:
    allowlist: frozenset[str]
    region: str = "ap-south-1"
    mandatory_tags: dict[str, str] = field(default_factory=lambda: {"project": "infrapilot"})
    cost_cap_usd: float = 5.0
    web_ports: frozenset[int] = frozenset({80, 443})


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    violations: list[Violation]
    notes: list[str]


def load_guard_config(
    guard_path: Path | None = None, allowlist_path: Path | None = None
) -> GuardConfig:
    guard_path = Path(guard_path) if guard_path is not None else DEFAULT_GUARD_PATH
    allowlist_path = Path(allowlist_path) if allowlist_path is not None else DEFAULT_ALLOWLIST_PATH
    guard = yaml.safe_load(guard_path.read_text(encoding="utf-8")) or {}
    allow = yaml.safe_load(allowlist_path.read_text(encoding="utf-8")) or {}
    return GuardConfig(
        allowlist=frozenset(allow["resource_types"]),
        region=str(guard["region"]),
        mandatory_tags={str(k): str(v) for k, v in guard["mandatory_tags"].items()},
        cost_cap_usd=float(guard["cost_cap_usd"]),
        web_ports=frozenset(int(p) for p in guard["web_ports"]),
    )


# ---- helpers over plan data -------------------------------------------------


def _is_unknown(unknown: Any, *path: Any) -> bool:
    """True if after_unknown marks the value at `path` (or a parent of it) as unknown."""
    node = unknown
    for part in path:
        if node is True:
            return True
        if isinstance(part, int):
            if not isinstance(node, list) or part >= len(node):
                return False
        elif not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return node is True


def _walk_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _walk_strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from _walk_strings(v)


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _parse_policy(raw: Any) -> dict | None:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
    return None


def _statements(policy: dict) -> list[dict]:
    return [s for s in _as_list(policy.get("Statement")) if isinstance(s, dict)]


def _is_public_principal(principal: Any) -> bool:
    if principal == "*":
        return True
    if isinstance(principal, dict):
        return any(v == "*" or (isinstance(v, list) and "*" in v) for k, v in principal.items() if k == "AWS")
    return False


# ---- the rules --------------------------------------------------------------


class _Ctx:
    def __init__(self, cfg: GuardConfig) -> None:
        self.cfg = cfg
        self.violations: list[Violation] = []
        self.notes: list[str] = []

    def violate(self, rule: str, address: str, message: str) -> None:
        self.violations.append(Violation(rule, address, message))

    def note(self, address: str, message: str) -> None:
        self.notes.append(f"{address}: {message}")


def _check_region(ctx: _Ctx, address: str, after: dict, unknown: Any) -> None:
    want = ctx.cfg.region
    seen: set[str] = set()
    if isinstance(after.get("region"), str) and after["region"] != want:
        ctx.violate("region", address, f"region is {after['region']!r}, only {want} is allowed")
        seen.add(after["region"])
    elif _is_unknown(unknown, "region"):
        ctx.note(address, "region is unknown at plan time")
    for text in _walk_strings(after):
        for match in _REGION_RE.finditer(text):
            region = match.group(1)
            if region != want and region not in seen:
                seen.add(region)
                ctx.violate("region", address, f"a value names region {region}, only {want} is allowed")


def _check_tags(ctx: _Ctx, address: str, after: dict, unknown: Any) -> None:
    tags = after.get("tags_all")
    if not isinstance(tags, dict):
        if tags is None and _is_unknown(unknown, "tags_all"):
            ctx.note(address, "tags_all is unknown at plan time")
        return
    for key, value in ctx.cfg.mandatory_tags.items():
        if _is_unknown(unknown, "tags_all", key):
            ctx.note(address, f"tag {key} is unknown at plan time")
        elif tags.get(key) != value:
            ctx.violate("tags", address, f"tags_all must contain {key}={value}")


def _check_public_s3(ctx: _Ctx, address: str, rtype: str, after: dict, unknown: Any) -> None:
    if rtype == "aws_s3_bucket_public_access_block":
        for flag in _PAB_FLAGS:
            if _is_unknown(unknown, flag):
                ctx.note(address, f"{flag} is unknown at plan time")
            elif after.get(flag) is not True:
                ctx.violate("public_s3", address, f"public access block has {flag} off")
    elif rtype == "aws_s3_bucket_policy":
        if _is_unknown(unknown, "policy") or "policy" not in after:
            ctx.note(address, "bucket policy is unknown at plan time")
            return
        policy = _parse_policy(after.get("policy"))
        if policy is None:
            ctx.note(address, "bucket policy is not valid JSON; not checked")
            return
        for stmt in _statements(policy):
            if stmt.get("Effect") == "Allow" and _is_public_principal(stmt.get("Principal")):
                ctx.violate(
                    "public_s3", address, "bucket policy has an Allow statement for Principal \"*\""
                )
                break
    elif rtype in ("aws_s3_bucket", "aws_s3_bucket_acl"):
        if after.get("acl") in _PUBLIC_ACLS:
            ctx.violate("public_s3", address, f"acl is {after['acl']!r}")


def _port_ok(ctx: _Ctx, from_port: Any, to_port: Any, protocol: Any) -> bool:
    if str(protocol) == "-1":
        return False
    return (
        isinstance(from_port, int)
        and isinstance(to_port, int)
        and from_port == to_port
        and from_port in ctx.cfg.web_ports
    )


def _check_rule_cidrs(
    ctx: _Ctx, address: str, cidrs: list, from_port: Any, to_port: Any, protocol: Any, where: str
) -> None:
    open_to_world = [c for c in cidrs if c in ("0.0.0.0/0", "::/0")]
    if open_to_world and not _port_ok(ctx, from_port, to_port, protocol):
        ports = "all ports" if str(protocol) == "-1" else f"ports {from_port}-{to_port}"
        ctx.violate("open_ingress", address, f"{where} allows {open_to_world[0]} on {ports}")


def _check_ingress(ctx: _Ctx, address: str, rtype: str, after: dict, unknown: Any) -> None:
    if rtype == "aws_security_group":
        for i, rule in enumerate(_as_list(after.get("ingress"))):
            if not isinstance(rule, dict):
                continue
            if _is_unknown(unknown, "ingress", i):
                ctx.note(address, f"ingress[{i}] is unknown at plan time")
                continue
            cidrs = _as_list(rule.get("cidr_blocks")) + _as_list(rule.get("ipv6_cidr_blocks"))
            _check_rule_cidrs(
                ctx, address, cidrs, rule.get("from_port"), rule.get("to_port"),
                rule.get("protocol"), f"ingress[{i}]",
            )
    elif rtype == "aws_security_group_rule":
        if after.get("type") != "ingress":
            return
        cidrs = _as_list(after.get("cidr_blocks")) + _as_list(after.get("ipv6_cidr_blocks"))
        if any(_is_unknown(unknown, k) for k in ("from_port", "to_port", "cidr_blocks", "ipv6_cidr_blocks")):
            ctx.note(address, "ingress rule ports or CIDRs are unknown at plan time")
            if not cidrs:
                return
        _check_rule_cidrs(
            ctx, address, cidrs, after.get("from_port"), after.get("to_port"),
            after.get("protocol"), "ingress rule",
        )
    elif rtype == "aws_vpc_security_group_ingress_rule":
        cidrs = [c for c in (after.get("cidr_ipv4"), after.get("cidr_ipv6")) if isinstance(c, str)]
        if any(_is_unknown(unknown, k) for k in ("from_port", "to_port", "cidr_ipv4", "cidr_ipv6")):
            ctx.note(address, "ingress rule ports or CIDRs are unknown at plan time")
            if not cidrs:
                return
        _check_rule_cidrs(
            ctx, address, cidrs, after.get("from_port"), after.get("to_port"),
            after.get("ip_protocol"), "ingress rule",
        )


def _wildcards(policy: dict) -> list[str]:
    found: list[str] = []
    for stmt in _statements(policy):
        for key in ("Action", "Resource"):
            if "*" in _as_list(stmt.get(key)) and key not in found:
                found.append(key)
    return found


def _check_iam(ctx: _Ctx, address: str, rtype: str, after: dict, unknown: Any) -> None:
    policies: list[tuple[str, Any, bool]] = []  # (label, raw, unknown)
    if rtype in _IAM_POLICY_TYPES:
        policies.append(("policy", after.get("policy"), _is_unknown(unknown, "policy")))
    elif rtype == "aws_iam_role":
        for i, inline in enumerate(_as_list(after.get("inline_policy"))):
            if isinstance(inline, dict):
                policies.append(
                    (f"inline_policy[{i}]", inline.get("policy"), _is_unknown(unknown, "inline_policy", i))
                )
    for label, raw, is_unknown in policies:
        if is_unknown or raw is None:
            ctx.note(address, f"{label} JSON is unknown at plan time")
            continue
        policy = _parse_policy(raw)
        if policy is None:
            ctx.note(address, f"{label} is not valid JSON; not checked")
            continue
        for key in _wildcards(policy):
            ctx.violate("iam_wildcard", address, f'{label} uses "*" as {key}')


def _check_misc(ctx: _Ctx, address: str, rtype: str, after: dict, unknown: Any) -> None:
    if rtype == "aws_vpc_endpoint":
        if _is_unknown(unknown, "vpc_endpoint_type"):
            ctx.note(address, "vpc_endpoint_type is unknown at plan time")
        elif after.get("vpc_endpoint_type") != "Gateway":
            ctx.violate(
                "vpc_endpoint", address,
                f"vpc_endpoint_type is {after.get('vpc_endpoint_type')!r}, only Gateway is allowed",
            )
    elif rtype == "aws_dynamodb_table":
        if _is_unknown(unknown, "billing_mode"):
            ctx.note(address, "billing_mode is unknown at plan time")
        elif after.get("billing_mode") != "PAY_PER_REQUEST":
            ctx.violate(
                "dynamodb_billing", address,
                f"billing_mode is {after.get('billing_mode')!r}, only PAY_PER_REQUEST is allowed",
            )


def check_plan(plan: dict, cost_month: float | None, cfg: GuardConfig | None = None) -> GuardResult:
    if cfg is None:
        cfg = load_guard_config()
    ctx = _Ctx(cfg)
    changes = plan.get("resource_changes") if isinstance(plan, dict) else None
    for rc in changes if isinstance(changes, list) else []:
        if not isinstance(rc, dict) or rc.get("mode") != "managed":
            continue
        address = rc.get("address") or "(unknown address)"
        rtype = rc.get("type") or ""
        if rtype not in cfg.allowlist:
            ctx.violate("allowlist", address, f"resource type {rtype or '(none)'} is not on the allowlist")
        change = rc.get("change") or {}
        after = change.get("after")
        if not isinstance(after, dict):
            continue  # a delete: nothing to inspect
        unknown = change.get("after_unknown") or {}
        _check_region(ctx, address, after, unknown)
        _check_tags(ctx, address, after, unknown)
        _check_public_s3(ctx, address, rtype, after, unknown)
        _check_ingress(ctx, address, rtype, after, unknown)
        _check_iam(ctx, address, rtype, after, unknown)
        _check_misc(ctx, address, rtype, after, unknown)

    if cost_month is None:
        ctx.notes.append("cost: no estimate available, cost cap not checked")
    elif cost_month > cfg.cost_cap_usd:
        ctx.violate(
            "cost", "(plan)",
            f"estimated ${cost_month:.2f}/month is above the ${cfg.cost_cap_usd:.2f} cap",
        )
    return GuardResult(ok=not ctx.violations, violations=ctx.violations, notes=ctx.notes)
