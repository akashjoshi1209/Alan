"""Run Alan's eval cases against the configured runtime.

    python -m alan.evals                      # bundled smoke cases
    python -m alan.evals my_cases.json        # a case file
    python -m alan.evals my_cases.json --json report.json

Exit codes: 0 all passed, 1 at least one case failed, 2 cases could not be
loaded or the report could not be written.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .harness import load_cases, run_cases, runtime_runner

BUILTIN_CASES = Path(__file__).with_name("cases") / "builtin.json"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m alan.evals",
        description=(
            "Run deterministic eval cases against Alan. Cases may invoke a "
            "model when they need one, so they are not guaranteed to be free "
            "or offline; the bundled cases only exercise deterministic "
            "model-management commands."
        ),
    )
    parser.add_argument(
        "cases",
        nargs="?",
        type=Path,
        default=BUILTIN_CASES,
        help="JSON case file (default: the bundled smoke cases)",
    )
    parser.add_argument(
        "--json",
        type=Path,
        metavar="PATH",
        help="also write a machine-readable report here",
    )
    parser.add_argument(
        "--limit",
        type=int,
        metavar="N",
        help="run at most N cases",
    )
    parser.add_argument(
        "--session",
        default="evals",
        help="session id used for every case (default: evals)",
    )
    parser.add_argument(
        "--remember",
        action="store_true",
        help="allow eval turns to write long-term memory (off by default)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="show passing cases and failing outputs",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    if args.limit is not None and args.limit <= 0:
        print("evals: --limit must be a positive integer", file=sys.stderr)
        return 2

    try:
        cases = load_cases(args.cases)
    except (OSError, ValueError) as exc:
        print(f"evals: cannot load cases: {exc}", file=sys.stderr)
        return 2
    if not cases:
        print(f"evals: {args.cases} contains no cases", file=sys.stderr)
        return 2

    # Imported late so that `python -m alan.evals --help` stays fast and does
    # not construct providers just to print usage.
    from ..config import load_settings
    from ..runtime import build_runtime

    runtime = build_runtime(load_settings(), attach_trace=False)
    try:
        runner = runtime_runner(
            runtime, session_id=args.session, remember=args.remember
        )
        report = run_cases(runner, cases, limit=args.limit)
    finally:
        runtime.close()

    print(report.summary(verbose=args.verbose))

    if args.json is not None:
        try:
            args.json.write_text(
                json.dumps(report.to_dict(), indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"evals: cannot write report: {exc}", file=sys.stderr)
            return 2

    return 0 if report.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
