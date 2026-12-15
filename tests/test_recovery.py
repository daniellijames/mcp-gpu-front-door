from datetime import timedelta

import httpx2

from test_scheduler import BOX, enqueue, row


def intent(worker, job, *, recorded=True):
    worker.store.start_prompting(job)
    if recorded:
        worker.store.record_submit_intent(job, "final", False, now=worker.now())


async def test_recovery_resume_done(dispatcher, comfy):
    worker, _ = dispatcher
    comfy[0].duration = 0
    job = enqueue(worker)
    await worker.tick(BOX)
    assert row(worker, job)["status"] == "submitted"
    await worker.recover()
    assert row(worker, job)["status"] == "done"


async def test_recovery_resume_still_running(dispatcher, comfy):
    worker, _ = dispatcher
    comfy[0].duration = 60
    job = enqueue(worker)
    await worker.tick(BOX)
    await worker.recover()
    assert row(worker, job)["status"] == "running"


async def test_recovery_lost_by_comfyui(dispatcher, comfy):
    worker, clock = dispatcher
    job = enqueue(worker)
    await worker.tick(BOX)
    prompt_id = row(worker, job)["comfy_prompt_id"]
    async with httpx2.AsyncClient(trust_env=False) as client:
        (await client.post(f"{comfy[1]}/_fake/drop/{prompt_id}")).raise_for_status()

    async def advance(seconds):
        assert seconds == 10 and row(worker, job)["status"] == "submitted"
        clock[0] += timedelta(seconds=seconds)

    await worker.recover(sleep=advance)
    assert row(worker, job)["error"] == "lost_by_comfyui"


async def test_prompting_recovery_by_client_id(dispatcher, comfy):
    worker, _ = dispatcher
    job = enqueue(worker)
    intent(worker, job)
    comfy[0].duration = 0
    prompt_id = await worker.clients[BOX].queue_prompt({"1": {"class_type": "anything"}}, client_id=job)
    await worker.recover()
    assert row(worker, job)["comfy_prompt_id"] == prompt_id
    assert row(worker, job)["status"] == "submitted"
    await worker.tick(BOX)
    assert row(worker, job)["status"] == "done"


async def test_prompting_attempts_zero_requeued(dispatcher):
    worker, _ = dispatcher
    job = enqueue(worker)
    intent(worker, job, recorded=False)
    await worker.recover()
    assert row(worker, job)["status"] == "queued"


async def test_prompting_recovery_not_found_requeued(dispatcher):
    worker, clock = dispatcher
    job = enqueue(worker)
    intent(worker, job)

    async def advance(seconds):
        assert seconds == 10 and row(worker, job)["status"] == "prompting"
        clock[0] += timedelta(seconds=seconds)

    await worker.recover(sleep=advance)
    assert row(worker, job)["status"] == "queued"


async def test_recovery_bounded_history_and_real_entry_shape(dispatcher):
    from uuid import uuid4

    from comfyui_mcp_server.comfyui import ComfyUIClient

    worker, _ = dispatcher
    for in_queue in (False, True):
        job = enqueue(worker)
        intent(worker, job)
        prompt_id = str(uuid4())
        graph = {"9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "ComfyUI"}}}
        prompt = [0, prompt_id, graph, {"client_id": job}, ["9"]]
        queue = {"queue_running": [prompt] if in_queue else [], "queue_pending": []}
        history = {} if in_queue else {prompt_id: {
            "prompt": prompt,
            "outputs": {"9": {"images": [{"filename": "ComfyUI_00001_.png", "subfolder": "", "type": "output"}]}},
            "status": {"completed": True, "status_str": "success", "messages": []},
        }}
        requests = []

        def respond(request):
            requests.append(request.url.path)
            if request.url.path == "/queue":
                return httpx2.Response(200, json=queue)
            assert request.url.path == "/history"
            assert request.url.params["max_items"] == "200"
            return httpx2.Response(200, json=history)

        client = ComfyUIClient("http://127.0.0.1", transport=httpx2.MockTransport(respond))
        try:
            await worker.reconcile_prompting(client, row(worker, job))
        finally:
            await client.aclose()
        assert row(worker, job)["comfy_prompt_id"] == prompt_id
        assert requests == ["/queue", "/history"]
