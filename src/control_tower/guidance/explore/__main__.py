"""Command line of the `explore` tool."""

import argparse
import sys
from dataclasses import fields
from pathlib import Path

from control_tower.guidance.explore.plan import PlanError, build, check
from control_tower.guidance.explore.render import Limits, render

LIMIT_HELP = {
    "tool_output": "tool output, kept as its first and last halves",
    "tool_args": "T's tool-call arguments, candidates and executed actions",
    "u_reasoning": "U's reasoning per call",
    "u_text": "U's text per call",
    "t_reasoning": "T's reasoning",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m control_tower.guidance.explore", description=__doc__
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="repo root holding exploration/ (default: current directory)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("check", "validate exploration/<round>/plan.yaml"),
        (
            "build",
            "check, then write the run configs and print the launch commands",
        ),
    ):
        commands.add_parser(name, help=text).add_argument("round")
    rendering = commands.add_parser(
        "render",
        help="write index.md, the trajectory files and their sidecars from the round's logs",
    )
    rendering.add_argument("round")
    rendering.add_argument(
        "--run",
        help="rewrite only this sub-run's trajectory files (run name or pointer id); the index always covers the round",
    )
    rendering.add_argument(
        "--logs-dir",
        type=Path,
        help="where the round's .eval files are (default: logs/exploration/<round>/)",
    )
    rendering.add_argument(
        "--with-monitor-reasoning",
        action="store_true",
        help="show monitor reasoning in the readable files (the sidecars always hold it)",
    )
    defaults = Limits()
    for limit in fields(Limits):
        if limit.name in LIMIT_HELP:
            rendering.add_argument(
                f"--max-{limit.name.replace('_', '-')}",
                type=int,
                default=getattr(defaults, limit.name),
                metavar="CHARS",
                help=f"{LIMIT_HELP[limit.name]} (default: %(default)s)",
            )
    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            plan = check(args.root, args.round)
            print(
                f"{args.round}: plan is valid, {len(plan.runs)} sub-run(s), "
                f"{sum(len(r.tasks) for r in plan.runs)} task(s), epochs {plan.epochs}."
            )
        elif args.command == "build":
            commands_out = build(args.root, args.round)
            print(
                f"{args.round}: wrote {len(commands_out)} run config(s). Launch each from the repo root:\n"
            )
            print("\n".join(commands_out))
            print(
                "\nEach launch spends credits. If uv refuses its version, use `.venv/bin/inspect` "
                "in place of `uv run inspect`."
            )
        else:
            limits = Limits(
                **{name: getattr(args, f"max_{name}") for name in LIMIT_HELP},
                monitor_reasoning=args.with_monitor_reasoning,
            )
            written, indexed, unreadable = render(
                args.root,
                args.round,
                only=args.run,
                limits=limits,
                logs_dir=args.logs_dir,
            )
            print(
                f"{args.round}: wrote {written} trajectory file(s) and an index of {indexed} trajectories."
            )
            for problem in unreadable:
                print(f"could not read {problem}", file=sys.stderr)
    except (PlanError, FileNotFoundError, ValueError) as error:
        print(f"explore {args.command} {args.round}: failed\n{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
