"""The retry loop (decisions D4-D7): run attempts until one passes or max_attempts is used.

The loop does not know how an attempt is made: it is given `attempt_fn(n, attempt_dir,
messages) -> AttemptResult`. Counted attempts are appended to the caller's `attempts` list
as they finish, so the caller still has them if something raises.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

from infrapilot.generator.prompts import build_messages
from infrapilot.loop.feedback import build_feedback

# Failures that are infrastructure, not the model's: never an attempt, never retried here.
NOT_AN_ATTEMPT = frozenset({"backend_error", "internal_error"})

AttemptFn = Callable[[int, Path, list], object]


def rank_key(attempt) -> tuple:
    """Higher is better (decision D7)."""
    return (
        attempt.gates_ok,
        attempt.plan_ok,
        attempt.validate_ok,
        attempt.parsed,
        -attempt.problem_count,
        attempt.n,
    )


def pick_best(attempts: list):
    return max(attempts, key=rank_key) if attempts else None


def build_attempt_messages(request: str, previous) -> list[dict[str, str]]:
    """[system, user(request)] for the first attempt; after a failure also the previous raw
    reply and the feedback. Only the latest attempt is included, never the whole history."""
    messages = build_messages(request)
    if previous is not None:
        messages = messages + [
            {"role": "assistant", "content": previous.reply_text or ""},
            {"role": "user", "content": build_feedback(previous)},
        ]
    return messages


def run_attempts(
    run_dir: Path,
    request: str,
    max_attempts: int,
    attempt_fn: AttemptFn,
    attempts: list,
) -> str | None:
    """Run the loop. Returns the backend error detail if the model became unreachable
    (no counted attempt for it), else None."""
    previous = None
    for n in range(1, max_attempts + 1):
        messages = build_attempt_messages(request, previous)
        with open(run_dir / f"messages_{n}.json", "w", encoding="utf-8", newline="\n") as f:
            json.dump(messages, f, indent=2, ensure_ascii=False)
            f.write("\n")
        attempt_dir = run_dir / "attempts" / str(n)
        attempt_dir.mkdir(parents=True)
        result = attempt_fn(n, attempt_dir, messages)
        if result.category in NOT_AN_ATTEMPT:
            try:
                attempt_dir.rmdir()  # nothing was produced
            except OSError:
                pass
            return result.category_detail
        attempts.append(result)
        if result.category == "ok":
            return None
        previous = result
    return None
