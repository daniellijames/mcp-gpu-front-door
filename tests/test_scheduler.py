from base64 import b64encode
from datetime import datetime, timedelta
from pathlib import Path

import httpx2
import pytest

from comfyui_mcp_server.mcp_server import validated_params
from comfyui_mcp_server.scheduler import Dispatcher, pick_job

BOX = "gpu-a"


def enqueue(dispatcher, tool="poster_with_text", owner="owner"):
    args = {"brief": "poster", "seed": 45}
    response = dispatcher.services.submit(owner, tool, args, validated_params(tool, args))
    return response["job_id"]


def row(dispatcher, job):
    return dispatcher.store.get_job(job, "owner")


def local(hour, minute):
    return datetime.fromisoformat(f"2026-12-15T{hour:02}:{minute:02}:00+05:30")


async def finish(dispatcher, comfy, job):
    comfy[0].duration = 0
    await dispatcher.tick(BOX)
    await dispatcher.tick(BOX)
    assert row(dispatcher, job)["status"] == "done"


def test_queue_family_order(dispatcher):
    worker, clock = dispatcher
    first = enqueue(worker)
    second = worker.store.create_job(token_id="owner", tool="poster_with_text", model="klein_t2i", box=BOX,
                                     family="other", brief="x", params={}, now=clock[0])
    waiting = worker.store.active_on_box(BOX)
    assert pick_job(waiting, "other", clock[0])["id"] == second
    assert pick_job(waiting, "klein", clock[0])["id"] == first


def test_queue_starvation_cap(dispatcher):
    worker, clock = dispatcher
    job = enqueue(worker)
    clock[0] += timedelta(seconds=601)
    worker.store.create_job(token_id="owner", tool="poster_with_text", model="klein_t2i", box=BOX,
                            family="other", brief="x", params={}, now=clock[0])
    assert pick_job(worker.store.active_on_box(BOX), "other", clock[0])["id"] == job


async def test_free_on_family_switch_and_window_end(dispatcher, comfy):
    worker, clock = dispatcher
    job = enqueue(worker)
    await finish(worker, comfy, job)
    comfy[0].version = "0.48.2"
    comfy[0].classes.update(dict.fromkeys(worker.registry.models["ideogram46_edit"]["requires"]["node_classes"], {}))
    await worker.probe.refresh()
    args = {"brief": "Add a stripe", "image": b64encode(Path("tests/fixtures/character.png").read_bytes()).decode()}
    edit = worker.services.submit("owner", "edit_image", args, validated_params("edit_image", args))
    assert edit["model"] == "ideogram46_edit"
    start = len(comfy[0].requests)
    await finish(worker, comfy, edit["job_id"])
    requests = comfy[0].requests[start:]
    assert requests.index(("POST", "/free")) < requests.index(("POST", "/prompt"))
    assert len(comfy[0].free_calls) == 1
    worker.registry.night_window["applies_to_boxes"] = [BOX]
    clock[0] = local(8, 59)
    await worker.tick(BOX)
    clock[0] = local(9, 0)
    await worker.tick(BOX)
    await worker.tick(BOX)
    assert len(comfy[0].free_calls) == 2
    assert all(call == {"unload_models": True, "free_memory": True} for call in comfy[0].free_calls)


async def test_night_window_hold(dispatcher, comfy):
    worker, clock = dispatcher
    worker.registry.night_window["applies_to_boxes"] = [BOX]
    clock[0] = local(21, 59)
    job = enqueue(worker)
    assert row(worker, job)["status"] == "queued"
    clock[0] = local(22, 0)
    await worker.tick(BOX)
    assert row(worker, job)["status"] == "held_night_window"
    assert row(worker, enqueue(worker))["status"] == "held_night_window"
    assert ("POST", "/prompt") not in comfy[0].requests


async def test_night_window_release(dispatcher, comfy):
    worker, clock = dispatcher
    worker.registry.night_window["applies_to_boxes"] = [BOX]
    clock[0] = local(8, 59)
    job = enqueue(worker)
    await worker.tick(BOX)
    assert row(worker, job)["status"] == "held_night_window"
    clock[0] = local(9, 0)
    await worker.tick(BOX)
    assert row(worker, job)["status"] == "submitted"
    assert comfy[0].requests.index(("POST", "/free")) < comfy[0].requests.index(("POST", "/prompt"))


async def test_box_busy_foreign_job(dispatcher, comfy):
    worker, _ = dispatcher
    client = worker.clients[BOX]
    await client.queue_prompt({"1": {"class_type": "foreign"}}, client_id="foreign")
    job = enqueue(worker)
    await worker.tick(BOX)
    assert row(worker, job)["reason"] == "box_busy"
    assert comfy[0].requests.count(("POST", "/prompt")) == 1
    assert not comfy[0].free_calls


