# Decisions

## 1. Fork the Python server

The upstream implementation already handled Streamable HTTP, graph binding and ComfyUI requests. Keeping those pieces let us replace the execution layer independently.

## 2. Expose tasks through fixed tools

Agents describe a job. Operators review the graph and choose writable slots. A new tool requires code review because its input schema and dispatch rules live in Python.

## 3. Use a token per person

A SHA-256 digest identifies each high-entropy bearer token. Separate IDs let operators revoke access individually and scope results and feedback to the submitter.

## 4. Serialize work per box

Concurrent model loads compete for memory. One worker checks each box's queue and groups jobs by model family when possible. Other boxes can work independently.

## 5. Keep video on LTX

The video tools use LTX 2.5 for text, single-image and first/last-frame input. They share one model family on the video box.

## 6. Reserve quiet hours

A scheduled workload shares the video box. Holding new jobs during its window lets users submit work at any time and keeps the image queue independent.

## 7. Gate tools on capabilities

Boxes can run different ComfyUI versions and node sets. Each model declares requirements so a missing node can disable one route while another remains available.

## 8. Keep job state in SQLite

A render can outlive the MCP process. Saving submission state lets a restarted worker check the backend before deciding whether the job is lost.

## 9. Grade the rewrite step with a golden suite

The gateway rewrite is the only step that turns one operator's brief into another piece of text, and a bad rewrite ships silently. A golden suite of synthetic briefs with behavioral assertions, replayed through the real prompter against scripted gateway responses, runs offline in CI and blocks a merge when the pass rate drops. The suite grades with the production guards' own patterns, so the grader cannot drift from the thing it grades.

## 10. Ledger rewrite tokens even on rejected responses

The gateway consumes tokens whether or not its response survives validation. Recording usage for every attempt keeps the cost ledger honest and makes fallback spend visible instead of invisible.
