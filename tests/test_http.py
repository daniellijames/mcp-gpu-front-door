from datetime import UTC, datetime, timedelta

from mcp import Client

from comfyui_mcp_server.auth import authenticated_token_id
from comfyui_mcp_server.config import Settings
from comfyui_mcp_server.http_routes import retention_sweep
from comfyui_mcp_server.mcp_server import create_mcp_server
from test_scheduler import enqueue, finish


async def test_health(http_app):
    _, client = http_app
    response = await client.get("/health")
    assert response.status_code == 200 and response.json() == {"ok": True}


async def test_output_auth_scoped(http_app, comfy):
    app, client = http_app
    worker = app.state.dispatcher
    await worker.probe.refresh()
    job = enqueue(worker)
    await finish(worker, comfy, job)
    url = f"/outputs/{job}/0"
    assert (await client.get(url)).status_code == 404
    assert (await client.get(url, headers={"Authorization": "Bearer other"})).status_code == 404
    assert (await client.get(url, headers={"Authorization": "Bearer owner"})).content.startswith(b"\x89PNG")
    context = authenticated_token_id.set("other")
    try:
        async with Client(create_mcp_server(app.state.services)) as mcp:
            response = await mcp.call_tool("job_result", {"job_id": job})
            assert response.structured_content == {"error": "not_found"}
    finally:
        authenticated_token_id.reset(context)


async def test_output_path_traversal_rejected(http_app, comfy):
    app, client = http_app
    worker = app.state.dispatcher
    await worker.probe.refresh()
    job = enqueue(worker)
    await finish(worker, comfy, job)
    headers = {"Authorization": "Bearer owner"}
    for path in (f"/outputs/{job}/..%2Fjobs.db", f"/outputs/{job}/-1", f"/outputs/..%2F{job}/0",
                 f"/outputs/{job}/1", f"/outputs/{job}/%2B0"):
        assert (await client.get(path, headers=headers)).status_code == 404


async def test_retention_sweep(http_app, comfy):
    app, client = http_app
    worker = app.state.dispatcher
    await worker.probe.refresh()
    job = enqueue(worker)
    await finish(worker, comfy, job)
    store = worker.store
    retention_sweep(store, datetime.now(UTC) + timedelta(days=15), 14)
    row = store.get_job(job, "owner")
    assert row["status"] == "done" and row["outputs_expired"]
    assert not list((store.path.parent / "outputs" / job).iterdir())
    path = f"/outputs/{job}/0"
    assert (await client.get(path, headers={"Authorization": "Bearer owner"})).status_code == 404


async def test_log_redaction(http_app, comfy, gateway, caplog):
    import logging
    from base64 import b64encode
    from pathlib import Path

    from comfyui_mcp_server.event_log import EventFormatter
    from comfyui_mcp_server.mcp_server import validated_params
    from comfyui_mcp_server.prompting import Prompter

    app, _ = http_app
    worker = app.state.dispatcher
    gateway_secret = "gateway-test-secret"
    token_secret = "designer-bearer-secret"
    worker.prompter = Prompter(Settings(gateway_url=gateway[1], gateway_key=gateway_secret, gateway_model="echo"))
    comfy[0].classes.update({"LoadImage": {}, "ReferenceMultiLatent": {}})
    await worker.probe.refresh()
    image = b64encode(Path("tests/fixtures/character.png").read_bytes()).decode()
    args = {"brief": f"{gateway_secret} {token_secret} {image}", "image": image}
    with caplog.at_level(logging.INFO, logger="model_front_door"):
        job = worker.services.submit("owner", "edit_image", args, validated_params("edit_image", args))["job_id"]
        await finish(worker, comfy, job)
    records = [EventFormatter().format(item) for item in caplog.records if item.name == "model_front_door"]
    assert len(records) >= 4 and any('"event": "job_done"' in line for line in records)
    assert all(secret not in "\n".join(records) for secret in (gateway_secret, token_secret, image))


