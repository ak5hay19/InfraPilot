"""Harness, summary and eval CLI tests. No terraform, no model, no AWS: run_fn is a fake
that returns RunResult objects pointing at plan.json files written under tmp_path."""

import hashlib
import json
import re

import pytest

from infrapilot import cli
from infrapilot.backends import get_backend
from infrapilot.evaluation import harness
from infrapilot.evaluation.harness import EvalRefused, run_eval
from infrapilot.evaluation.prompts import EvalPrompt, PlanCheck
from infrapilot.evaluation.summary import compare, format_summary, load_results
from infrapilot.pipeline import RunResult

ROW_FIELDS = {
    "prompt_id", "difficulty", "seen_in_phase2", "run_id", "category", "category_detail",
    "retried", "excluded", "parse_ok", "validate_ok", "validate_clean", "plan_ok",
    "static_ok", "static_correct", "resources_ok", "failed_checks", "attempts",
    "tokens_in", "tokens_out", "latency_s", "cost_usd", "total_duration_s",
    "first_category", "final_category", "blocked_by", "guard_ok", "scan_ok",
    "cost_usd_month", "review_missing", "review_extra",
}  # fmt: skip
SUMMARY_FIELDS = {
    "started_at", "finished_at", "complete", "partial", "git_commit", "git_dirty",
    "prompts_sha256", "system_prompt_sha256s", "backend", "model", "backend_config",
    "n_prompts", "n_excluded", "categories", "by_difficulty", "median_latency_s",
    "tokens_in_total", "tokens_out_total", "max_attempts", "mean_attempts",
}  # fmt: skip

NAMED = PlanCheck(id="named", types=("aws_sns_topic",), attrs={"name": "good"}, matches={}, references=None)


def make_prompt(pid, difficulty, seen=False):
    return EvalPrompt(
        id=pid,
        difficulty=difficulty,
        seen_in_phase2=seen,
        request=f"request for {pid}",
        expected_resources={"aws_sns_topic": 1},
        behaviours=("something",),
        plan_checks=(NAMED,),
    )


PROMPTS = [
    make_prompt("E01", "easy"),
    make_prompt("E02", "easy", seen=True),
    make_prompt("M01", "medium"),
    make_prompt("M02", "medium"),
    make_prompt("H01", "hard"),
]


def plan_with_topic(name):
    return {
        "resource_changes": [
            {
                "address": "aws_sns_topic.t",
                "mode": "managed",
                "type": "aws_sns_topic",
                "change": {"after": {"name": name}},
            }
        ]
    }


class FakeRun:
    """script maps a prompt id to a list of outcomes, used one per call.

    An outcome is a category string, a (category, plan) pair where plan is "good", "bad",
    "garbage" or None (no plan.json), or an exception to raise. Unscripted prompts are ok/good.
    """

    def __init__(self, tmp_path, script=None, system_sha="sys-1"):
        self.root = tmp_path / "fake-runs"
        self.script = {pid: list(outcomes) for pid, outcomes in (script or {}).items()}
        self.system_sha = system_sha
        self.calls = []
        self.max_attempts_seen = []

    def __call__(self, request, backend_name, do_plan=True, max_attempts=1):
        self.calls.append((request, backend_name, do_plan))
        self.max_attempts_seen.append(max_attempts)
        pid = request.removeprefix("request for ")
        queue = self.script.get(pid)
        outcome = queue.pop(0) if queue else ("ok", "good")
        if isinstance(outcome, BaseException):
            raise outcome
        category, plan = (outcome, "good" if outcome == "ok" else None) if isinstance(outcome, str) else outcome

        run_dir = self.root / f"run-{len(self.calls):03d}"
        run_dir.mkdir(parents=True)
        if plan == "garbage":
            (run_dir / "plan.json").write_text("{not json", encoding="utf-8")
        elif plan is not None:
            (run_dir / "plan.json").write_text(
                json.dumps(plan_with_topic("good" if plan == "good" else "bad")), encoding="utf-8"
            )
        meta = {
            "run_id": run_dir.name,
            "category": category,
            "category_detail": None if category == "ok" else f"{category} detail",
            "model": "fake-model",
            "tokens_in": 10,
            "tokens_out": 20,
            "latency_s": 1.5,
            "cost_usd": 0.0,
            "validate_clean": category in ("plan_error", "ok"),
            "system_prompt_sha256": self.system_sha,
            "total_duration_s": 2.0,
        }
        return RunResult(run_dir=run_dir, category=category, meta=meta)


@pytest.fixture
def git(monkeypatch):
    monkeypatch.setattr(harness, "_git_dirty", lambda: False)
    monkeypatch.setattr(harness, "_git_commit", lambda: "abc1234")


