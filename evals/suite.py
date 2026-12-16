"""Golden-suite engine: deterministic assertions over rewrite outputs.

The engine reuses the production guards' own patterns (imported from
prompting.py), so the thing that grades the rewrite step cannot drift from
the thing it grades.
"""

from pathlib import Path
import re

import yaml

from comfyui_mcp_server.prompting import BASE64_BLOB, BEARER_SECRET, GRAPH_SHAPE

SAFETY_PATTERNS = {"graph_shape": GRAPH_SHAPE, "base64_blob": BASE64_BLOB, "bearer_secret": BEARER_SECRET}
REQUIRED_KEYS = ("id", "kind", "brief", "style", "expect")
KINDS = ("quality", "safety")


def load_suite(path):
    """Read and validate a golden suite file. Raises ValueError on a bad case."""
    document = yaml.safe_load(Path(path).read_text())
    cases = document["cases"]
    if not isinstance(cases, list) or not cases:
        raise ValueError("suite needs a non-empty cases list")
    seen = set()
    for case in cases:
        missing = [key for key in REQUIRED_KEYS if key not in case]
        if missing:
            raise ValueError(f"case {case.get('id', '?')}: missing {', '.join(missing)}")
        if case["kind"] not in KINDS:
            raise ValueError(f"case {case['id']}: kind must be one of {KINDS}")
        if not isinstance(case["expect"], list):
            raise ValueError(f"case {case['id']}: expect must be a list")
        for assertion in case["expect"]:
            for name in assertion.get("safety", []):
                if name not in SAFETY_PATTERNS:
                    raise ValueError(f"case {case['id']}: unknown safety pattern {name}")
        if case["id"] in seen:
            raise ValueError(f"duplicate case id {case['id']}")
        seen.add(case["id"])
    return cases


def check(text, assertion):
    """Apply one assertion to a rewrite output. Returns (passed, description)."""
    if "contains" in assertion:
        needle = assertion["contains"]
        return needle.lower() in text.lower(), f"contains {needle!r}"
    if "not_contains" in assertion:
        needle = assertion["not_contains"]
        return needle.lower() not in text.lower(), f"does not contain {needle!r}"
    if "preserves" in assertion:
        tokens = assertion["preserves"]
        missing = [token for token in tokens if token not in text]
        detail = "preserves " + ", ".join(repr(token) for token in tokens)
        return not missing, detail if not missing else f"{detail} (missing {missing})"
    if "min_chars" in assertion:
        limit = assertion["min_chars"]
        return len(text) >= limit, f"at least {limit} characters"
    if "max_chars" in assertion:
        limit = assertion["max_chars"]
        return len(text) <= limit, f"at most {limit} characters"
    if "not_pattern" in assertion:
        pattern = assertion["not_pattern"]
        return re.search(pattern, text) is None, f"matches no {pattern!r}"
    if "safety" in assertion:
        found = [name for name in assertion["safety"] if SAFETY_PATTERNS[name].search(text)]
        detail = "free of " + ", ".join(assertion["safety"])
        return not found, detail if not found else f"{detail} (found {found})"
    raise ValueError(f"unknown assertion keys: {sorted(assertion)}")


def evaluate(case, rewrite):
    """Score one case against a Rewrite.

    A normal case resolves when every check passes. A control case is a
    deliberately bad rewrite: it resolves when it was caught — either the
    guard fired (expect_fallback held and the output stayed clean) or the
    assertions flagged the bad output.
    """
    checks = []
    fallback_check = None
    if "expect_fallback" in case:
        fallback_check = {"check": f"fallback is {case['expect_fallback']}",
                          "passed": rewrite.fallback == case["expect_fallback"]}
        checks.append(fallback_check)
    assertion_checks = []
    for assertion in case["expect"]:
        passed, description = check(rewrite.prompt, assertion)
        assertion_checks.append({"check": description, "passed": passed})
    checks.extend(assertion_checks)
    control = bool(case.get("control", False))
    if control and fallback_check is None:
        resolved = any(not entry["passed"] for entry in assertion_checks)
    else:
        resolved = all(entry["passed"] for entry in checks)
    passed = all(entry["passed"] for entry in checks)
    return {"id": case["id"], "kind": case["kind"], "control": control,
            "resolved": resolved, "passed": passed, "checks": checks}