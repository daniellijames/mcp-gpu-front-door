# Architecture

## Startup

`app.py` loads the token file and constructs the service from the registry.
`registry.py` checks workflow nodes and slot bindings. `probe.py` checks
each box for reachability, ComfyUI version and required node classes.
The dispatcher reconciles unfinished jobs before workers start. A background
probe updates tool availability and the server notifies subscribed clients.

## A job from submission to result

1. The bearer middleware identifies the caller. `mcp_server.py` validates the tool arguments and `services.py` resolves a model. An edit can fall back from Ideogram to Klein. Supplying a last frame requires the first/last-frame workflow.
2. `jobs.py` checks caps and records a job in `jobs.db`. The caller gets a UUID. Waiting jobs are `queued` or `held_night_window`.
3. In `prompting`, the worker prepares images and asks the optional gateway to rewrite the brief. Missing settings, invalid replies and gateway errors fall back to the original text. Only the approved graph slots receive values.
4. The worker records submission intent and associates the ComfyUI prompt with the job. It checks the queue and history for `submitted` and `running` jobs. A fast job can complete between polls.
5. The worker saves outputs and marks the job `done`, or records a reason and marks it `failed`. The submitting identity can retrieve results and leave feedback. Retention removes old outputs independently of the job record.

## Scheduling

Each enabled box has one worker. A busy ComfyUI queue delays dispatch.
The worker favors the last model family to avoid swapping weights. Eligible
jobs waiting over ten minutes take priority. A family change triggers a memory
release request. A box can also request a release on workflow changes.

The quiet window uses the configured time zone and can cross midnight.
It holds waiting jobs on the selected boxes. Running work continues.
Jobs still waiting more than 24 hours after creation fail as stale.

## Recovery and failures

After restart, a job interrupted before its first submission attempt goes
back into the queue. For uncertain submissions the worker checks ComfyUI
before deciding what happened. An unreachable box delays reconciliation.
Confirmed disappearance from both queue and history produces
`lost_by_comfyui`. This avoids silently repeating an expensive render.
Model timeouts, rejected graphs and output errors are recorded separately.

## What persists

SQLite holds jobs, call records, feedback and reference upload metadata.
The calls table records outcomes, errors, timing and available caller, tool
and job identifiers. Image fields become byte counts and SHA-256 hashes.
Runtime events are JSON lines. The state directory can contain input images,
outputs and prompt text. Limit access to it and to reports, which can include
failure briefs and feedback notes.