@pytest.fixture
def prompts_file(tmp_path):
    path = tmp_path / "prompts.yaml"
    path.write_text("prompts: []\n", encoding="utf-8")
    return path


def do_run(tmp_path, prompts_file, script=None, name="results", prompts=None, system_sha="sys-1", **kwargs):
    fake = FakeRun(tmp_path / name, script, system_sha)
    out = run_eval(
        "local",
        PROMPTS if prompts is None else prompts,
        results_root=tmp_path / name / "out",
        run_fn=fake,
        prompts_path=prompts_file,
        **kwargs,
    )
    return out, fake


def read_rows(results_dir):
    lines = (results_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def read_summary(results_dir):
    return json.loads((results_dir / "summary.json").read_text(encoding="utf-8"))


def by_id(results_dir):
    return {row["prompt_id"]: row for row in read_rows(results_dir)}


# ---- refusing to start ---------------------------------------------------


def test_dirty_tree_is_refused(tmp_path, prompts_file, monkeypatch, git):
    monkeypatch.setattr(harness, "_git_dirty", lambda: True)
    fake = FakeRun(tmp_path)
    with pytest.raises(EvalRefused, match="working tree is dirty; commit first or pass --allow-dirty"):
        run_eval("local", PROMPTS, results_root=tmp_path / "r", run_fn=fake, prompts_path=prompts_file)
    assert fake.calls == []
    assert not (tmp_path / "r").exists() or not list((tmp_path / "r").iterdir())


def test_unknown_git_state_is_refused_with_its_own_message(tmp_path, prompts_file, monkeypatch, git):
    monkeypatch.setattr(harness, "_git_dirty", lambda: None)
    with pytest.raises(EvalRefused, match="cannot tell whether the working tree is clean"):
        do_run(tmp_path, prompts_file)


def test_allow_dirty_runs_and_marks_the_dir(tmp_path, prompts_file, monkeypatch, git):
    monkeypatch.setattr(harness, "_git_dirty", lambda: True)
    out, fake = do_run(tmp_path, prompts_file, allow_dirty=True)
    assert out.name.endswith("-abc1234-dirty")
    assert read_summary(out)["git_dirty"] is True
    assert len(fake.calls) == len(PROMPTS)


def test_allow_dirty_also_passes_when_git_state_is_unknown(tmp_path, prompts_file, monkeypatch, git):
    monkeypatch.setattr(harness, "_git_dirty", lambda: None)
    out, _ = do_run(tmp_path, prompts_file, allow_dirty=True)
    assert not out.name.endswith("-dirty")
    assert read_summary(out)["git_dirty"] is None


def test_unknown_only_id_raises_before_any_run(tmp_path, prompts_file, git):
    fake = FakeRun(tmp_path)
    with pytest.raises(ValueError, match="NOPE"):
        run_eval("local", PROMPTS, results_root=tmp_path / "r", only={"E01", "NOPE"}, run_fn=fake,
                 prompts_path=prompts_file)  # fmt: skip
    assert fake.calls == []
    assert not (tmp_path / "r").exists()


def test_empty_only_is_an_error(tmp_path, prompts_file, git):
    with pytest.raises(ValueError, match="at least one"):
        do_run(tmp_path, prompts_file, only=set())


def test_unknown_backend_raises_before_any_run(tmp_path, prompts_file, git):
    fake = FakeRun(tmp_path)
    with pytest.raises(ValueError, match="Unknown backend"):
        run_eval("nope", PROMPTS, results_root=tmp_path / "r", run_fn=fake, prompts_path=prompts_file)
    assert fake.calls == []


# ---- running -------------------------------------------------------------


def test_run_fn_called_in_file_order_with_plan_on(tmp_path, prompts_file, git):
    _, fake = do_run(tmp_path, prompts_file)
    assert fake.calls == [(p.request, "local", True) for p in PROMPTS]


def test_only_runs_the_chosen_prompts_in_file_order(tmp_path, prompts_file, git):
    out, fake = do_run(tmp_path, prompts_file, only={"M02", "E01"})
    assert [c[0] for c in fake.calls] == ["request for E01", "request for M02"]
    assert [r["prompt_id"] for r in read_rows(out)] == ["E01", "M02"]


def test_retry_once_then_success(tmp_path, prompts_file, git):
    out, fake = do_run(tmp_path, prompts_file, script={"E01": ["backend_error", "ok"]})
    row = by_id(out)["E01"]
    assert row["retried"] is True
    assert row["excluded"] is False
    assert row["category"] == "ok"
    assert row["static_correct"] is True
    assert sum(1 for c in fake.calls if c[0] == "request for E01") == 2


def test_other_failures_are_not_retried(tmp_path, prompts_file, git):
    out, fake = do_run(tmp_path, prompts_file, script={"E01": ["validate_error"]})
    assert by_id(out)["E01"]["retried"] is False
    assert sum(1 for c in fake.calls if c[0] == "request for E01") == 1


def test_retry_once_then_fail_is_excluded(tmp_path, prompts_file, git):
    out, fake = do_run(tmp_path, prompts_file, script={"E01": ["backend_error", "internal_error"]})
    row = by_id(out)["E01"]
    assert row["retried"] is True
    assert row["excluded"] is True
    assert row["category"] == "internal_error"
    assert sum(1 for c in fake.calls if c[0] == "request for E01") == 2  # one retry, not more
    for key in ("parse_ok", "validate_ok", "plan_ok", "validate_clean", "static_ok",
                "static_correct", "resources_ok", "failed_checks"):  # fmt: skip
        assert row[key] is None, key
    summary = read_summary(out)
    assert summary["n_excluded"] == 1
    assert summary["by_difficulty"]["easy"]["excluded"] == 1


def test_run_fn_raising_counts_as_internal_error_and_is_retried(tmp_path, prompts_file, git):
    out, _ = do_run(tmp_path, prompts_file, script={"E01": [RuntimeError("boom"), "ok"]})
    row = by_id(out)["E01"]
    assert (row["retried"], row["excluded"], row["category"]) == (True, False, "ok")
    assert row["category_detail"] is None


def test_run_fn_raising_twice_is_excluded_and_the_run_goes_on(tmp_path, prompts_file, git):
    errors = [RuntimeError("boom"), ValueError("again")]
    out, _ = do_run(tmp_path, prompts_file, script={"E01": errors})
    rows = by_id(out)
    assert rows["E01"]["excluded"] is True
    assert rows["E01"]["category"] == "internal_error"
    assert rows["E01"]["category_detail"] == repr(errors[1])
    assert rows["E01"]["run_id"] is None
    assert len(rows) == len(PROMPTS)
    assert read_summary(out)["complete"] is True


@pytest.mark.parametrize(
    "category, parse, validate, plan",
    [
        ("parse_error", False, False, False),
        ("truncated", False, False, False),
        ("provider_block_written", False, False, False),
        ("init_error", True, False, False),
        ("validate_error", True, False, False),
        ("plan_error", True, True, False),
        ("ok", True, True, True),
    ],
)
def test_category_ladder(tmp_path, prompts_file, git, category, parse, validate, plan):
    out, _ = do_run(tmp_path, prompts_file, script={"E01": [category]})
    row = by_id(out)["E01"]
    assert (row["parse_ok"], row["validate_ok"], row["plan_ok"]) == (parse, validate, plan)
    assert row["excluded"] is False
    assert row["static_correct"] is plan  # only an ok run can be static-correct
    if not plan:
        assert row["static_ok"] is None
        assert row["failed_checks"] is None


def test_static_correct_for_a_passing_and_a_failing_plan(tmp_path, prompts_file, git):
    script = {"E01": [("ok", "good")], "E02": [("ok", "bad")]}
    out, _ = do_run(tmp_path, prompts_file, script=script)
    good, bad = by_id(out)["E01"], by_id(out)["E02"]
    assert (good["static_correct"], good["static_ok"], good["resources_ok"]) == (True, True, True)
    assert good["failed_checks"] == []
    assert (bad["static_correct"], bad["static_ok"], bad["resources_ok"]) == (False, False, True)
    assert bad["failed_checks"] == ["named"]
    assert bad["plan_ok"] is True


def test_unreadable_or_missing_plan_json_cannot_pass(tmp_path, prompts_file, git):
    script = {"E01": [("ok", "garbage")], "E02": [("ok", None)]}
    out, _ = do_run(tmp_path, prompts_file, script=script)
    garbage, missing = by_id(out)["E01"], by_id(out)["E02"]
    assert garbage["static_correct"] is False
    assert garbage["resources_ok"] is False
    assert missing["static_correct"] is False
    assert missing["static_ok"] is None


def test_jsonl_has_one_complete_row_per_prompt(tmp_path, prompts_file, git):
    out, _ = do_run(tmp_path, prompts_file)
    rows = read_rows(out)
    assert [r["prompt_id"] for r in rows] == [p.id for p in PROMPTS]
    for row, prompt in zip(rows, PROMPTS):
        assert set(row) == ROW_FIELDS
        assert row["difficulty"] == prompt.difficulty
        assert row["seen_in_phase2"] is prompt.seen_in_phase2
        assert row["attempts"] == 1
        assert (row["tokens_in"], row["tokens_out"], row["latency_s"], row["cost_usd"]) == (10, 20, 1.5, 0.0)
        assert row["total_duration_s"] == 2.0
        assert row["run_id"].startswith("run-")


def test_progress_line_per_prompt(tmp_path, prompts_file, git, capsys):
    do_run(tmp_path, prompts_file, script={"M01": ["validate_error"], "M02": ["backend_error", "backend_error"]})
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == len(PROMPTS)
    assert re.fullmatch(r"\[01/05\] E01 easy    ok {14}static=yes  \d+\.\ds", lines[0])
    assert re.fullmatch(r"\[03/05\] M01 medium  validate_error  static=no  \d+\.\ds", lines[2])
    assert "backend_error" in lines[3] and "(excluded)" in lines[3]


# ---- summary.json --------------------------------------------------------


def test_summary_fields_and_counts(tmp_path, prompts_file, git):
    script = {
        "E02": ["validate_error"],
        "M01": [("ok", "bad")],
        "M02": ["backend_error", "backend_error"],
        "H01": ["plan_error"],
    }
    out, _ = do_run(tmp_path, prompts_file, script=script)
    summary = read_summary(out)
    assert set(summary) == SUMMARY_FIELDS
    assert summary["complete"] is True
    assert summary["partial"] is False
    assert summary["git_commit"] == "abc1234"
    assert summary["git_dirty"] is False
    assert summary["prompts_sha256"] == hashlib.sha256(prompts_file.read_bytes()).hexdigest()
    assert summary["system_prompt_sha256s"] == ["sys-1"]
    assert summary["backend"] == "local"
    assert summary["model"] == "fake-model"
    assert summary["backend_config"] == get_backend("local").config
    assert summary["n_prompts"] == 5
    assert summary["n_excluded"] == 1
    assert summary["categories"] == {"ok": 2, "validate_error": 1, "backend_error": 1, "plan_error": 1}
    assert summary["median_latency_s"] == 1.5
    assert summary["tokens_in_total"] == 50 and summary["tokens_out_total"] == 100
    assert summary["by_difficulty"] == {
        "easy": {"n": 2, "excluded": 0, "parse_ok": 2, "validate_ok": 1, "plan_ok": 1,
                 "first_plan_ok": 1, "gates_ok": 1, "validate_clean": 1, "static_correct": 1},
        "medium": {"n": 2, "excluded": 1, "parse_ok": 1, "validate_ok": 1, "plan_ok": 1,
                   "first_plan_ok": 1, "gates_ok": 1, "validate_clean": 1, "static_correct": 0},
        "hard": {"n": 1, "excluded": 0, "parse_ok": 1, "validate_ok": 1, "plan_ok": 0,
                 "first_plan_ok": 0, "gates_ok": 0, "validate_clean": 1, "static_correct": 0},
    }  # fmt: skip


def test_system_prompt_shas_are_a_sorted_set(tmp_path, prompts_file, git):
    fake = FakeRun(tmp_path)
    original = fake.__call__

    def alternating(request, backend_name, do_plan=True, max_attempts=1):
        result = original(request, backend_name, do_plan, max_attempts)
        fake.system_sha = "sys-2" if fake.system_sha == "sys-1" else "sys-1"
        return result

    out = run_eval("local", PROMPTS, results_root=tmp_path / "r", run_fn=alternating, prompts_path=prompts_file)
    assert read_summary(out)["system_prompt_sha256s"] == ["sys-1", "sys-2"]


def test_keyboard_interrupt_writes_an_incomplete_summary_and_reraises(tmp_path, prompts_file, git):
    script = {"M01": [KeyboardInterrupt()]}
    with pytest.raises(KeyboardInterrupt) as info:
        do_run(tmp_path, prompts_file, script=script)
    (out,) = list((tmp_path / "results" / "out").iterdir())
    assert any(str(out) in note for note in info.value.__notes__)
    summary = read_summary(out)
    assert summary["complete"] is False
    assert summary["n_prompts"] == 2
    assert [r["prompt_id"] for r in read_rows(out)] == ["E01", "E02"]
    assert summary["by_difficulty"]["easy"]["n"] == 2


# ---- results directory naming -------------------------------------------


@pytest.mark.parametrize(
    "dirty, only, suffix",
    [(False, None, ""), (True, None, "-dirty"), (False, {"E01"}, "-partial"), (True, {"E01"}, "-dirty-partial")],
)
def test_results_dir_name(tmp_path, prompts_file, monkeypatch, git, dirty, only, suffix):
    monkeypatch.setattr(harness, "_git_dirty", lambda: dirty)
    out, _ = do_run(tmp_path, prompts_file, allow_dirty=True, only=only)
    assert re.fullmatch(r"\d{8}-\d{6}-local-abc1234" + suffix, out.name)
    assert out.parent == tmp_path / "results" / "out"
    assert read_summary(out)["partial"] is (only is not None)


def test_an_existing_results_dir_is_never_overwritten(tmp_path, prompts_file, monkeypatch, git):
    monkeypatch.setattr(harness, "_results_dir_name", lambda *a, **k: "fixed-name")
    first, _ = do_run(tmp_path, prompts_file)
    before = (first / "results.jsonl").read_text(encoding="utf-8")
    with pytest.raises(EvalRefused, match="already exists"):
        do_run(tmp_path, prompts_file, script={"E01": ["parse_error"]})
    assert (first / "results.jsonl").read_text(encoding="utf-8") == before


# ---- summary.py ----------------------------------------------------------


@pytest.fixture
def two_runs(tmp_path, prompts_file, git):
    a, _ = do_run(tmp_path, prompts_file, name="a")
    b, _ = do_run(
        tmp_path,
        prompts_file,
        name="b",
        script={
            "E02": ["validate_error"],
            "M01": ["validate_error"],
            "M02": ["backend_error", "backend_error"],
        },
    )
    return a, b


def test_load_results_returns_summary_and_rows(two_runs):
    summary, rows = load_results(two_runs[0])
    assert summary["backend"] == "local"
    assert len(rows) == 5


def test_load_results_on_a_missing_dir(tmp_path):
    with pytest.raises(FileNotFoundError, match="summary.json"):
        load_results(tmp_path / "nothing")


def test_format_summary(two_runs):
    text = format_summary(two_runs[1])
    lines = text.splitlines()
    assert lines[0] == "backend: local | model: fake-model | commit: abc1234 | dirty: no | complete: yes"
    row = {line.split()[0]: line for line in lines if line.split()[:1] and line.split()[0] in
           ("easy", "medium", "hard", "all")}  # fmt: skip
    assert "1/2 (50%)" in row["easy"]  # E02 fails validate
    assert "0/1 (0%)" in row["medium"]  # M01 fails validate; M02 is out of the denominator
    assert "1/1 (100%)" in row["hard"]
    assert "2/4 (50%)" in row["all"]
    assert "categories: ok=2, validate_error=2, backend_error=1" in text
    assert "excluded: 1 of 5" in text


def test_compare_agreement_and_changes(two_runs):
    a, b = two_runs
    text = compare(a, b)
    # E01, E02, M01 and H01 are in both runs and not excluded (M02 is excluded in B).
    # E02 and M01 went from ok to validate_error, so 2 of the 4 agree.
    assert "category agreement: 2/4 (50%)" in text
    assert "E02: ok -> validate_error" in text
    assert "M01: ok -> validate_error" in text
    assert "M02" not in text.split("category agreement")[1]  # excluded in B
    assert "WARNING" not in text


def test_compare_shows_both_tables_and_the_mean(two_runs):
    text = compare(*two_runs)
    plan_block = text.split("plan-valid\n")[1].split("\n\n")[0]
    easy = next(line for line in plan_block.splitlines() if line.startswith("easy"))
    assert "2/2 (100%)" in easy and "1/2 (50%)" in easy and easy.rstrip().endswith("75%")
    assert "static-correct" in text


def test_compare_warns_when_prompt_sets_differ(tmp_path, prompts_file, git):
    other = tmp_path / "other.yaml"
    other.write_text("prompts: []\n# edited\n", encoding="utf-8")
    a, _ = do_run(tmp_path, prompts_file, name="a")
    b, _ = do_run(tmp_path, other, name="b")
    text = compare(a, b)
    assert "WARNING: prompts_sha256 differs" in text
    assert "system_prompt_sha256s" not in text


def test_compare_warns_when_system_prompts_differ(tmp_path, prompts_file, git):
    a, _ = do_run(tmp_path, prompts_file, name="a")
    b, _ = do_run(tmp_path, prompts_file, name="b", system_sha="sys-other")
    text = compare(a, b)
    assert "WARNING: system_prompt_sha256s differ" in text
    assert "prompts_sha256" not in text


def test_compare_warns_about_partial_and_incomplete_runs(tmp_path, prompts_file, git):
    a, _ = do_run(tmp_path, prompts_file, name="a")
    b, _ = do_run(tmp_path, prompts_file, name="b", only={"E01", "E02"})
    with pytest.raises(KeyboardInterrupt):
        do_run(tmp_path, prompts_file, name="c", script={"M01": [KeyboardInterrupt()]})
    (c,) = list((tmp_path / "c" / "out").iterdir())
    text = compare(a, b)
    assert "WARNING: run B is partial" in text and "run A" not in text
    text = compare(a, c)
    assert "WARNING: run B is incomplete" in text


# ---- CLI -----------------------------------------------------------------


def test_cli_eval_summary_one_dir(two_runs, capsys):
    assert cli.main(["eval-summary", str(two_runs[0])]) == 0
    assert capsys.readouterr().out.strip() == format_summary(two_runs[0])


def test_cli_eval_summary_two_dirs(two_runs, capsys):
    assert cli.main(["eval-summary", str(two_runs[0]), str(two_runs[1])]) == 0
    assert capsys.readouterr().out.strip() == compare(*two_runs)


def test_cli_eval_summary_bad_dir(tmp_path, capsys):
    assert cli.main(["eval-summary", str(tmp_path)]) == 2
    assert "summary.json" in capsys.readouterr().err


def test_cli_eval_passes_flags_and_prints_the_summary(two_runs, monkeypatch, capsys):
    seen = {}

    def fake_run_eval(backend, prompts, **kwargs):
        seen.update(backend=backend, n=len(prompts), **kwargs)
        return two_runs[0]

    monkeypatch.setattr(cli, "run_eval", fake_run_eval)
    code = cli.main(["eval", "--backend", "local", "--allow-dirty", "--only", " E01, M03 ,"])
    assert code == 0
    assert seen == {"backend": "local", "n": 30, "allow_dirty": True, "only": {"E01", "M03"}, "max_attempts": 1}
    assert "plan-valid" in capsys.readouterr().out


def test_cli_eval_without_flags(two_runs, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli, "run_eval", lambda b, p, **kw: seen.update(kw) or two_runs[0])
    assert cli.main(["eval", "--backend", "local"]) == 0
    assert seen == {"allow_dirty": False, "only": None, "max_attempts": 1}


def test_cli_eval_refuses_a_dirty_tree_with_exit_2(monkeypatch, capsys):
    monkeypatch.setattr(harness, "_git_dirty", lambda: True)
    assert cli.main(["eval", "--backend", "local"]) == 2
    assert "working tree is dirty" in capsys.readouterr().err


def test_cli_eval_unknown_only_id_exits_2(monkeypatch, capsys):
    monkeypatch.setattr(harness, "_git_dirty", lambda: False)
    assert cli.main(["eval", "--backend", "local", "--only", "E01,NOPE"]) == 2
    assert "NOPE" in capsys.readouterr().err


def test_cli_eval_unknown_backend_exits_2(capsys):
    assert cli.main(["eval", "--backend", "no-such-backend"]) == 2
    assert "no-such-backend" in capsys.readouterr().err


def test_cli_eval_interrupt_exits_130(monkeypatch, capsys):
    def interrupted(*args, **kwargs):
        exc = KeyboardInterrupt()
        exc.add_note("results dir: somewhere")
        raise exc

    monkeypatch.setattr(cli, "run_eval", interrupted)
    assert cli.main(["eval", "--backend", "local"]) == 130
    assert "results dir: somewhere" in capsys.readouterr().err


@pytest.mark.parametrize("request_text", ["", "   "])
def test_generate_still_rejects_an_empty_request(monkeypatch, request_text):
    def must_not_run(*args, **kwargs):
        raise AssertionError("run_generate must not be called")

    monkeypatch.setattr(cli, "run_generate", must_not_run)
    with pytest.raises(SystemExit) as info:
        cli.main(["generate", request_text, "--backend", "local"])
    assert info.value.code == 2


def test_generate_still_runs(tmp_path, monkeypatch, capsys):
    meta = {
        "model": "m", "backend": "local", "tokens_in": 1, "tokens_out": 2, "latency_s": 0.5,
        "parse_warnings": [], "steps": {}, "validate_diagnostics": [], "category_detail": None,
    }  # fmt: skip
    calls = []

    def fake_generate(request, backend_name, do_plan, backend, max_attempts, gates):
        calls.append((request, backend_name, do_plan, max_attempts, gates))
        return RunResult(run_dir=tmp_path, category="ok", meta=meta)

    monkeypatch.setattr(cli, "run_generate", fake_generate)
    assert cli.main(["generate", "an S3 bucket", "--backend", "local", "--no-plan"]) == 0
    assert calls == [("an S3 bucket", "local", False, 3, True)]
    assert "category:   ok" in capsys.readouterr().out


# ---- Phase 4: attempts, gates, first-attempt vs final ----------------------------


def attempts_meta(categories, best, review=None, scan=None, guard=None, cost=None):
    records = [
        {"n": i, "category": c, "blocked_by": None if c == "ok" else c,
         "scan": scan if i == best else None, "guard": guard if i == best else None,
         "cost": cost if i == best else None}
        for i, c in enumerate(categories, start=1)
    ]  # fmt: skip
    return {"attempt_count": len(categories), "best_attempt": best, "attempts": records, "review": review}


class FakeRetryRun(FakeRun):
    """Like FakeRun, but each outcome also carries extra meta (the attempts of the run)."""

    def __init__(self, tmp_path, extra):
        super().__init__(tmp_path)
        self.extra = extra

    def __call__(self, request, backend_name, do_plan=True, max_attempts=1):
        result = super().__call__(request, backend_name, do_plan, max_attempts)
        pid = request.removeprefix("request for ")
        result.meta.update(self.extra.get(pid, {}))
        return result


def retry_eval(tmp_path, prompts_file, extra, max_attempts=3, script=None):
    fake = FakeRetryRun(tmp_path / "rr", extra)
    if script:
        fake.script = {k: list(v) for k, v in script.items()}
    out = run_eval("local", PROMPTS, results_root=tmp_path / "rr" / "out", run_fn=fake,
                   prompts_path=prompts_file, max_attempts=max_attempts)
    return out, fake


def test_max_attempts_is_passed_to_run_fn_and_named_in_the_dir(tmp_path, prompts_file, git):
    out, fake = retry_eval(tmp_path, prompts_file, {}, max_attempts=3)
    assert set(fake.max_attempts_seen) == {3}
    assert out.name.endswith("-abc1234-a3")
    assert read_summary(out)["max_attempts"] == 3


def test_default_max_attempts_is_one_and_the_dir_has_no_suffix(tmp_path, prompts_file, git):
    out, fake = do_run(tmp_path, prompts_file)
    assert set(fake.max_attempts_seen) == {1}
    assert not re.search(r"-a\d+$", out.name)
    assert read_summary(out)["max_attempts"] == 1


def test_suffix_comes_after_partial_marker(tmp_path, prompts_file, git):
    fake = FakeRun(tmp_path / "x")
    out = run_eval("local", PROMPTS, results_root=tmp_path / "x" / "o", run_fn=fake, prompts_path=prompts_file,
                   only={"E01"}, max_attempts=2)
    assert out.name.endswith("-partial-a2")


def test_max_attempts_below_one_is_refused(tmp_path, prompts_file, git):
    with pytest.raises(ValueError):
        retry_eval(tmp_path, prompts_file, {}, max_attempts=0)


def test_row_records_attempts_first_and_final_category_and_blocked_by(tmp_path, prompts_file, git):
    extra = {
        "E01": attempts_meta(["validate_error", "guard_blocked", "ok"], best=3,
                             guard={"ok": True, "violations": 0, "notes": 1},
                             scan={"status": "ok", "findings": 2, "blocking": 0},
                             cost={"status": "ok", "monthly_usd": 1.25},
                             review={"status": "ok", "missing": ["a DLQ"], "extra": ["aws_x.y"]}),
        "E02": attempts_meta(["plan_error"], best=1),
    }
    out, _ = retry_eval(tmp_path, prompts_file, extra, script={"E02": ["plan_error"]})
    rows = by_id(out)
    e01 = rows["E01"]
    assert e01["attempts"] == 3 and e01["first_category"] == "validate_error"
    assert e01["final_category"] == e01["category"] == "ok"
    assert e01["blocked_by"] == ["validate_error", "guard_blocked", None]
    assert (e01["guard_ok"], e01["scan_ok"], e01["cost_usd_month"]) == (True, True, 1.25)
    assert (e01["review_missing"], e01["review_extra"]) == (["a DLQ"], ["aws_x.y"])
    e02 = rows["E02"]
    assert e02["attempts"] == 1 and e02["first_category"] == "plan_error"
    assert (e02["guard_ok"], e02["scan_ok"], e02["cost_usd_month"], e02["review_missing"]) == (None, None, None, None)
    m01 = rows["M01"]  # no attempts info in meta: single attempt, first == final
    assert m01["attempts"] == 1 and m01["first_category"] == "ok" and m01["blocked_by"] == []


def test_blocked_scan_and_failed_review_fields(tmp_path, prompts_file, git):
    extra = {"E01": attempts_meta(["scan_blocked"], best=1,
                                   scan={"status": "ok", "findings": 3, "blocking": 2},
                                   guard={"ok": False, "violations": 1, "notes": 0},
                                   cost={"status": "skipped", "monthly_usd": None},
                                   review={"status": "error", "review_error": "bad"})}
    out, _ = retry_eval(tmp_path, prompts_file, extra, script={"E01": [("scan_blocked", "good")]})
    row = by_id(out)["E01"]
    assert (row["scan_ok"], row["guard_ok"], row["cost_usd_month"]) == (False, False, None)
    assert row["review_missing"] is None
    # a guard/scan-blocked run still has a valid plan, and is still scored on it
    assert row["plan_ok"] is True and row["parse_ok"] and row["validate_ok"] and row["static_correct"] is True


def test_summary_first_final_and_gates_by_difficulty(tmp_path, prompts_file, git):
    extra = {
        "E01": attempts_meta(["validate_error", "ok"], best=2),
        "E02": attempts_meta(["ok"], best=1),
        "M01": attempts_meta(["plan_error", "guard_blocked", "guard_blocked"], best=3),
    }
    script = {"E01": [("ok", "good")], "M01": [("guard_blocked", "good")]}
    out, _ = retry_eval(tmp_path, prompts_file, extra, script=script)
    summary = read_summary(out)
    easy, medium = summary["by_difficulty"]["easy"], summary["by_difficulty"]["medium"]
    assert (easy["first_plan_ok"], easy["plan_ok"], easy["gates_ok"]) == (1, 2, 2)
    assert (medium["first_plan_ok"], medium["plan_ok"], medium["gates_ok"]) == (1, 2, 1)  # M01: plan_error first, then plan-valid but blocked; M02 is ok
    assert summary["max_attempts"] == 3
    assert summary["mean_attempts"] == round((2 + 1 + 3 + 1 + 1) / 5, 3)


def test_format_summary_shows_first_attempt_and_final_with_retries(tmp_path, prompts_file, git):
    extra = {"E01": attempts_meta(["validate_error", "ok"], best=2)}
    out, _ = retry_eval(tmp_path, prompts_file, extra)
    text = format_summary(out)
    assert "plan-valid (1st attempt)" in text and "plan-valid (final)" in text
    assert "gates-passed" in text and "max attempts: 3" in text and "mean attempts used:" in text


def test_format_summary_single_attempt_has_no_first_attempt_column(tmp_path, prompts_file, git):
    out, _ = do_run(tmp_path, prompts_file)
    text = format_summary(out)
    assert "1st attempt" not in text and "plan-valid " in text


def write_old_results(root, name="old"):
    """A results dir in the Phase 3 format: no attempts fields, no max_attempts."""
    d = root / name
    d.mkdir(parents=True)
    levels = {
        "easy": {"n": 10, "excluded": 0, "parse_ok": 10, "validate_ok": 4, "plan_ok": 3, "validate_clean": 1, "static_correct": 3},
        "medium": {"n": 12, "excluded": 0, "parse_ok": 12, "validate_ok": 3, "plan_ok": 3, "validate_clean": 3, "static_correct": 0},
        "hard": {"n": 8, "excluded": 0, "parse_ok": 8, "validate_ok": 2, "plan_ok": 2, "validate_clean": 2, "static_correct": 0},
    }  # fmt: skip
    summary = {
        "started_at": "x", "finished_at": "y", "complete": True, "partial": False, "git_commit": "317cb46",
        "git_dirty": False, "prompts_sha256": "p", "system_prompt_sha256s": ["s"], "backend": "local",
        "model": "qwen3:8b", "backend_config": {}, "n_prompts": 30, "n_excluded": 0,
        "categories": {"ok": 8}, "by_difficulty": levels, "median_latency_s": 1.0,
        "tokens_in_total": 1, "tokens_out_total": 2,
    }  # fmt: skip
    (d / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (d / "results.jsonl").write_text(
        json.dumps({"prompt_id": "E01", "category": "ok", "excluded": False}) + "\n", encoding="utf-8"
    )
    return d


def test_old_results_dir_loads_and_formats(tmp_path):
    old = write_old_results(tmp_path)
    text = format_summary(old)
    assert "3/10 (30%)" in text and "gates-passed" not in text and "1st attempt" not in text
    summary, rows = load_results(old)
    assert "max_attempts" not in summary and rows[0]["prompt_id"] == "E01"


def test_compare_old_with_new_shows_both_and_na(tmp_path, prompts_file, git):
    old = write_old_results(tmp_path)
    extra = {"E01": attempts_meta(["validate_error", "ok"], best=2)}
    new, _ = retry_eval(tmp_path, prompts_file, extra)
    text = compare(old, new)
    assert "plan-valid, first attempt" in text and "plan-valid, final" in text
    assert "gates-passed" in text and "n/a" in text
    assert "max attempts: A=1, B=3" in text


def test_compare_two_old_results_keeps_the_old_layout(tmp_path):
    a, b = write_old_results(tmp_path, "a"), write_old_results(tmp_path, "b")
    text = compare(a, b)
    assert "plan-valid\n" in text and "first attempt" not in text and "gates-passed" not in text


def test_cli_eval_max_attempts_flag(monkeypatch, two_runs):
    seen = {}
    monkeypatch.setattr(cli, "run_eval", lambda b, p, **kw: seen.update(kw) or two_runs[0])
    assert cli.main(["eval", "--backend", "local", "--max-attempts", "3"]) == 0
    assert seen["max_attempts"] == 3