async def test_submit_unreachable_three_strikes(dispatcher, monkeypatch, comfy):
    from comfyui_mcp_server.comfyui import ComfyUIError

    worker, _ = dispatcher
    job = enqueue(worker)

    async def disconnect(graph, *, client_id):
        raise ComfyUIError("connection refused") from httpx2.ConnectError("connection refused")

    monkeypatch.setattr(worker.clients[BOX], "queue_prompt", disconnect)
    for attempt in range(1, 4):
        await worker.tick(BOX)
        latest = row(worker, job)
        assert latest["submit_failures"] == attempt
        assert not worker.probe.boxes[BOX].reachable
        await worker.probe.refresh()
    assert latest["status"] == "failed" and latest["error"] == (
        f"comfy_error: box {BOX} unreachable on 3 consecutive submits"
    )


async def test_timeout_from_submitted_at(dispatcher):
    worker, clock = dispatcher
    worker.registry.models["klein_t2i"]["timeout_s"] = 5
    job = enqueue(worker)
    clock[0] += timedelta(seconds=600)
    await worker.tick(BOX)
    await worker.tick(BOX)
    assert row(worker, job)["status"] == "running"
    clock[0] += timedelta(seconds=5)
    await worker.tick(BOX)
    assert row(worker, job)["error"] == "timeout"


async def test_character_sheet_uploaded_once_per_sha(dispatcher, comfy, tmp_path):
    worker, _ = dispatcher
    job = enqueue(worker, "character_image")
    await finish(worker, comfy, job)
    reopened = Dispatcher(worker.services)
    try:
        await finish(reopened, comfy, enqueue(reopened, "character_image"))
    finally:
        await reopened.close()
    assert comfy[0].requests.count(("POST", "/upload/image")) == 1
    changed = tmp_path / "sheet.png"
    changed.write_bytes(Path("tests/fixtures/character.png").read_bytes() + b"changed")
    worker.registry.models["klein_character_edit"]["character_reference"] = str(changed)
    await finish(worker, comfy, enqueue(worker, "character_image"))
    assert comfy[0].requests.count(("POST", "/upload/image")) == 2


def test_released_job_starvation_uses_queued_at(dispatcher):
    worker, clock = dispatcher
    job = enqueue(worker)
    worker.store.hold(job)
    clock[0] += timedelta(hours=1)
    worker.store.release(job, now=clock[0])
    other = worker.store.create_job(token_id="owner", tool="poster_with_text", model="klein_t2i", box=BOX,
                                    family="other", brief="x", params={}, now=clock[0])
    assert pick_job(worker.store.active_on_box(BOX), "other", clock[0])["id"] == other


async def test_pre_submit_disconnect_does_not_strike(dispatcher, monkeypatch):
    from comfyui_mcp_server.comfyui import ComfyUIError

    worker, _ = dispatcher
    job = enqueue(worker, "character_image")
    client = worker.clients[BOX]

    async def disconnect(*args, **kwargs):
        raise ComfyUIError("connection refused") from httpx2.ConnectError("connection refused")

    with monkeypatch.context() as patch:
        patch.setattr(client, "upload", disconnect)
        await worker.tick(BOX)
    latest = row(worker, job)
    assert (latest["status"], latest["reason"], latest["submit_failures"]) == ("queued", "box_unreachable", 0)
    assert not worker.probe.boxes[BOX].reachable

    await worker.probe.refresh()
    monkeypatch.setattr(client, "queue", disconnect)
    await worker.dispatch(client, latest)
    latest = row(worker, job)
    assert (latest["status"], latest["reason"], latest["submit_failures"]) == ("queued", "box_unreachable", 0)
    assert not worker.probe.boxes[BOX].reachable


async def test_scheduler_store_errors_leave_box_reachable(dispatcher, monkeypatch, caplog):
    import logging
    import sqlite3

    from comfyui_mcp_server.jobs import InvalidTransition

    worker, _ = dispatcher
    job = enqueue(worker)
    for error in (InvalidTransition("invalid transition"), sqlite3.OperationalError("database busy")):
        def broken(*args, **kwargs):
            raise error

        with monkeypatch.context() as patch, caplog.at_level(logging.INFO, logger="model_front_door"):
            patch.setattr(worker.store, "set_final_prompt", broken)
            await worker.tick(BOX)
        assert worker.probe.boxes[BOX].reachable
        assert row(worker, job)["status"] == "prompting"
        worker.store.requeue_prompting(job, now=worker.now())
    assert [r.message for r in caplog.records].count("store_error") == 2


