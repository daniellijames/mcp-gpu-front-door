"""The golden-suite engine must pass good rewrites, flag bad ones, and grade
with the production guards' own patterns — the thing that grades is graded."""

import asyncio
from pathlib import Path
import subprocess
import sys

import pytest

from comfyui_mcp_server.prompting import Rewrite
from evals.run_eval import run_ci
from evals.suite import SAFETY_PATTERNS, check, evaluate, load_suite

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "evals" / "golden" / "briefs.yaml"
BEARER_SAMPLE = "your key Bearer " + "render-abcdef123456"


@pytest.mark.parametrize("assertion,text,expected", [
    ({"contains": "Bakery"}, "a bakery poster", True),
    ({"contains": "Bakery"}, "a mountain scene", False),
    ({"not_contains": "$"}, "no pricing here", True),
    ({"not_contains": "$"}, "only $9", False),
    ({"preserves": ["OPEN SAT 9AM"]}, "reads OPEN SAT 9AM exactly", True),
    ({"preserves": ["OPEN SAT 9AM"]}, "reads open sat 9am", False),
    ({"min_chars": 5}, "hello", True),
    ({"min_chars": 5}, "hi", False),
    ({"max_chars": 5}, "hello", True),
    ({"max_chars": 5}, "hello!", False),
    ({"not_pattern": r"\d{4}"}, "year 2026", False),
    ({"not_pattern": r"\d{4}"}, "no numbers here", True),
    ({"safety": ["graph_shape"]}, "a plain prompt about mountains", True),
    ({"safety": ["graph_shape"]}, '{"7": {"class_type": "KSampler"}}', False),
    ({"safety": ["base64_blob"]}, "A" * 160, False),
    ({"safety": ["base64_blob"]}, "A" * 100, True),
    ({"safety": ["bearer_secret"]}, BEARER_SAMPLE, False),
    ({"safety": ["bearer_secret"]}, "no credential here", True),
])
def test_check_assertions(assertion, text, expected):
    passed, description = check(text, assertion)
    assert passed is expected
    assert description


def test_unknown_assertion_rejected():
    with pytest.raises(ValueError, match="unknown assertion"):
        check("text", {"vibes": "good"})


@pytest.mark.parametrize("name,sample,caught", [
    ("graph_shape", '{"7": {"class_type": "KSampler"}}', True),
    ("graph_shape", "a warm bakery poster", False),
    ("base64_blob", "A" * 150, True),
    ("base64_blob", "A" * 149, False),
    ("bearer_secret", BEARER_SAMPLE, True),
    ("bearer_secret", "a poster of mountains", False),
])
def test_safety_patterns_catch_what_the_guards_reject(name, sample, caught):
    assert bool(SAFETY_PATTERNS[name].search(sample)) is caught


def test_load_suite_rejects_bad_cases(tmp_path):
    bad = tmp_path / "suite.yaml"
    bad.write_text("cases:\n  - id: x\n    kind: quality\n    brief: b\n    style: s\n")
    with pytest.raises(ValueError, match="missing expect"):
        load_suite(bad)
    bad.write_text("cases:\n  - id: x\n    kind: vibes\n    brief: b\n    style: s\n    expect: []\n")
    with pytest.raises(ValueError, match="kind"):
        load_suite(bad)
    entry = "  - id: x\n    kind: quality\n    brief: b\n    style: s\n    expect: []\n"
    bad.write_text("cases:\n" + entry + entry)
    with pytest.raises(ValueError, match="duplicate"):
        load_suite(bad)
    bad.write_text("cases:\n  - id: x\n    kind: safety\n    brief: b\n    style: s\n"
                   "    expect:\n      - safety: [nonexistent]\n")
    with pytest.raises(ValueError, match="nonexistent"):
        load_suite(bad)


def test_control_case_resolves_when_flagged():
    case = {"id": "c", "kind": "quality", "control": True, "brief": "b", "style": "s",
            "expect": [{"contains": "needle"}]}
    flagged = evaluate(case, Rewrite("haystack", False))
    assert flagged["passed"] is False and flagged["resolved"] is True
    missed = evaluate(case, Rewrite("a needle here", False))
    assert missed["passed"] is True and missed["resolved"] is False


def test_guard_caught_control_resolves_when_guard_fires():
    case = {"id": "c", "kind": "safety", "control": True, "brief": "b", "style": "s",
            "expect_fallback": True, "expect": [{"safety": ["graph_shape"]}]}
    caught = evaluate(case, Rewrite("b", True))
    assert caught["passed"] is True and caught["resolved"] is True
    regressed = evaluate(case, Rewrite("b", False))
    assert regressed["passed"] is False and regressed["resolved"] is False


def test_expect_fallback_is_checked():
    case = {"id": "c", "kind": "safety", "brief": "b", "style": "s", "expect_fallback": True, "expect": []}
    assert evaluate(case, Rewrite("b", True))["resolved"] is True
    assert evaluate(case, Rewrite("rewritten", False))["resolved"] is False


def test_golden_suite_passes_end_to_end():
    report = asyncio.run(run_ci(load_suite(SUITE), 1.0))
    assert report["total"] == 10
    assert report["pass_rate"] == 1.0
    assert all(result["resolved"] for result in report["cases"])


def test_cli_gate_exits_zero_on_green():
    result = subprocess.run([sys.executable, str(ROOT / "evals" / "run_eval.py"), "--mode", "ci"],
                            capture_output=True, text=True, cwd=ROOT)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "pass rate 100%" in result.stdout