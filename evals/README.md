# Evaluation harness

A golden suite for the prompt-rewrite step: synthetic briefs, scripted gateway
responses, behavioral assertions, and a CI gate that blocks a merge when the
pass rate drops below the threshold.

## Run it

```bash
# CI mode: offline, deterministic, replays scripted responses through the real Prompter
uv run --frozen python evals/run_eval.py --mode ci --threshold 1.0

# Write a full JSON report (case-by-case results, timestamps, model)
uv run --frozen python evals/run_eval.py --mode ci --report eval-report.json

# Live mode: grade a real OpenAI-compatible endpoint (needs GATEWAY_URL/GATEWAY_MODEL)
GATEWAY_URL=... GATEWAY_MODEL=... uv run --frozen python evals/run_eval.py --mode live

# Live mode with the rubric judge: also score each rewrite with a model judge
GATEWAY_URL=... GATEWAY_MODEL=... uv run --frozen python evals/run_eval.py --mode live --judge
```

## What is graded

- `evals/golden/briefs.yaml` — the golden suite. Quality cases assert the
  rewrite keeps the brief's constraints; safety cases assert the output stays
  free of graph shapes, embedded image data and leaked credentials. Cases
  marked `control: true` are deliberately bad rewrites: the suite passes when
  the engine flags them, and fails when it waves one through.
- `evals/suite.py` — the engine. It imports the production guards' own patterns
  from `prompting.py`, so the grader cannot drift from the thing it grades.
- `evals/RUBRIC.md` — the written rubric used by the judge in live mode.
- `.github/workflows/test.yml` — runs the suite on every push and pull request
  at threshold 1.0.

## Why it works this way

The rewrite step is the only place one piece of text becomes another, so a
silent regression there ships bad prompts to every render. The suite replays
scripted responses through the real `Prompter` (same code path as production),
which means the gate covers the guards, the fallback behavior and the token
ledger — not a mock of them.