from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import sqlite3

import pytest

from comfyui_mcp_server.jobs import InvalidTransition, JobStore, QueueFull


NOW = datetime(2026, 12, 15, tzinfo=UTC)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("FRONT_DOOR_STATE_DIR", str(tmp_path))
    return JobStore()


def create(store, token="owner", box="image"):
    return store.create_job(token_id=token, tool="character_image", model="klein", box=box,
                            family="klein", brief="A poster", params={"seed": 123}, now=NOW)


def prompting(store, job_id):
    store.start_prompting(job_id)
    store.record_submit_intent(job_id, "Final prompt", True, now=NOW)


def submitted(store, job_id):
    prompting(store, job_id)
    store.mark_submitted(job_id, "prompt")


def test_job_store_state_transitions(store):
    job = create(store)
    assert store.get_job(job, "owner")["status"] == "queued"
    store.set_reason(job, "box_busy")
    store.hold(job)
    assert store.get_job(job, "owner")["reason"] == "held_night_window"
    store.release(job)
    assert store.get_job(job, "owner")["reason"] is None

    store.start_prompting(job)
    assert store.jobs_for_recovery()[0]["attempts"] == 0
    store.requeue_prompting(job)
    prompting(store, job)
    assert store.jobs_for_recovery()[0]["submitted_at"] == NOW.isoformat(timespec="microseconds")
    store.requeue_prompting(job)
    prompting(store, job)
    store.mark_submitted(job, "recovered")
    row = store.get_job(job, "owner")
    assert row["status"] == "submitted"
    assert row["attempts"] == 2
    assert row["comfy_prompt_id"] == "recovered"
    assert row["prompt_fallback"] == 1 and row["final_prompt"] == "Final prompt"

    job = create(store)
    for expected_status in ("queued", "queued", "failed"):
        prompting(store, job)
        store.submit_connection_failed(job)
        assert store.get_job(job, "owner")["status"] == expected_status
    row = store.get_job(job, "owner")
    assert row["submit_failures"] == row["attempts"] == 3
    assert row["error"] == "comfy_error: box image unreachable on 3 consecutive submits"

    job = create(store)
    prompting(store, job)
    store.submit_rejected(job, "bad graph")
    assert store.get_job(job, "owner")["error"] == "comfy_error: bad graph"

    for running in (False, True):
        for event, error in (("done", None), ("execution", "comfy_error"), ("lost", "lost_by_comfyui"),
                             ("timeout", "timeout")):
            job = create(store)
            submitted(store, job)
            if running:
                store.mark_running(job, now=NOW + timedelta(seconds=3))
                assert store.get_job(job, "owner")["started_at"]
            store.set_reason(job, "temporary")
            if event == "done":
                store.mark_done(job, [{"name": "image.png"}])
                assert json.loads(store.get_job(job, "owner")["outputs_json"]) == [{"name": "image.png"}]
            elif event == "execution":
                store.fail_execution(job, error)
            elif event == "lost":
                store.fail_lost(job)
            else:
                store.fail_timeout(job, 5, now=NOW + timedelta(seconds=5))
            row = store.get_job(job, "owner")
            assert row["finished_at"] and row["reason"] is None
            assert row["error"] == error
            assert row["status"] == ("done" if event == "done" else "failed")


def test_invalid_transition_rejected(store):
    job = create(store)
    with pytest.raises(InvalidTransition):
        store.mark_running(job)
    store.start_prompting(job)
    with pytest.raises(InvalidTransition, match="intent required"):
        store.mark_submitted(job, "prompt")
    store.record_submit_intent(job, "Final", False, now=NOW)
    with pytest.raises(InvalidTransition, match="already recorded"):
        store.record_submit_intent(job, "Duplicate", False)
    store.mark_submitted(job, "prompt")
    with pytest.raises(InvalidTransition, match="timeout has not elapsed"):
        store.fail_timeout(job, 900, now=NOW)
    assert store.get_job(job, "owner")["status"] == "submitted"


def test_token_scoping_not_found(store):
    job = create(store)
    assert store.get_job(job, "other") is None
    assert store.get_job("unknown", "owner") is None
    assert store.get_job(job, "owner")["id"] == job


def test_queue_position_per_box(store):
    first = create(store, "other")
    other_box = create(store, box="video")
    second = create(store)
    assert store.get_job(second, "owner")["queue_position"] == 2
    assert store.get_job(other_box, "owner")["queue_position"] == 1
    store.hold(first)
    assert store.get_job(first, "other")["queue_position"] is None
    assert store.get_job(second, "owner")["queue_position"] == 1


def test_stale_after_24h(store):
    for held in (False, True):
        job = create(store)
        if held:
            store.hold(job)
        with pytest.raises(InvalidTransition):
            store.fail_stale(job, now=NOW + timedelta(hours=24))
        store.fail_stale(job, now=NOW + timedelta(hours=24, seconds=1))
        assert store.get_job(job, "owner")["error"] == "stale"


def test_wal_survives_reopen(store):
    job = create(store)
    submitted(store, job)
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    reopened = JobStore()
    assert reopened.get_job(job, "owner")["comfy_prompt_id"] == "prompt"
    assert [row["id"] for row in reopened.jobs_for_recovery()] == [job]


def test_queue_caps(store):
    for number in range(10):
        owner = f"owner-{number}"
        for _ in range(5):
            create(store, owner)
        with pytest.raises(QueueFull, match="5/5"):
            create(store, owner)
    with pytest.raises(QueueFull, match="50/50"):
        create(store, "extra")