async def test_mcp_request_size_limit(http_app, comfy):
    import base64
    from pathlib import Path
    import zlib

    app, client = http_app
    comfy[0].classes.update({"LoadImage": {}, "ReferenceMultiLatent": {}})
    headers = {
        "Authorization": "Bearer owner",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    async def chunks():
        for _ in range(23):
            yield b"x" * (1024 * 1024)

    png = Path("tests/fixtures/character.png").read_bytes()
    assert png[-8:-4] == b"IEND"
    ancillary = b"ruNd" + bytes(8 * 1024 * 1024 - len(png) - 12)
    image = (png[:-12] + (len(ancillary) - 4).to_bytes(4, "big") + ancillary
             + zlib.crc32(ancillary).to_bytes(4, "big") + png[-12:])
    assert len(image) == 8 * 1024 * 1024
    async with app.router.lifespan_context(app):
        assert (await client.post("/mcp", headers=headers, content=b"x" * (23 * 1024 * 1024))).status_code == 413
        assert (await client.post("/mcp", headers=headers, content=chunks())).status_code == 413
        init = await client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "designer", "version": "1"}},
        })
        headers["Mcp-Session-Id"] = init.headers["Mcp-Session-Id"]
        await client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "method": "notifications/initialized",
        })
        response = await client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "edit_image", "arguments": {
                "brief": "Edit this image", "image": base64.b64encode(image).decode(),
            }},
        })
    assert response.status_code == 200
    job_id = response.json()["result"]["structuredContent"]["job_id"]
    store = app.state.services.jobs
    assert store.get_job(job_id, "owner")["client_name"] == "designer"
    with store._connect() as db:
        call = db.execute("SELECT * FROM calls WHERE job_id=?", (job_id,)).fetchone()
    assert (call["client_name"], call["client_version"]) == ("designer", "1")


async def test_mcp_dns_rebinding_protection(http_app, monkeypatch, tmp_path):
    import httpx2

    from comfyui_mcp_server.app import create_app

    app, client = http_app
    headers = {
        "Authorization": "Bearer owner",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "0"}},
    }
    async with app.router.lifespan_context(app):
        assert (await client.post("/mcp", json=request, headers=headers)).status_code == 200
        assert (await client.post("/mcp", json=request, headers={
            **headers, "Host": "untrusted.example:8765",
        })).status_code == 421
        assert (await client.post("/mcp", json=request, headers={
            **headers, "Origin": "https://untrusted.example",
        })).status_code == 403

    monkeypatch.setenv("FRONT_DOOR_ALLOWED_HOSTS", " models.example:*, alternate.example:9000 ")
    configured = create_app(Settings(
        registry=str(tmp_path / "registry.yaml"),
        tokens_file=str(tmp_path / "tokens.yaml"),
        state_dir=tmp_path / "configured-state",
    ))
    async with configured.router.lifespan_context(configured), httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=configured), base_url="http://localhost:8765",
    ) as custom:
        assert (await custom.post("/mcp", json=request, headers=headers)).status_code == 421
        for host in ("models.example:8765", "alternate.example:9000"):
            assert (await custom.post("/mcp", json=request, headers={**headers, "Host": host})).status_code == 200


async def test_job_tools_report_prompt_fallback(http_app, comfy):
    app, _ = http_app
    worker = app.state.dispatcher
    await worker.probe.refresh()
    job = enqueue(worker)
    context = authenticated_token_id.set("owner")
    try:
        async with Client(create_mcp_server(app.state.services)) as client:
            queued = await client.call_tool("job_status", {"job_id": job})
            assert queued.structured_content["prompt_fallback"] is False
            await finish(worker, comfy, job)
            for name in ("job_status", "job_result"):
                response = await client.call_tool(name, {"job_id": job})
                assert response.structured_content["prompt_fallback"] is True
    finally:
        authenticated_token_id.reset(context)
