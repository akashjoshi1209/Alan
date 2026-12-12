"""Layer 8 eval harness: validation, scoring and report shape."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from alan.evals import (
    EvalCase,
    EvalCaseError,
    case_from_dict,
    load_cases,
    run_cases,
    runtime_runner,
    score_result,
)
from alan.evals.__main__ import BUILTIN_CASES


def _result(output="", success=True, agent="test", steps=()):
    return SimpleNamespace(
        output=output, success=success, agent=agent, steps=list(steps)
    )


class CaseValidationTest(unittest.TestCase):
    def test_minimal_case(self):
        case = case_from_dict({"name": "n", "request": "r"})
        self.assertEqual(case.name, "n")
        self.assertEqual(case.contains, ())
        self.assertIsNone(case.success)

    def test_unknown_key_is_rejected(self):
        with self.assertRaises(EvalCaseError):
            case_from_dict({"name": "n", "request": "r", "contians": ["x"]})

    def test_invalid_regex_is_rejected_at_load_time(self):
        with self.assertRaises(EvalCaseError):
            case_from_dict({"name": "n", "request": "r", "regex": ["("]})

    def test_missing_fields_are_rejected(self):
        for data in ({}, {"name": "n"}, {"request": "r"}, {"name": " ", "request": "r"}):
            with self.assertRaises(EvalCaseError):
                case_from_dict(data)

    def test_wrong_types_are_rejected(self):
        with self.assertRaises(EvalCaseError):
            case_from_dict({"name": "n", "request": "r", "contains": "not-a-list"})
        with self.assertRaises(EvalCaseError):
            case_from_dict({"name": "n", "request": "r", "success": "yes"})
        with self.assertRaises(EvalCaseError):
            case_from_dict({"name": "n", "request": "r", "max_ms": 0})


class LoadCasesTest(unittest.TestCase):
    def _write(self, payload) -> Path:
        handle = tempfile.NamedTemporaryFile(
            "w", suffix=".json", delete=False, encoding="utf-8"
        )
        with handle:
            json.dump(payload, handle)
        self.addCleanup(Path(handle.name).unlink)
        return Path(handle.name)

    def test_accepts_list_and_wrapped_object(self):
        cases = [{"name": "a", "request": "x"}]
        self.assertEqual(len(load_cases(self._write(cases))), 1)
        self.assertEqual(len(load_cases(self._write({"cases": cases}))), 1)

    def test_duplicate_names_are_rejected(self):
        path = self._write([
            {"name": "same", "request": "a"},
            {"name": "same", "request": "b"},
        ])
        with self.assertRaises(EvalCaseError):
            load_cases(path)

    def test_non_object_case_is_rejected(self):
        with self.assertRaises(EvalCaseError):
            load_cases(self._write(["not an object"]))

    def test_bundled_cases_are_valid(self):
        cases = load_cases(BUILTIN_CASES)
        self.assertGreaterEqual(len(cases), 3)


class ScoringTest(unittest.TestCase):
    def test_passing_case(self):
        case = EvalCase(
            name="c", request="r", contains=("4",),
            regex=(r"^\d+$",), steps=("math",), success=True, max_ms=100,
        )
        outcome = score_result(
            case, _result("4", steps=["math"]), duration_ms=10
        )
        self.assertTrue(outcome.passed)
        self.assertEqual(outcome.failures, [])

    def test_each_expectation_can_fail(self):
        case = EvalCase(
            name="c", request="r", contains=("yes",), not_contains=("no",),
            regex=(r"^yes$",), steps=("wanted",), success=True, max_ms=5,
        )
        outcome = score_result(
            case, _result("no way", success=False, steps=["other"]),
            duration_ms=50,
        )
        self.assertFalse(outcome.passed)
        joined = "\n".join(outcome.failures)
        self.assertIn("success was False", joined)
        self.assertIn("missing substring 'yes'", joined)
        self.assertIn("forbidden substring 'no'", joined)
        self.assertIn("does not match regex", joined)
        self.assertIn("missing step 'wanted'", joined)
        self.assertIn("budget is 5 ms", joined)

    def test_runner_exception_is_a_failure_and_other_cases_still_run(self):
        def runner(request):
            if request == "boom":
                raise RuntimeError("kaput")
            return _result("fine")

        cases = [
            EvalCase(name="bad", request="boom"),
            EvalCase(name="good", request="ok"),
        ]
        report = run_cases(runner, cases)
        self.assertEqual((report.passed, report.failed), (1, 1))
        self.assertIn("runner raised RuntimeError: kaput", report.outcomes[0].failures)

    def test_limit(self):
        cases = [EvalCase(name=str(i), request="r") for i in range(5)]
        report = run_cases(lambda _: _result(), cases, limit=2)
        self.assertEqual(report.total, 2)

    def test_report_shape_and_preview_redaction(self):
        key = "sk-" + "q7W8" * 8
        case = EvalCase(name="c", request="r")
        report = run_cases(lambda _: _result("answer " + key), [case])
        data = report.to_dict()
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["passed"], 1)
        preview = data["cases"][0]["output_preview"]
        self.assertNotIn(key, preview)
        self.assertIn("***", preview)
        self.assertIn("1/1", report.summary())


class RuntimeRunnerTest(unittest.TestCase):
    def test_uses_session_and_does_not_remember_by_default(self):
        calls = []

        class _Orchestrator:
            def run(self, request, *, session_id=None, remember=True):
                calls.append((request, session_id, remember))
                return _result("ok")

        runner = runtime_runner(SimpleNamespace(orchestrator=_Orchestrator()))
        self.assertEqual(runner("hello").output, "ok")
        self.assertEqual(calls, [("hello", "evals", False)])

    def test_accepts_a_bare_orchestrator(self):
        class _Orchestrator:
            def run(self, request, *, session_id=None, remember=True):
                return _result(session_id)

        runner = runtime_runner(_Orchestrator(), session_id="s1", remember=True)
        self.assertEqual(runner("x").output, "s1")


if __name__ == "__main__":
    unittest.main()
