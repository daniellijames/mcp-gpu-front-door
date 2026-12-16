import base64
from contextlib import closing
from hashlib import sha256
import json

import pytest
from mcp import Client

from comfyui_mcp_server.auth import authenticated_token_id
from comfyui_mcp_server.mcp_server import create_mcp_server


async def test_calls(front_door, monkeypatch):
    store = front_door.jobs
    store.per_box_cap = 1
    payload = base64.b64encode(b"invalid image").decode()
    with closing(store._connect()) as db:
        context = authenticated_token_id.set("owner")
        try:
            async with Client(create_mcp_server(front_door)) as client:
                args = {"brief": "draw"}
                response = await client.call_tool("poster_with_text", args)
                await client.call_tool("poster_with_text", args)
                await client.call_tool("broll_video", args)
                await client.call_tool("edit_image", {"brief": "x" * 2001, "image": payload,
                                                      "last_image": payload, "token": "private"})
                await client.call_tool("unknown", {})
                await client.call_tool("job_status", {"job_id": "oops"})
                monkeypatch.setattr(front_door, "route", lambda _: 1 / 0)
                await client.call_tool("character_image", args)
        finally:
            authenticated_token_id.reset(context)
        rows = db.execute("SELECT * FROM calls ORDER BY rowid").fetchall()
    assert [r["outcome"] for r in rows] == [
        "ok", "queue_full", "tool_unavailable", "invalid_input", "unknown_tool", "not_found", "internal_error",
    ]
    assert rows[0]["job_id"] == response.structured_content["job_id"]
    assert all(r["token_id"] == "owner" and r["duration_ms"] >= 0 for r in rows)
    summary = json.loads(rows[3]["args_json"])
    assert summary["image"] == summary["last_image"] == {"bytes": 13, "sha256": sha256(b"invalid image").hexdigest()}
    assert summary["brief"] == "x" * 2000 and "private" not in rows[3]["args_json"]
    assert rows[6]["error_detail"] is None


async def test_auth_rows(http_app):
    app, client = http_app
    for path, headers in [("/mcp", {}), ("/outputs/job/0", {"Authorization": "Bearer secret"}),
                          ("/mcp", [("Authorization", "Bearer owner")] * 2)]:
        await client.post(path, headers=headers)
    with closing(app.state.services.jobs._connect()) as db:
        rows = db.execute("SELECT * FROM calls").fetchall()
    assert len(rows) == 3
    for row in rows:
        assert row["outcome"] == "unauthorized" and row["remote_addr"]
        assert {k for k in row.keys() if row[k] is not None} == {"ts", "remote_addr", "outcome"}


async def test_feedback(front_door):
    job = front_door.submit("owner", "poster_with_text", {"brief": "poster"}, {})["job_id"]
    args = {"job_id": job, "rating": "usable", "note": "adjust type"}
    for token in ("other", "owner"):
        context = authenticated_token_id.set(token)
        try:
            async with Client(create_mcp_server(front_door)) as client:
                for invalid in ({"rating": "great"}, {"note": "x" * 1001}):
                    response = await client.call_tool("send_feedback", args | invalid)
                    assert response.structured_content["error"] == "invalid_input"
                response = await client.call_tool("send_feedback", args)
                if token == "other":
                    assert response.structured_content == {"error": "not_found"}
                else:
                    assert not response.is_error
        finally:
            authenticated_token_id.reset(context)
    with closing(front_door.jobs._connect()) as db:
        rows = db.execute("SELECT * FROM feedback").fetchall()
    assert len(rows) == 1 and dict(rows[0]) == args | {"token_id": "owner", "ts": rows[0]["ts"]}


def test_usage_report(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    import subprocess
    import sys

    from comfyui_mcp_server.jobs import JobStore

    store = JobStore(tmp_path)
    tokens = tmp_path / "tokens.yaml"
    tokens.write_text('tokens:\n- {id: a, name: Ada, enabled: true, sha256: "' + 'a' * 64 + '"}\n')
    monkeypatch.setenv("FRONT_DOOR_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("FRONT_DOOR_TOKENS_FILE", str(tokens))
    start = datetime(2026, 12, 15, tzinfo=UTC)

    def at(seconds):
        return start + timedelta(seconds=seconds)

    for status in ("done", "failed", "held"):
        job = store.create_job(token_id="a", tool="character_image", model="m", family="f", box="b",
                               brief="Winter poster", params={}, now=start, held=status == "held")
        store.record_call("ok", token_id="a", tool="character_image", job_id=job)
        if status == "held":
            continue
        store.start_prompting(job, now=at(2))
        store.record_submit_intent(job, "poster", status == "done", now=at(3))
        store.record_rewrite_usage(job, "fixture-model", {"prompt_tokens": 100, "completion_tokens": 40})
        store.mark_submitted(job, "prompt")
        store.mark_running(job, now=at(4))
        if status == "done":
            store.mark_done(job, [], now=at(10))
            store.add_feedback(job, "a", "good", "Great colors")
            store.record_call("ok", token_id="a", tool="send_feedback")
        else:
            store.fail_execution(job, "comfy_error: interrupted", now=at(14))
    store.record_call("invalid_input", token_id="a", tool="character_image", args={"brief": "No seed"})
    store.record_call("unauthorized", remote_addr="127.0.0.1")
    with store._write() as db:
        db.execute("UPDATE calls SET ts = ?", (at(1).isoformat(),))
        db.execute("UPDATE feedback SET ts = ?", (at(12).isoformat(),))
        db.execute("INSERT INTO calls (ts, outcome) VALUES ('2026-12-14', 'old')")
    cmd = [sys.executable, "scripts/usage_report.py", "--since", "2026-12-15"]
    data = json.loads(subprocess.check_output([*cmd, "--json"]))
    ada = data["by_person"]["Ada"]
    assert ada["calls"] == 5 and ada["accepted"] == 4 and ada["rejected"] == {"invalid_input": 1}
    assert ada["done"] == ada["prompt_fallback"] == 1 and ada["failed"] == {"comfy_error": 1}
    assert ada["queue_wait_s"] == {"median": 2, "p90": 2}
    assert ada["render_s"] == {"median": 8, "p90": 9.6}
    assert data["by_tool"]["character_image"]["feedback"] == {"good": 1}
    assert len(data["failures"]) == 3 and data["night_window"][0]["job_id"] == job
    assert (ada["rewrites"], ada["prompt_tokens"], ada["completion_tokens"]) == (2, 200, 80)
    assert ada["rewrite_models"] == {"fixture-model": 2} and ada["unpriced"] == {"fixture-model": 2}
    assert ada["cost_usd"] == 0.0 and data["unpriced_models"] == {"fixture-model": 2}
    output = subprocess.check_output(cmd, text=True)
    assert all(word in output for word in ("Great colors", "## Failures", "## Night window", "interrupted",
                                           "Rewrite tokens", "Counted but not costed"))
    pricing = tmp_path / "pricing.yaml"
    pricing.write_text("models:\n  fixture-model:\n    input: 1.0\n    output: 2.0\n")
    priced = json.loads(subprocess.check_output([*cmd, "--pricing", str(pricing), "--json"], text=True))
    assert priced["by_person"]["Ada"]["cost_usd"] == pytest.approx(360 / 1_000_000)
    assert not priced["unpriced_models"]
    assert "$0.0004" in subprocess.check_output([*cmd, "--pricing", str(pricing)], text=True)
