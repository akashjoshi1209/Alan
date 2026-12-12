"""Layer 8: a small, deterministic eval harness.

An eval case is a request plus expectations about the result: success flag,
substrings, regexes, steps, and a latency budget. The harness runs each case
against a callable returning an ``AgentResult``-shaped object and scores it
pass/fail.

Deliberately no model-as-judge: expectations must be reproducible without a
second LLM. If a case needs semantic judgement, encode the observable
property (substring, regex, step, latency) instead.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..core.security import sanitize_output

#: A runner takes one request and returns something with ``output``,
#: ``success``, ``agent`` and ``steps`` attributes (an ``AgentResult``).
Runner = Callable[[str], Any]

_CASE_KEYS = frozenset({
    "name", "request", "contains", "not_contains", "regex", "steps",
    "success", "max_ms",
})


class EvalCaseError(ValueError):
    """A case definition is structurally invalid."""


@dataclass(frozen=True)
class EvalCase:
    """One request with observable expectations."""

    name: str
    request: str
    contains: tuple[str, ...] = ()
    not_contains: tuple[str, ...] = ()
    regex: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    success: bool | None = None
    max_ms: float | None = None


@dataclass
class EvalOutcome:
    """Scored result for one case."""

    case: EvalCase
    passed: bool
    failures: list[str]
    duration_ms: float
    output: str
    agent: str
    success: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.case.name,
            "request": self.case.request,
            "passed": self.passed,
            "failures": list(self.failures),
            "duration_ms": round(self.duration_ms, 3),
            "agent": self.agent,
            "success": self.success,
            # Preview only: outputs can echo private context, and reports are
            # the kind of file people paste into issues.
            "output_preview": sanitize_output(self.output)[:240],
        }


@dataclass
class EvalReport:
    """All outcomes from one run."""

    outcomes: list[EvalOutcome] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.outcomes)

    @property
    def passed(self) -> int:
        return sum(1 for o in self.outcomes if o.passed)

    @property
    def failed(self) -> int:
        return self.total - self.passed

    @property
    def duration_ms(self) -> float:
        return sum(o.duration_ms for o in self.outcomes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "passed": self.passed,
            "failed": self.failed,
            "duration_ms": round(self.duration_ms, 3),
            "cases": [o.to_dict() for o in self.outcomes],
        }

    def summary(self, *, verbose: bool = False) -> str:
        lines = [
            f"{self.passed}/{self.total} eval cases passed"
            f" in {self.duration_ms:.0f} ms"
        ]
        for outcome in self.outcomes:
            if not outcome.passed:
                lines.append(f"FAIL {outcome.case.name}")
                lines.extend(f"  - {reason}" for reason in outcome.failures)
                if verbose:
                    lines.append(f"  request: {outcome.case.request}")
                    lines.append(
                        f"  output: {sanitize_output(outcome.output)[:480]}"
                    )
            elif verbose:
                lines.append(f"PASS {outcome.case.name} ({outcome.duration_ms:.0f} ms)")
        return "\n".join(lines)


def _string_tuple(value: Any, key: str, index: int) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, Sequence):
        raise EvalCaseError(f"case {index}: {key} must be a list of strings")
    items = tuple(value)
    for item in items:
        if not isinstance(item, str):
            raise EvalCaseError(f"case {index}: {key} must contain only strings")
    return items


def case_from_dict(data: Mapping[str, Any], *, index: int = 0) -> EvalCase:
    """Validate and build one case. Unknown keys are rejected so typos in a
    hand-written case file fail loudly instead of silently passing."""
    unknown = set(data) - _CASE_KEYS
    if unknown:
        raise EvalCaseError(
            f"case {index}: unknown keys {sorted(unknown)}; allowed: "
            f"{sorted(_CASE_KEYS)}"
        )

    name = data.get("name")
    request = data.get("request")
    if not isinstance(name, str) or not name.strip():
        raise EvalCaseError(f"case {index}: 'name' must be a non-empty string")
    if not isinstance(request, str) or not request.strip():
        raise EvalCaseError(f"case {index}: 'request' must be a non-empty string")

    success = data.get("success")
    if success is not None and not isinstance(success, bool):
        raise EvalCaseError(f"case {index}: 'success' must be true, false or null")

    max_ms = data.get("max_ms")
    if max_ms is not None:
        if isinstance(max_ms, bool) or not isinstance(max_ms, (int, float)):
            raise EvalCaseError(f"case {index}: 'max_ms' must be a number")
        if max_ms <= 0:
            raise EvalCaseError(f"case {index}: 'max_ms' must be > 0")
        max_ms = float(max_ms)

    for pattern in _string_tuple(data.get("regex"), "regex", index):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise EvalCaseError(
                f"case {index}: invalid regex {pattern!r}: {exc}"
            ) from exc

    return EvalCase(
        name=name.strip(),
        request=request,
        contains=_string_tuple(data.get("contains"), "contains", index),
        not_contains=_string_tuple(data.get("not_contains"), "not_contains", index),
        regex=_string_tuple(data.get("regex"), "regex", index),
        steps=_string_tuple(data.get("steps"), "steps", index),
        success=success,
        max_ms=max_ms,
    )


def load_cases(path: str | Path) -> list[EvalCase]:
    """Load cases from a JSON file: either a list or ``{"cases": [...]}``."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = raw.get("cases")
    if not isinstance(raw, list):
        raise EvalCaseError(
            f"{path}: expected a JSON list or an object with a 'cases' list"
        )
    cases: list[EvalCase] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise EvalCaseError(f"case {index}: expected an object")
        cases.append(case_from_dict(item, index=index))
    seen: set[str] = set()
    for case in cases:
        if case.name in seen:
            raise EvalCaseError(f"{path}: duplicate case name {case.name!r}")
        seen.add(case.name)
    return cases