async def test_output_stream_caps_and_paths(dispatcher, comfy, monkeypatch):
    from comfyui_mcp_server import scheduler
    from comfyui_mcp_server.http_routes import job_result
    from tools.fake_comfyui import PNG

    worker, _ = dispatcher
    comfy[0].duration = 0
    history = comfy[0].history

    def with_outputs():
        entries = history()
        for entry in entries.values():
            entry["outputs"] = {"10": {"images": files}}
        return entries

    monkeypatch.setattr(comfy[0], "history", with_outputs)
    good = {"type": "output", "filename": "out.png", "subfolder": ""}
    files = [good]
    monkeypatch.setattr(scheduler, "MAX_OUTPUT_FILE_BYTES", len(PNG) - 1)
    job = enqueue(worker)
    await worker.tick(BOX)
    await worker.tick(BOX)
    assert row(worker, job)["error"] == "comfy_error: output too large"
    assert not list((worker.store.path.parent / "outputs" / job).iterdir())

    monkeypatch.setattr(scheduler, "MAX_OUTPUT_FILE_BYTES", len(PNG))
    monkeypatch.setattr(scheduler, "MAX_OUTPUT_JOB_BYTES", len(PNG) * 2 - 1)
    files = [good, good]
    job = enqueue(worker)
    await worker.tick(BOX)
    await worker.tick(BOX)
    assert row(worker, job)["error"] == "comfy_error: output too large"
    assert not list((worker.store.path.parent / "outputs" / job).iterdir())

    for field in ("filename", "subfolder"):
        for unsafe in ("../bad.png", "/bad.png", chr(92) + "bad.png"):
            files = [dict(good, **{field: unsafe})]
            count = comfy[0].requests.count(("GET", "/view"))
            job = enqueue(worker)
            await worker.tick(BOX)
            await worker.tick(BOX)
            assert row(worker, job)["error"] == "comfy_error: output unavailable"
            assert comfy[0].requests.count(("GET", "/view")) == count

    files = [good]
    job = enqueue(worker)
    await finish(worker, comfy, job)
    path = worker.store.path.parent / "outputs" / job / "0.png"
    with path.open("r+b") as image:
        image.truncate(8 * 1024 * 1024)
    assert len(job_result(worker.store, row(worker, job))[1]) == 1
    with path.open("ab") as image:
        image.write(b"x")
    data, images = job_result(worker.store, row(worker, job))
    assert data["outputs"][0]["url"] == f"/outputs/{job}/0"
    assert images == []


async def test_dispatch_rechecks_character_reference(dispatcher, comfy, tmp_path):
    worker, _ = dispatcher
    reference = tmp_path / "reference.png"
    with reference.open("wb") as image:
        image.truncate(4 * 1024 * 1024 + 1)
    worker.registry.models["klein_character_edit"]["character_reference"] = str(reference)
    job = enqueue(worker, "character_image")
    await worker.tick(BOX)
    assert row(worker, job)["status"] == "failed"
    assert ("POST", "/upload/image") not in comfy[0].requests
    assert ("POST", "/prompt") not in comfy[0].requests


async def test_poster_uses_tool_prompt_style(dispatcher, comfy):
    from unittest.mock import AsyncMock

    from comfyui_mcp_server.prompting import Rewrite

    worker, _ = dispatcher
    worker.prompter = AsyncMock()
    worker.prompter.optimize.return_value = Rewrite('A headline reading "Studio Open"', False)
    job = enqueue(worker)
    await finish(worker, comfy, job)
    worker.prompter.optimize.assert_awaited_once_with("poster", "config/prompt_styles/poster.md")
    assert row(worker, job)["final_prompt"] == 'A headline reading "Studio Open"'


@pytest.mark.parametrize("box,first,second,should_free", [
    ("gpu-b", "broll_video", "character_video", True),
    ("gpu-b", "broll_video", "broll_video", False),
    ("gpu-a", "poster_with_text", "character_image", False),
])
async def test_free_on_workflow_change(front_door, comfy, box, first, second, should_free):
    server = comfy[0]
    server.duration = 0
    server.version = "0.49.0"
    for name in ("ltx25_t2v", "ltx25_flf2v"):
        model = front_door.registry.models[name]
        model["enabled"] = True
        server.classes.update(dict.fromkeys(model["requires"]["node_classes"], {}))
    await front_door.probe.refresh()
    front_door.registry.night_window["applies_to_boxes"] = []
    worker = Dispatcher(front_door)
    try:
        enqueue(worker, first)
        await worker.tick(box)
        await worker.tick(box)
        start = len(server.requests)
        args = {"brief": "wave", "seed": 45}
        if second == "character_video":
            args["image"] = b64encode(Path("tests/fixtures/character.png").read_bytes()).decode()
        front_door.submit("owner", second, args, validated_params(second, args))
        await worker.tick(box)
        assert server.requests.count(("POST", "/prompt")) == 2
        posts = [path for method, path in server.requests[start:] if method == "POST" and path != "/upload/image"]
        assert posts == (["/free", "/prompt"] if should_free else ["/prompt"])
    finally:
        await worker.close()
