"""Airlock command-line interface."""

from __future__ import annotations

import argparse
import sys
import sqlite3
import subprocess
from pathlib import Path

from airlock.adapters import ClaudeAdapter, CodexAdapter, ProviderError
from airlock.git_workspace import GitWorkspaceError
from airlock.capabilities import REGISTRY
from airlock.inventory import encode, strict_json, validate_plan
from airlock.journal import Halt, cancel, inspect_checkpoint
from airlock.planned import planned_review
from airlock.planned_provider import LocalProvider
from airlock.run_store import RunStoreIntegrityError
from airlock.models import ReviewResult, Verdict
from airlock.repair import repair_repository
from airlock.review import ReviewerMutationError, review_repository


EXIT_APPROVED = 0
EXIT_REJECTED = 1
EXIT_BLOCKED = 2
EXIT_ERROR = 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="airlock",
        description="Terminal-first cross-agent coding review",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    review = subcommands.add_parser("review", help="review current Git changes")
    review.add_argument("--reviewer", choices=("claude", "codex"))
    review.add_argument(
        "--task",
        default=None,
        help="task or acceptance criteria the changes should satisfy",
    )
    review.add_argument("--cwd", type=Path, default=Path.cwd())
    review.add_argument("--timeout", type=float, default=600.0)
    repair = subcommands.add_parser(
        "repair", help="review and run a bounded findings-driven repair loop"
    )
    repair.add_argument("--writer", choices=("claude", "codex"), required=True)
    repair.add_argument("--reviewer", choices=("claude", "codex"))
    repair.add_argument("--task")
    repair.add_argument("--cwd", type=Path, default=Path.cwd())
    repair.add_argument("--timeout", type=float, default=600.0)
    repair.add_argument("--max-iterations", type=int, default=3)
    for command in (review, repair):
        command.add_argument("--plan", type=Path, help="trusted external planned review JSON")
        mode = command.add_mutually_exclusive_group()
        mode.add_argument("--resume", metavar="RUN")
        mode.add_argument("--reuse", metavar="RUN")
        mode.add_argument("--replay", metavar="RUN")
    audit = subcommands.add_parser("inspect", help="read verified run status without continuing")
    audit.add_argument("run")
    audit.add_argument("--cwd", type=Path, default=Path.cwd())
    stop = subcommands.add_parser("cancel", help="request cancellation of a planned run")
    stop.add_argument("run")
    stop.add_argument("--cwd", type=Path, default=Path.cwd())
    subcommands.add_parser("capabilities", help="discover versioned planned review capabilities")
    return parser


def _print_result(result: ReviewResult, run_path: Path) -> None:
    print(result.verdict.value.upper())
    print(result.summary)
    for finding in result.findings:
        location = finding.file or "repository"
        if finding.line is not None:
            location = f"{location}:{finding.line}"
        print(f"- [{finding.severity.value.upper()}] {location}: {finding.issue}")
        if finding.suggestion:
            print(f"  Suggestion: {finding.suggestion}")
    print(f"Artifacts: {run_path}")
    readable_report = run_path / "review-report.md"
    if not readable_report.exists():
        readable_report = run_path / "review.md"
    if readable_report.exists():
        print(f"Readable report: {readable_report}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    adapters = {"claude": ClaudeAdapter, "codex": CodexAdapter}
    try:
        if args.command == "capabilities":
            print(encode([s.describe() for s in REGISTRY.values()]))
            return 0
        if args.command == "inspect":
            print(encode(inspect_checkpoint(args.cwd, args.run)))
            return 0
        if args.command == "cancel":
            cancel(args.cwd, args.run)
            print("Cancellation requested")
            return 0
        recovery = next((run_id for run_id in (args.resume, args.replay, args.reuse)
                         if run_id is not None), None)
        if recovery is not None and (not args.plan or not recovery.strip()):
            parser.error("recovery requires --plan and a nonempty run identity")
        if args.plan:
            if args.reviewer or args.task is not None:
                parser.error("--plan supplies reviewer profiles and task")
            plan = strict_json(args.plan.read_text(encoding="utf-8"))
            validate_plan(plan)
            reviewers = {k: LocalProvider(k, v) for k, v in plan["reviewers"].items()}
            writer = LocalProvider(args.writer) if args.command == "repair" else None
            result, store = planned_review(
                args.cwd, args.plan, reviewers, writer=writer, timeout=args.timeout,
                max_iterations=getattr(args, "max_iterations", 3), resume=args.resume,
                reuse=args.reuse, replay=args.replay,
                on_open=lambda run_id: print(f"Run: {run_id}", file=sys.stderr, flush=True),
            )
            if args.replay:
                print("Verified historical receipt (no new approval)")
        elif not args.reviewer or (args.command == "repair" and args.task is None):
            parser.error("missing --reviewer or repair --task")
        elif args.command == "review":
            result, store = review_repository(
                repository=args.cwd,
                task=args.task if args.task is not None else "Review the current repository changes.",
                adapter=adapters[args.reviewer](),
                timeout_seconds=args.timeout,
            )
        else:
            result, store = repair_repository(
                repository=args.cwd,
                task=args.task,
                writer=adapters[args.writer](),
                reviewer=adapters[args.reviewer](),
                max_iterations=args.max_iterations,
                timeout_seconds=args.timeout,
            )
    except Halt as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return EXIT_BLOCKED
    except (
        sqlite3.Error,
        RunStoreIntegrityError,
        subprocess.SubprocessError,
        GitWorkspaceError,
        ProviderError,
        ReviewerMutationError,
        ValueError,
        OSError,
    ) as exc:
        print(f"airlock: {exc}", file=sys.stderr)
        return EXIT_ERROR
    _print_result(result, store.artifact_path)
    if result.verdict is Verdict.APPROVE:
        return EXIT_APPROVED
    if result.verdict is Verdict.REJECT:
        return EXIT_REJECTED
    return EXIT_BLOCKED


if __name__ == "__main__":
    raise SystemExit(main())
