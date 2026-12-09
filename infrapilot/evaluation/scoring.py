"""Static scoring of a plan.json against an eval prompt (docs/eval_set.md section 2).

Pure functions over plain dicts: no subprocess, no AWS, no I/O except score_run_dir,
which only reads <run_dir>/plan.json. Nothing here raises on malformed plan data; a
malformed plan just fails its checks and says why in ScoreResult.notes.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from infrapilot.evaluation.prompts import EvalPrompt, PlanCheck

_INDEX_SUFFIX = re.compile(r"(\[[^\]]*\])+$")
_DIGITS = re.compile(r"[0-9]+")
# References that never name a managed resource (spec rule 6).
_IGNORED_PREFIXES = ("var.", "local.", "path.", "each.", "count.", "self.", "module.")

NO_CONFIGURATION_NOTE = "plan has no configuration section"


class _Missing:
    """Type of the MISSING sentinel: a path that does not exist in the data."""

    _instance: _Missing | None = None

    def __new__(cls) -> _Missing:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


MISSING = _Missing()


@dataclass(frozen=True)
class ScoreResult:
    resource_counts: dict[str, tuple[int, int]]  # type -> (found, expected_min)
    resources_ok: bool
    checks: dict[str, bool]  # check id -> passed, in prompt order
    failed_checks: tuple[str, ...]
    static_ok: bool  # resources_ok and every check passed
    notes: tuple[str, ...]


def get_path(obj: Any, path: str) -> Any:
    """Follow a dot-separated path. All-digit parts index lists, others are dict keys.

    Returns MISSING when anything is absent or the container type is wrong. A JSON null
    at the end of the path is returned as None (it is not MISSING).
    """
    if not isinstance(path, str):
        return MISSING
    current = obj
    for part in path.split("."):
        if _DIGITS.fullmatch(part):
            if not isinstance(current, list):
                return MISSING
            index = int(part)
            if index >= len(current):
                return MISSING
            current = current[index]
        else:
            if not isinstance(current, dict) or part not in current:
                return MISSING
            current = current[part]
    return current


def collect_references(obj: Any) -> list[str]:
    """Every string inside any "references" list found anywhere under obj."""
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key == "references" and isinstance(value, list):
                found.extend(v for v in value if isinstance(v, str))
            else:
                found.extend(collect_references(value))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(collect_references(item))
    return found


def _strip_index(address: str) -> str:
    return _INDEX_SUFFIX.sub("", address)


def _is_ignored(ref: str) -> bool:
    return ref.startswith(_IGNORED_PREFIXES)


def _value_equals(actual: Any, expected: Any) -> bool:
    """Strict-type equality for attrs (spec rule 4). Lists use plain == in order."""
    if actual is MISSING or actual is None:
        return False
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual == expected
    if isinstance(expected, (int, float)):
        return isinstance(actual, (int, float)) and not isinstance(actual, bool) and actual == expected
    return actual == expected


def _managed_types(
    refs: list[str], data_entries: dict[str, dict], *, follow_data: bool
) -> set[str]:
    types: set[str] = set()
    for ref in refs:
        if _is_ignored(ref):
            continue
        if ref.startswith("data."):
            if not follow_data:
                continue
            parts = ref.split(".")
            if len(parts) < 3:
                continue
            address = ".".join(parts[:2] + [_strip_index(parts[2])])
            entry = data_entries.get(address)
            if entry is None:
                continue
            nested = collect_references(entry.get("expressions"))
            types |= _managed_types(nested, data_entries, follow_data=False)
            continue
        types.add(ref.split(".")[0])
    return types


def _config_index(plan: dict) -> tuple[dict[str, dict], dict[str, dict], bool]:
    """(managed entries by address, data entries by address, has_configuration)."""
    config = plan.get("configuration")
    root = config.get("root_module") if isinstance(config, dict) else None
    if not isinstance(root, dict):
        return {}, {}, False
    managed: dict[str, dict] = {}
    data: dict[str, dict] = {}
    resources = root.get("resources")
    for entry in resources if isinstance(resources, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("address"), str):
            continue
        target = data if entry.get("mode") == "data" else managed
        target.setdefault(entry["address"], entry)
    return managed, data, True


def _references_ok(
    change: dict,
    references: dict,
    managed_cfg: dict[str, dict],
    data_cfg: dict[str, dict],
) -> bool:
    address = change.get("address")
    if not isinstance(address, str):
        return False
    entry = managed_cfg.get(_strip_index(address))
    if entry is None:
        return False
    expressions = entry.get("expressions")
    attr = references.get("attr")
    if attr:
        expressions = get_path(expressions, attr)
        if expressions is MISSING:
            return False
    refs = collect_references(expressions)
    return references["to"] in _managed_types(refs, data_cfg, follow_data=True)


def _check_passes(
    check: PlanCheck,
    managed_changes: list[dict],
    managed_cfg: dict[str, dict],
    data_cfg: dict[str, dict],
    has_config: bool,
    notes: list[str],
) -> bool:
    for change in managed_changes:
        if change.get("type") not in check.types:
            continue
        after = (change.get("change") or {}).get("after")
        if not isinstance(after, dict):
            after = {}

        if not all(_value_equals(get_path(after, p), v) for p, v in check.attrs.items()):
            continue

        matched = True
        for path, pattern in check.matches.items():
            actual = get_path(after, path)
            if not isinstance(actual, str):
                matched = False
                break
            try:
                if re.search(pattern, actual) is None:
                    matched = False
                    break
            except re.error:
                notes.append(f"check {check.id}: invalid regex {pattern!r}")
                matched = False
                break
        if not matched:
            continue

        if check.references is not None:
            if not has_config:
                continue
            if not _references_ok(change, check.references, managed_cfg, data_cfg):
                continue
        return True
    return False


def score_plan(prompt: EvalPrompt, plan: dict) -> ScoreResult:
    notes: list[str] = []
    if not isinstance(plan, dict):
        plan = {}
        notes.append("plan is not a JSON object")

    raw_changes = plan.get("resource_changes")
    if not isinstance(raw_changes, list):
        raw_changes = []
        notes.append("plan has no resource_changes")
    managed_changes = [
        c for c in raw_changes if isinstance(c, dict) and c.get("mode") == "managed"
    ]

    counts: dict[str, int] = {}
    for change in managed_changes:
        rtype = change.get("type")
        if isinstance(rtype, str):
            counts[rtype] = counts.get(rtype, 0) + 1
    resource_counts = {
        rtype: (counts.get(rtype, 0), minimum)
        for rtype, minimum in prompt.expected_resources.items()
    }
    resources_ok = all(found >= minimum for found, minimum in resource_counts.values())

    managed_cfg, data_cfg, has_config = _config_index(plan)
    if not has_config and any(c.references is not None for c in prompt.plan_checks):
        notes.append(NO_CONFIGURATION_NOTE)

    checks = {
        check.id: _check_passes(check, managed_changes, managed_cfg, data_cfg, has_config, notes)
        for check in prompt.plan_checks
    }
    failed = tuple(cid for cid, ok in checks.items() if not ok)
    return ScoreResult(
        resource_counts=resource_counts,
        resources_ok=resources_ok,
        checks=checks,
        failed_checks=failed,
        static_ok=resources_ok and not failed,
        notes=tuple(notes),
    )


def score_run_dir(prompt: EvalPrompt, run_dir: Path | str) -> ScoreResult | None:
    """Score <run_dir>/plan.json. None if the file is missing.

    A plan.json that is not valid JSON (e.g. `terraform show` failed) is scored as an
    empty plan, so it fails with a note rather than raising.
    """
    path = Path(run_dir) / "plan.json"
    if not path.is_file():
        return None
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        result = score_plan(prompt, {})
        return ScoreResult(
            resource_counts=result.resource_counts,
            resources_ok=result.resources_ok,
            checks=result.checks,
            failed_checks=result.failed_checks,
            static_ok=result.static_ok,
            notes=("plan.json is not valid JSON", *result.notes),
        )
    return score_plan(prompt, plan)
