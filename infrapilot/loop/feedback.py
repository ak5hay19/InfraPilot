"""Build the retry message sent to the model after a failed attempt (decision D6).

The message is short on purpose: the local model has an 8k context window. It holds a fixed
intro line, at most 8 problems (deduplicated) and a closing line, in at most 2000 characters.
`build_feedback` reads these attributes of an attempt: category, category_detail,
validate_diagnostics (list of dicts), plan_log (text), guard_violations (list of dicts with
rule/address/message) and scan_blocking (list of dicts with id/title/resource/file/line/message).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

MAX_PROBLEMS = 8
MAX_CHARS = 2000
DETAIL_CHARS = 300

CLOSING = "Reply with the complete corrected main.tf and outputs.tf in the same format."
TRUNCATED_MESSAGE = "Your reply was cut off. Write only what the request needs, with no comments."
FORMAT_RULE = (
    "Format rule: write each file as a '### <filename>' line followed by one fenced hcl code "
    "block; only main.tf and outputs.tf are allowed."
)
PROVIDER_RULE = (
    "Never write terraform, provider or variable blocks; providers.tf and variables.tf are provided."
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_BOX_RE = re.compile(r"^[\s│╷╵├╴╶─]+")
_ERROR_RE = re.compile(r"^Error:\s*(.*)$")
_WARNING_RE = re.compile(r"^Warning:")
_ON_RE = re.compile(r"^on\s+(\S+)\s+line\s+(\d+)")
_CODE_RE = re.compile(r"^\d+:\s")


@dataclass(frozen=True)
class Problem:
    summary: str
    detail: str = ""
    file: str | None = None
    line: int | None = None

    def render(self) -> str:
        where = ""
        if self.file:
            where = f"{self.file}:{self.line} " if self.line else f"{self.file} "
        text = f"{where}{self.summary}"
        if self.detail:
            text += f" — {self.detail[:DETAIL_CHARS]}"
        return text

    def key(self) -> tuple[str, str]:
        first = self.detail.split("\n", 1)[0] if self.detail else ""
        return (self.summary, first)


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _squash(text: str) -> str:
    return " ".join(text.split())


def parse_plan_errors(plan_log: str) -> list[Problem]:
    """The `Error:` blocks of a terraform plan log (ANSI codes and box drawing removed)."""
    lines = [_BOX_RE.sub("", ln) if ln.lstrip().startswith(("│", "╷", "╵")) else ln
             for ln in strip_ansi(plan_log).replace("\r\n", "\n").split("\n")]
    problems: list[Problem] = []
    i = 0
    while i < len(lines):
        match = _ERROR_RE.match(lines[i].strip())
        if not match:
            i += 1
            continue
        summary = match.group(1).strip()
        j = i + 1
        block: list[str] = []
        while j < len(lines):
            stripped = lines[j].strip()
            if _ERROR_RE.match(stripped) or _WARNING_RE.match(stripped) or stripped.startswith("--- "):
                break
            block.append(stripped)
            j += 1
        file = line = None
        detail_lines: list[str] = []
        for text in block:
            if not text or text.startswith("with ") or text.startswith("├") or text.startswith("│"):
                continue
            on = _ON_RE.match(text)
            if on:
                file, line = on.group(1), int(on.group(2))
                continue
            if _CODE_RE.match(text):
                continue
            detail_lines.append(text)
        problems.append(
            Problem(summary=summary, detail=_squash(" ".join(detail_lines)), file=file, line=line)
        )
        i = j
    return problems


def _validate_problems(diagnostics) -> list[Problem]:
    problems = []
    for d in diagnostics or []:
        if d.get("severity") != "error":
            continue
        problems.append(
            Problem(
                summary=_squash(d.get("summary") or "error"),
                detail=_squash(d.get("detail") or ""),
                file=d.get("filename"),
                line=d.get("line"),
            )
        )
    return problems


def _guard_problems(violations) -> list[Problem]:
    return [
        Problem(summary=f"{v['address']}: [{v['rule']}] {_squash(v['message'])}")
        for v in violations or []
    ]


def _scan_problems(findings) -> list[Problem]:
    problems = []
    for f in findings or []:
        resource = f.get("resource") or ""
        message = _squash(f.get("message") or "")
        detail = f"{resource}: {message}" if resource else message
        problems.append(
            Problem(
                summary=f"{f.get('id')} {_squash(f.get('title') or '')}".strip(),
                detail=detail,
                file=f.get("file") or None,
                line=f.get("line"),
            )
        )
    return problems


def attempt_problems(attempt) -> list[Problem]:
    """All problems of an attempt, in the order they are reported (not yet deduplicated)."""
    category = getattr(attempt, "category", None)
    if category == "validate_error":
        return _validate_problems(getattr(attempt, "validate_diagnostics", None))
    if category == "plan_error":
        problems = parse_plan_errors(getattr(attempt, "plan_log", "") or "")
        if not problems and getattr(attempt, "category_detail", None):
            problems = [Problem(summary=_squash(attempt.category_detail))]
        return problems
    if category in ("guard_blocked", "scan_blocked"):
        return _guard_problems(getattr(attempt, "guard_violations", None)) + _scan_problems(
            getattr(attempt, "scan_blocking", None)
        )
    if category == "init_error":
        detail = getattr(attempt, "category_detail", None) or "terraform init failed"
        return [Problem(summary=_squash(detail))]
    return []


def count_problems(attempt) -> int:
    """How many distinct problems the attempt has (used to rank attempts)."""
    return len({p.key() for p in attempt_problems(attempt)})


def _intro(attempt) -> str:
    category = getattr(attempt, "category", None)
    detail = _squash(getattr(attempt, "category_detail", None) or "")
    if category == "parse_error":
        return f"Your reply could not be parsed: {detail} {FORMAT_RULE}"
    if category == "provider_block_written":
        return f"Your reply broke a rule: {detail}. {PROVIDER_RULE}"
    if category == "truncated":
        return TRUNCATED_MESSAGE
    if category == "init_error":
        return "terraform init failed:"
    if category == "validate_error":
        return "terraform validate rejected your code. Fix these errors:"
    if category == "plan_error":
        return "terraform plan failed. Fix these errors:"
    if category in ("guard_blocked", "scan_blocked"):
        return "The plan is valid but was rejected by the policy checks. Fix these problems:"
    return "The previous attempt failed."


def build_feedback(attempt) -> str:
    intro = _intro(attempt)
    seen: set[tuple[str, str]] = set()
    lines: list[str] = []
    for problem in attempt_problems(attempt):
        if problem.key() in seen:
            continue
        seen.add(problem.key())
        lines.append(problem.render())
        if len(lines) == MAX_PROBLEMS:
            break

    # Whole message <= MAX_CHARS: keep intro and closing, shorten or drop problem lines.
    budget = MAX_CHARS - len(intro) - len(CLOSING) - 2  # the newlines around the problems
    kept: list[str] = []
    for text in lines:
        text = "- " + text
        if len(text) + 1 <= budget:
            kept.append(text)
            budget -= len(text) + 1
        elif budget > 40:
            kept.append(text[: budget - 2] + "…")
            budget = 0
            break
        else:
            break
    parts = [intro, *kept, CLOSING]
    message = "\n".join(parts)
    if len(message) > MAX_CHARS:  # only possible with a very long parse message
        room = MAX_CHARS - len(CLOSING) - 2
        message = intro[:room] + "…\n" + CLOSING
    return message
