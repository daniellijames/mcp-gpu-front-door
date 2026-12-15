"""Read-only usage report. Dates and timestamps are UTC."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime
import json
from pathlib import Path
import sqlite3
from statistics import median, quantiles
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from comfyui_mcp_server.auth import read_tokens
from comfyui_mcp_server.config import Settings
from comfyui_mcp_server.event_log import redact


def metrics():
    return dict(calls=0, accepted=0, rejected=Counter(), done=0, failed=Counter(),
                queue_wait_s=[], render_s=[], prompt_fallback=0, feedback=Counter(), notes=[])


def timings(values):
    if not values:
        return {"median": None, "p90": None}
    p90 = quantiles(values, n=10, method="inclusive")[8] if len(values) > 1 else values[0]
    return {"median": round(median(values), 3), "p90": round(p90, 3)}


def report(db, names, since):
    people, tools = defaultdict(metrics), defaultdict(metrics)
    failures, held = [], []

    def identity(row):
        token = row["token_id"]
        person = names.get(token, token or "anonymous")
        tool = row["tool"] or "HTTP auth"
        return dict(person=person, tool=tool), (people[person], tools[tool])

    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    for row in db.execute("SELECT * FROM calls WHERE ts >= ? ORDER BY ts", (since,)):
        who, groups = identity(row)
        outcome = row["outcome"]
        for group in groups:
            group["calls"] += 1
            if outcome == "ok":
                group["accepted"] += 1
            else:
                group["rejected"][outcome] += 1
        if outcome != "ok":
            brief = json.loads(row["args_json"] or "{}").get("brief", "")
            failures.append(dict(**who, ts=row["ts"], error=outcome, brief=str(brief)[:120]))

    for row in db.execute("""
        SELECT token_id, tool, id, created_at, queued_at, prompting_at, submitted_at, started_at,
               finished_at, status, error, brief, prompt_fallback FROM jobs
        WHERE created_at >= ? OR finished_at >= ? OR status = 'held_night_window' ORDER BY created_at
    """, (since, since)):
        who, groups = identity(row)
        status = row["status"]
        item = dict(**who, job_id=row["id"], brief=redact(row["brief"])[:120])
        if status == "held_night_window":
            held.append(dict(**item, ts=row["created_at"]))
        error = redact(row["error"] or "unknown")
        if status == "failed":
            failures.append(dict(**item, ts=row["finished_at"], error=error))
        for group in groups:
            if status == "done":
                group["done"] += 1
            elif status == "failed":
                group["failed"][error.partition(":")[0]] += 1
            group["prompt_fallback"] += row["prompt_fallback"]
            for key, start, end in (
                ("queue_wait_s", row["queued_at"], row["prompting_at"] or row["submitted_at"]),
                ("render_s", row["started_at"] or row["submitted_at"], row["finished_at"]),
            ):
                if start and end and end >= start:
                    group[key].append((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())

    for row in db.execute("""
        SELECT f.token_id, j.tool, f.rating, f.note FROM feedback f JOIN jobs j ON j.id = f.job_id
        WHERE f.ts >= ? ORDER BY f.ts
    """, (since,)):
        _, groups = identity(row)
        for group in groups:
            group["feedback"][row["rating"]] += 1
            group["notes"].append(dict(rating=row["rating"], note=row["note"]))

    for group in (*people.values(), *tools.values()):
        for key in ("queue_wait_s", "render_s"):
            group[key] = timings(group[key])
    return dict(since=since, by_person=people, by_tool=tools,
                failures=sorted(failures, key=lambda item: item["ts"]), night_window=held)


def markdown(data):
    def clean(value):
        return " ".join(str(value).split()).replace("|", r"\|").replace("<", "&lt;")

    def counts(values):
        return ", ".join(f"{clean(k)} × {v}" for k, v in values.items()) or "—"

    def times(values):
        return " / ".join(str(v) if v is not None else "—" for v in values.values())

    print(f"# Usage since {data['since']} UTC")
    for key, title in (("by_person", "Person"), ("by_tool", "Tool")):
        print(f"\n## By {title.lower()}\n")
        print(f"| {title} | Calls | Accepted | Rejected | Done | Failed | Queue s (median / p90) "
              "| Render s (median / p90) | Prompt fallbacks | Feedback |")
        print("|---" * 10 + "|")
        for name, g in data[key].items():
            print(f"| {clean(name)} | {g['calls']} | {g['accepted']} | {counts(g['rejected'])} | "
                  f"{g['done']} | {counts(g['failed'])} | {times(g['queue_wait_s'])} | "
                  f"{times(g['render_s'])} | {g['prompt_fallback']} | {counts(g['feedback'])} |")
        print()
        for name, g in data[key].items():
            for note in g["notes"]:
                print(f"- {clean(name)} ({note['rating']}) - {clean(note['note'])}")
    for key, title in (("failures", "Failures"), ("night_window", "Night window")):
        print(f"\n## {title}\n")
        if not data[key]:
            print("None")
        for item in data[key]:
            print("- " + " · ".join(clean(item[k]) for k in
                                  ("ts", "person", "tool", "job_id", "error", "brief") if item.get(k)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", required=True, type=date.fromisoformat)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    path = Path(Settings.state_path() or "/opt/mfd/state") / "jobs.db"
    tokens = Path(Settings.tokens_path() or "/opt/mfd/tokens.yaml")
    names = {r["id"]: r["name"] for r in read_tokens(tokens)} if tokens.exists() else {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        data = report(db, names, args.since.isoformat())
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        markdown(data)
