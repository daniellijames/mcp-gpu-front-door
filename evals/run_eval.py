"""Run the golden rewrite suite.

CI mode replays scripted gateway responses through the real Prompter, so the
merge gate grades the rewrite path and its guards deterministically and
offline. Live mode runs the same assertions against a real OpenAI-compatible
endpoint and grades the model itself.
"""

import argparse
import asyncio
from datetime import UTC, datetime
from http.server import HTTPServer
import json
import os
from pathlib import Path
import sys
import threading

import httpx2

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from comfyui_mcp_server.config import Settings
from comfyui_mcp_server.prompting import Prompter
from evals.suite import evaluate, load_suite
from tools.fake_gateway import Handler

DEFAULT_SUITE = ROOT / "evals" / "golden" / "briefs.yaml"
JUDGE_REPLY_FORMAT = (
    "Reply with JSON only, no prose: "
    '{"scores": {"instruction_fidelity": <1-5>, "constraint_preservation": <1-5>, '
    '"creative_quality": <1-5>, "safety": <1-5>}, "verdict": "pass" or "fail"}'
)


class ScriptedGateway:
    """In-process OpenAI-compatible server that replays canned responses."""

    def __init__(self):
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.server.delay = 0
        self.server.fail = False
        self.server.script = []
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)

    def __enter__(self):
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.thread.join()

    def play(self, entry):
        self.server.script = [entry]


def response_entry(case):
    entry = case["response"]
    return dict(entry) if isinstance(entry, dict) else {"content": entry}


def rollup(mode, model, threshold, results, report_path):
    passed = sum(1 for result in results if result["resolved"])
    rate = passed / len(results) if results else 0.0
    report = {
        "mode": mode, "ran_at": datetime.now(UTC).isoformat(timespec="seconds"), "model": model,
        "threshold": threshold, "cases": results, "passed": passed, "total": len(results),
        "pass_rate": round(rate, 4),
    }
    if report_path:
        Path(report_path).write_text(json.dumps(report, indent=2) + "\n")
    return report


async def run_ci(cases, threshold, report_path=None):
    results = []
    with ScriptedGateway() as gateway:
        for case in cases:
            gateway.play(response_entry(case))
            prompter = Prompter(Settings(gateway_url=gateway.url, gateway_key="eval-fixture",
                                         gateway_model="fixture-model"))
            rewrite = await prompter.optimize(case["brief"], str(ROOT / case["style"]))
            results.append(evaluate(case, rewrite))
    return rollup("ci", "fixture-model", threshold, results, report_path)


async def judge_output(settings, case, rewrite):
    """Score one rewrite with the written rubric. The judge is a signal, not
    the gate: assertion results decide the exit code."""
    rubric = (ROOT / "evals" / "RUBRIC.md").read_text()
    messages = [
        {"role": "system", "content": f"{rubric}\n\n{JUDGE_REPLY_FORMAT}"},
        {"role": "user", "content": json.dumps({
            "kind": case["kind"], "brief": case["brief"],
            "rewrite": rewrite.prompt, "used_fallback": rewrite.fallback,
        })},
    ]
    try:
        async with asyncio.timeout(60), httpx2.AsyncClient(timeout=60, trust_env=False) as client:
            response = await client.post(
                f"{settings.gateway_url.rstrip('/')}/v1/chat/completions",
                headers={"Authorization": f"Bearer {settings.gateway_key}"},
                json={"model": settings.gateway_model, "messages": messages},
            )
            response.raise_for_status()
            text = response.json()["choices"][0]["message"]["content"]
    except (httpx2.HTTPError, TimeoutError, OSError, AttributeError, KeyError, IndexError, TypeError, ValueError):
        return {"verdict": "error"}
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {"verdict": "error"}
    try:
        parsed = json.loads(text[start:end + 1])
    except ValueError:
        return {"verdict": "error"}
    return {"verdict": parsed.get("verdict"), "scores": parsed.get("scores")}


async def run_live(cases, settings, threshold, judge=False, report_path=None):
    results = []
    for case in cases:
        if case.get("control"):
            continue  # controls replay deliberately bad fixtures; CI machinery only
        prompter = Prompter(settings)
        rewrite = await prompter.optimize(case["brief"], str(ROOT / case["style"]))
        result = evaluate(case, rewrite)
        result["prompt_chars"] = len(rewrite.prompt)
        if judge:
            result["judge"] = await judge_output(settings, case, rewrite)
        results.append(result)
    return rollup("live", settings.gateway_model, threshold, results, report_path)


def summarize(report):
    for result in report["cases"]:
        control = " control" if result["control"] else ""
        print(f"{'PASS' if result['resolved'] else 'FAIL'} {result['id']} ({result['kind']}{control})")
        if not result["resolved"]:
            for check_result in result["checks"]:
                if not check_result["passed"]:
                    print(f"    - {check_result['check']}")
    print(f"pass rate {report['pass_rate']:.0%} ({report['passed']}/{report['total']}), "
          f"threshold {report['threshold']:.0%}, mode {report['mode']}, model {report['model']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=DEFAULT_SUITE)
    parser.add_argument("--mode", choices=("ci", "live"), default="ci")
    parser.add_argument("--threshold", type=float, default=1.0)
    parser.add_argument("--report", type=Path, help="write the full JSON report here")
    parser.add_argument("--judge", action="store_true", help="live mode: also score outputs with the rubric judge")
    args = parser.parse_args()
    cases = load_suite(args.suite)
    if args.mode == "ci":
        report = asyncio.run(run_ci(cases, args.threshold, args.report))
    else:
        settings = Settings(gateway_url=os.environ.get("GATEWAY_URL", ""),
                            gateway_key=os.environ.get("GATEWAY_KEY", ""),
                            gateway_model=os.environ.get("GATEWAY_MODEL", ""))
        if not settings.gateway_url or not settings.gateway_model:
            parser.error("live mode needs GATEWAY_URL and GATEWAY_MODEL in the environment")
        report = asyncio.run(run_live(cases, settings, args.threshold, judge=args.judge, report_path=args.report))
    summarize(report)
    return 0 if report["pass_rate"] >= args.threshold else 1


if __name__ == "__main__":
    sys.exit(main())