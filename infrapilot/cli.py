"""Command line entry point: `infrapilot generate|eval|eval-summary ...`."""

from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

from infrapilot.backends import get_backend
from infrapilot.evaluation.harness import EvalRefused, run_eval
from infrapilot.evaluation.prompts import load_prompts, validate_prompt_set
from infrapilot.evaluation.summary import compare, format_summary
from infrapilot.pipeline import RunResult, run_generate


def exit_code_for(category: str) -> int:
    if category == "ok":
        return 0
    if category in ("backend_error", "internal_error"):
        return 2
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="infrapilot")
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate", help="turn an English request into Terraform and check it")
    gen.add_argument("request", help="what to build, in plain English")
    gen.add_argument("--backend", required=True, help="backend name from config/backends.yaml")
    gen.add_argument(
        "--no-plan", action="store_true", help="stop after validate; do not run terraform plan"
    )

    ev = sub.add_parser("eval", help="run the eval prompt set through the pipeline (calls the model)")
    ev.add_argument("--backend", required=True, help="backend name from config/backends.yaml")
    ev.add_argument(
        "--allow-dirty", action="store_true", help="run even if the git working tree is dirty"
    )
    ev.add_argument(
        "--only", help="comma-separated prompt ids, e.g. E01,M03 (the results are marked partial)"
    )

    summ = sub.add_parser("eval-summary", help="print one results directory, or compare two")
    summ.add_argument("dir", type=Path, help="a directory under eval/results/")
    summ.add_argument("dir2", type=Path, nargs="?", help="a second directory to compare against")
    return parser


def _fmt(value, spec: str = "") -> str:
    return "-" if value is None else format(value, spec)


def print_result(result: RunResult, do_plan: bool) -> None:
    meta = result.meta
    print(f"run dir:    {result.run_dir}")
    print(f"category:   {result.category}")
    if result.category != "ok":
        print(f"detail:     {meta['category_detail']}")
    print(f"model:      {_fmt(meta['model'])} (backend: {meta['backend']})")
    print(f"tokens:     {_fmt(meta['tokens_in'])} in / {_fmt(meta['tokens_out'])} out")
    latency = _fmt(meta["latency_s"], ".1f")
    print(f"latency:    {latency}{'' if latency == '-' else 's'}")

    warnings = meta["parse_warnings"]
    if warnings:
        print(f"parse warnings ({len(warnings)}):")
        for warning in warnings:
            print(f"  - {warning}")
    else:
        print("parse warnings: none")

    validate = meta["steps"].get("validate")
    if validate is None:
        print("validate:   not run")
    else:
        print(f"validate:   {validate['error_count']} error(s), {validate['warning_count']} warning(s)")
        for diag in meta["validate_diagnostics"][:3]:
            print(f"  - [{diag['severity']}] {diag['summary']}")

    plan = meta["steps"].get("plan")
    if plan is None:
        print("plan:       skipped (--no-plan)" if not do_plan else "plan:       not run")
    elif not plan["ok"]:
        print("plan:       failed")
    elif not plan["resource_changes"]:
        print("plan:       ok, no resource changes")
    else:
        print("plan:       ok")
        for address, _mode, actions in plan["resource_changes"]:
            print(f"  - {address}: {', '.join(actions)}")


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)


def _run_generate_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if not args.request.strip():
        parser.error("request must not be empty")

    try:
        backend = get_backend(args.backend)
    except (FileNotFoundError, ValueError) as exc:
        _stderr(f"error: {exc}")
        return 2

    do_plan = not args.no_plan
    try:
        result = run_generate(args.request, args.backend, do_plan=do_plan, backend=backend)
    except Exception:
        # run_generate already wrote meta.json (category internal_error); the run
        # folder is named in the traceback notes.
        traceback.print_exc()
        _stderr("error: internal error (see traceback above)")
        return 2

    print_result(result, do_plan)
    return exit_code_for(result.category)


def _run_eval_command(args: argparse.Namespace) -> int:
    only = None
    if args.only is not None:
        only = {part.strip() for part in args.only.split(",") if part.strip()}
    try:
        prompts = load_prompts()
        validate_prompt_set(prompts)
        results_dir = run_eval(
            args.backend, prompts, allow_dirty=args.allow_dirty, only=only
        )
    except (EvalRefused, ValueError, FileNotFoundError) as exc:
        _stderr(f"error: {exc}")
        return 2
    except KeyboardInterrupt as exc:
        _stderr("interrupted; a partial summary.json was written")
        for note in getattr(exc, "__notes__", []):
            _stderr(note)
        return 130

    print()
    print(format_summary(results_dir))
    return 0


def _run_eval_summary_command(args: argparse.Namespace) -> int:
    try:
        if args.dir2 is None:
            text = format_summary(args.dir)
        else:
            text = compare(args.dir, args.dir2)
    except (FileNotFoundError, ValueError) as exc:
        _stderr(f"error: {exc}")
        return 2
    except KeyError as exc:
        _stderr(f"error: results are missing the field {exc} (not an eval results directory?)")
        return 2
    print(text)
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Terraform messages may hold characters the Windows console encoding lacks.
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "eval":
        return _run_eval_command(args)
    if args.command == "eval-summary":
        return _run_eval_summary_command(args)
    return _run_generate_command(args, parser)


if __name__ == "__main__":
    sys.exit(main())
