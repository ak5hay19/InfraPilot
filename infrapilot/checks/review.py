"""Match review (decision D8): one extra model call that compares the planned resources with
the request. It only reports; it never triggers a retry and never raises on a bad reply.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from infrapilot.backends import BackendError, ModelBackend

REVIEW_PROMPT_PATH = Path(__file__).resolve().parents[1] / "generator" / "review_prompt.txt"
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class ReviewResult:
    status: str  # ok | error
    missing: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)
    notes: str = ""
    error: str | None = None  # review_error: why the reply was unusable
    prompt_sha256: str | None = None
    tokens_in: int | None = None
    tokens_out: int | None = None
    latency_s: float | None = None
    raw: str | None = None

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "missing": self.missing,
            "extra": self.extra,
            "notes": self.notes,
            "review_error": self.error,
            "review_prompt_sha256": self.prompt_sha256,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "latency_s": self.latency_s,
        }


def load_review_prompt() -> str:
    return REVIEW_PROMPT_PATH.read_bytes().decode("utf-8")


def planned_resources(plan: dict) -> list[tuple[str, str]]:
    """(address, type) of every managed resource in the plan."""
    changes = plan.get("resource_changes") if isinstance(plan, dict) else None
    out = []
    for rc in changes if isinstance(changes, list) else []:
        if isinstance(rc, dict) and rc.get("mode") == "managed":
            out.append((str(rc.get("address")), str(rc.get("type"))))
    return out


def build_review_messages(request: str, resources: list[tuple[str, str]]) -> list[dict[str, str]]:
    listing = "\n".join(f"- {address} ({rtype})" for address, rtype in resources) or "(none)"
    return [
        {"role": "system", "content": load_review_prompt()},
        {"role": "user", "content": f"Request:\n{request.strip()}\n\nPlanned resources:\n{listing}"},
    ]


def parse_review_reply(text: str) -> tuple[list[str], list[str], str]:
    """Returns (missing, extra, notes). Raises ValueError if the reply is not the JSON asked for."""
    candidates = [text.strip()]
    candidates += [m.strip() for m in _FENCE_RE.findall(text)]
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    data = None
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict):
            break
        data = None
    if data is None:
        raise ValueError("reply is not a JSON object")
    lists = []
    for key in ("missing", "extra"):
        value = data.get(key)
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ValueError(f'"{key}" must be a list of strings')
        lists.append([v.strip() for v in value if v.strip()])
    notes = data.get("notes", "")
    if notes is None:
        notes = ""
    if not isinstance(notes, str):
        raise ValueError('"notes" must be a string')
    return lists[0], lists[1], notes.strip()


def review_plan(request: str, plan: dict, backend: ModelBackend) -> ReviewResult:
    messages = build_review_messages(request, planned_resources(plan))
    prompt_sha = hashlib.sha256(messages[0]["content"].encode("utf-8")).hexdigest()
    try:
        response = backend.generate(messages)
    except BackendError as exc:
        return ReviewResult(status="error", error=f"backend error: {exc}", prompt_sha256=prompt_sha)
    common = dict(
        prompt_sha256=prompt_sha,
        tokens_in=response.tokens_in,
        tokens_out=response.tokens_out,
        latency_s=response.latency_s,
        raw=response.text,
    )
    try:
        missing, extra, notes = parse_review_reply(response.text)
    except ValueError as exc:
        return ReviewResult(status="error", error=f"unusable review reply: {exc}", **common)
    return ReviewResult(status="ok", missing=missing, extra=extra, notes=notes, **common)