def score_result(
    case: EvalCase, result: Any, *, duration_ms: float
) -> EvalOutcome:
    """Score one result against one case's expectations."""
    failures: list[str] = []
    output = getattr(result, "output", None)
    if not isinstance(output, str):
        output = "" if output is None else str(output)
    agent = str(getattr(result, "agent", "") or "")
    ok = bool(getattr(result, "success", True))
    steps = [str(s) for s in (getattr(result, "steps", None) or [])]

    if case.success is not None and ok != case.success:
        failures.append(f"success was {ok}, expected {case.success}")

    for needle in case.contains:
        if needle not in output:
            failures.append(f"output is missing substring {needle!r}")

    for needle in case.not_contains:
        if needle in output:
            failures.append(f"output contains forbidden substring {needle!r}")

    for pattern in case.regex:
        # Validated at load time; compile failures here are reported, not raised.
        try:
            if re.search(pattern, output) is None:
                failures.append(f"output does not match regex {pattern!r}")
        except re.error as exc:
            failures.append(f"invalid regex {pattern!r}: {exc}")

    for step in case.steps:
        if step not in steps:
            failures.append(f"result is missing step {step!r}")

    if case.max_ms is not None and duration_ms > case.max_ms:
        failures.append(
            f"took {duration_ms:.0f} ms, budget is {case.max_ms:.0f} ms"
        )

    return EvalOutcome(
        case=case,
        passed=not failures,
        failures=failures,
        duration_ms=duration_ms,
        output=output,
        agent=agent,
        success=ok,
    )


def run_cases(
    runner: Runner,
    cases: Sequence[EvalCase],
    *,
    limit: int | None = None,
    clock: Callable[[], float] = time.perf_counter,
) -> EvalReport:
    """Run each case in order and score it.

    The runner may raise; the exception is recorded as a failure so one broken
    case does not hide the results of the rest. ``max_ms`` is a scoring budget,
    not an enforced timeout -- a hung runner still hangs the run.
    """
    report = EvalReport()
    selected = list(cases)[:limit] if limit is not None else list(cases)
    for case in selected:
        started = clock()
        try:
            result = runner(case.request)
        except Exception as exc:  # noqa: BLE001 - a broken case is a failure
            elapsed = (clock() - started) * 1000
            detail = sanitize_output(f"{type(exc).__name__}: {exc}")
            report.outcomes.append(
                EvalOutcome(
                    case=case,
                    passed=False,
                    failures=[f"runner raised {detail}"],
                    duration_ms=elapsed,
                    output="",
                    agent="",
                    success=False,
                )
            )
            continue
        elapsed = (clock() - started) * 1000
        report.outcomes.append(
            score_result(case, result, duration_ms=elapsed)
        )
    return report


def runtime_runner(
    runtime_or_orchestrator: Any,
    *,
    session_id: str = "evals",
    remember: bool = False,
) -> Runner:
    """Adapt a built runtime (or an orchestrator) into an eval runner.

    Eval turns default to ``remember=False``: running the suite must not turn
    test prompts into the user's long-term memory.
    """
    orchestrator = getattr(runtime_or_orchestrator, "orchestrator", None)
    if orchestrator is None:
        orchestrator = runtime_or_orchestrator

    def _run(request: str) -> Any:
        return orchestrator.run(request, session_id=session_id, remember=remember)

    return _run
