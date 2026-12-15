"""Process-level tests using the pinned MCP client and loopback fixtures."""

import asyncio
from base64 import b64encode
from contextlib import asynccontextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
import pytest
import yaml


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


async def until(read, predicate, *, timeout=15):
    async with asyncio.timeout(timeout):
        while True:
            value = await read()
            if predicate(value):
                return value
            await asyncio.sleep(0.1)


class Stack:
    def __init__(self, path, gateway):
        self.path = path
        self.fake_port = free_port()
        self.port = free_port()
        self.fake_url = f"http://127.0.0.1:{self.fake_port}"
        self.url = f"http://127.0.0.1:{self.port}"
        self.fake_state = path / "fake.json"
        registry = yaml.safe_load(Path("tests/fixtures/registry.yaml").read_text())
        for box in registry["boxes"].values():
            box["url"] = self.fake_url
        registry_file = path / "registry.yaml"
        registry_file.write_text(yaml.safe_dump(registry))
        objects = sorted({node for model in registry["models"].values()
                          for node in model["requires"]["node_classes"] or []})
        self.object_info = path / "objects.json"
        self.object_info.write_text(json.dumps(objects))
        tokens = path / "tokens.yaml"
        tokens.write_text(yaml.safe_dump({"tokens": [{
            "id": f"designer-{index}", "name": f"Designer {index}", "enabled": True,
            "sha256": sha256(self.token(index).encode()).hexdigest(),
        } for index in range(3)]}))
        tokens.chmod(0o600)
        self.env = dict(os.environ, MFD_REGISTRY=str(registry_file), FRONT_DOOR_TOKENS_FILE=str(tokens),
                        FRONT_DOOR_PROJECT_ROOT=str(Path.cwd()),
                        FRONT_DOOR_STATE_DIR=str(path / "app-state"), MFD_HOST="127.0.0.1", MFD_PORT=str(self.port),
                        GATEWAY_URL=gateway[1], GATEWAY_KEY="local-gateway-fixture", GATEWAY_MODEL="echo",
                        PYTHONPATH=str(Path("src").resolve()))
        self.env.pop("FRONT_DOOR_ALLOWED_HOSTS", None)
        self.processes = []

    @staticmethod
    def token(index):
        return f"local-test-credential-{index}"

    def launch(self, name, *args, **env):
        log_path = self.path / f"{name}.log"
        with log_path.open("ab") as log:
            process = subprocess.Popen([sys.executable, *args], env=self.env | env,
                                       stdout=log, stderr=subprocess.STDOUT)
        self.processes.append(process)
        return process, log_path

    async def ready(self, process, log_path, url):
        async with httpx2.AsyncClient(trust_env=False, timeout=1) as client:
            async def check():
                if process.poll() is not None:
                    raise AssertionError(log_path.read_text())
                try:
                    return (await client.get(url)).status_code
                except httpx2.TransportError:
                    return None

            await until(check, lambda status: status == 200)

    async def start_fake(self, *, seconds=0.15, interrupted="error"):
        self.fake, log = self.launch(
            "comfy", "tools/fake_comfyui.py", "--port", str(self.fake_port), "--state", str(self.fake_state),
            "--object-info", str(self.object_info), "--interrupted", interrupted, FAKE_JOB_SECONDS=str(seconds),
        )
        await self.ready(self.fake, log, f"{self.fake_url}/system_stats")

    async def start_server(self):
        self.server, log = self.launch("front-door", "-m", "comfyui_mcp_server")
        await self.ready(self.server, log, f"{self.url}/health")

    def kill(self, process):
        process.kill()
        process.wait(timeout=5)

    @asynccontextmanager
    async def client(self, owner=0):
        async with httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {self.token(owner)}"}, trust_env=False, timeout=10,
        ) as http:
            transport = streamable_http_client(f"{self.url}/mcp", http_client=http, terminate_on_close=False)
            async with Client(transport, read_timeout_seconds=10) as client:
                yield client, http

    async def running(self, job_id):
        async with httpx2.AsyncClient(trust_env=False, timeout=5) as http:
            async def read():
                return (await http.get(f"{self.fake_url}/queue")).json()["queue_running"]

            await until(read, lambda entries: any(entry[3].get("client_id") == job_id for entry in entries))

    def close(self):
        for process in reversed(self.processes):
            if process.poll() is None:
                self.kill(process)


@pytest.fixture
def stack(tmp_path, gateway):
    instance = Stack(tmp_path, gateway)
    try:
        yield instance
    finally:
        instance.close()


async def call(client, name, **arguments):
    return (await client.call_tool(name, arguments)).structured_content


async def terminal(client, job, *, timeout=20):
    async def read():
        return await call(client, "job_status", job_id=job)

    return await until(read, lambda status: status.get("status") in ("done", "failed"), timeout=timeout)


async def test_end_to_end_image_job(stack):
    await stack.start_fake()
    await stack.start_server()
    async with stack.client() as (client, http):
        response = await call(client, "character_image", brief="A character with a blue umbrella", seed=1337)
        job = response["job_id"]
        assert response["status"] == "queued"
        assert (await terminal(client, job))["status"] == "done"
        result = await client.call_tool("job_result", {"job_id": job})
        assert any(item.type == "image" for item in result.content)
        output = result.structured_content["outputs"][0]["url"]
        assert (await http.get(f"{stack.url}{output}")).content.startswith(b"\x89PNG")
        graph = next(iter(json.loads(stack.fake_state.read_text()).values()))["entry"][2]
        assert graph["100"]["inputs"]["image"].startswith("character_")


async def test_job_result_delivers_image_above_sse_event_limit(stack):
    await stack.start_fake()
    await stack.start_server()
    async with stack.client() as (client, http):
        response = await call(client, "character_image", brief="A character with a blue umbrella")
        job = response["job_id"]
        assert (await terminal(client, job))["status"] == "done"
        path, = (stack.path / "app-state" / "outputs" / job).glob("*.png")
        image = path.read_bytes().ljust(1200 * 1024, b"\x00")
        path.write_bytes(image)

        result = await client.call_tool("job_result", {"job_id": job})
        assert not result.is_error
        assert result.structured_content["status"] == "done"
        inline, = [item for item in result.content if item.type == "image"]
        assert inline.data == b64encode(image).decode()
        output = result.structured_content["outputs"][0]["url"]
        assert (await http.get(f"{stack.url}{output}")).content == image


async def test_end_to_end_edit_image(stack):
    await stack.start_fake()
    await stack.start_server()
    async with stack.client() as (client, _):
        image = b64encode(Path("tests/fixtures/character.png").read_bytes()).decode()
        response = await call(client, "edit_image", brief="Make the background blue", image=image, aspect="square")
        assert (await terminal(client, response["job_id"]))["status"] == "done"
        graph = next(iter(json.loads(stack.fake_state.read_text()).values()))["entry"][2]
        assert graph["100"]["inputs"]["image"].startswith("edit_")
        assert graph["7"]["inputs"]["width"] == graph["7"]["inputs"]["height"] == 1024

    events = (stack.path / "front-door.log").read_text().splitlines()
    assert any(json.loads(line)["event"] == "job_done" for line in events)
    assert not any(secret in line for secret in (image, stack.token(0), "local-gateway-fixture") for line in events)


async def test_serial_one_job_per_box(stack):
    await stack.start_fake()
    await stack.start_server()

    async def designer(owner):
        async with stack.client(owner) as (client, _):
            jobs = [(await call(client, "poster_with_text", brief=f"Poster {index}"))["job_id"]
                    for index in range(3)]
            for job in jobs:
                assert (await terminal(client, job, timeout=50))["status"] == "done"

    await asyncio.gather(*(designer(owner) for owner in range(3)))
    async with httpx2.AsyncClient(trust_env=False) as http:
        assert (await http.get(f"{stack.fake_url}/_fake/metrics")).json() == {"peak_active": 1}
    assert len(json.loads(stack.fake_state.read_text())) == 9


async def test_escape_matrix(stack):
    await stack.start_fake()
    await stack.start_server()
    async with httpx2.AsyncClient(trust_env=False) as http:
        assert (await http.post(f"{stack.url}/mcp", json={})).status_code == 401
    async with stack.client() as (client, _):
        for name in ("run_raw_workflow", "run_workflow", "create_upload_url"):
            assert (await client.call_tool(name, {})).is_error
        assert await call(client, "edit_image", brief="edit", image=f"{stack.fake_url}/view") == {
            "error": "invalid_input", "detail": "image must be base64 PNG or JPEG",
        }
        brief = "A poster mentioning /var/private/reference.png"
        response = await call(client, "poster_with_text", brief=brief)
        assert (await terminal(client, response["job_id"]))["status"] == "done"
        graph = next(iter(json.loads(stack.fake_state.read_text()).values()))["entry"][2]
        prompt = graph["4"]["inputs"].pop("text")
        assert prompt == brief and "/var/private" not in json.dumps(graph)


async def test_availability_notification(stack):
    from mcp.server.subscriptions import ToolsListChanged

    await stack.start_fake(seconds=4)
    await stack.start_server()
    async with stack.client() as (client, _):
        assert "poster_with_text" in {tool.name for tool in (await client.list_tools()).tools}
        async with asyncio.timeout(12), client.listen(tools_list_changed=True) as subscription:
            job = (await call(client, "poster_with_text", brief="A notification poster"))["job_id"]
            await stack.running(job)
            stack.kill(stack.fake)
            async for event in subscription:
                assert isinstance(event, ToolsListChanged)
                break
            else:
                pytest.fail("subscription ended without an availability change")
        assert "poster_with_text" not in {tool.name for tool in (await client.list_tools()).tools}


async def test_mcp_server_restart_recovery(stack):
    await stack.start_fake(seconds=4)
    await stack.start_server()
    async with stack.client() as (client, _):
        job = (await call(client, "poster_with_text", brief="A restart poster"))["job_id"]
        await stack.running(job)
    stack.kill(stack.server)
    await stack.start_server()
    async with stack.client() as (client, _):
        assert (await terminal(client, job))["status"] == "done"
        assert (await call(client, "job_result", job_id=job))["outputs"]
    assert len(json.loads(stack.fake_state.read_text())) == 1


async def test_comfyui_restart_recovery(stack):
    await stack.start_fake(seconds=4)
    await stack.start_server()
    async with stack.client() as (client, _):
        job = (await call(client, "poster_with_text", brief="A second restart poster"))["job_id"]
        await stack.running(job)
        stack.kill(stack.fake)
        await stack.start_fake(seconds=4, interrupted="drop")
        status = await terminal(client, job, timeout=80)
        assert status["status"] == "failed" and status["error"] == "lost_by_comfyui"


async def test_health_and_submit_wait_cli(stack):
    await stack.start_fake()
    await stack.start_server()

    async def cli(script, *args):
        process = await asyncio.create_subprocess_exec(
            sys.executable, f"scripts/{script}", "--url", f"{stack.url}/mcp",
            "--token-env", "TEST_CLI_TOKEN", *args,
            env=os.environ | {"TEST_CLI_TOKEN": stack.token(0)},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        assert process.returncode == 0, stderr.decode()
        return stdout.decode().strip()

    async with stack.client() as (client, _):
        health = await call(client, "list_tools_health")
        assert any(t["name"] == "character_video" and not t["available"] for t in health["tools"])

    job = await cli("submit_and_wait.py", "submit", "poster_with_text", '{"brief":"A studio poster"}')
    status = await cli("submit_and_wait.py", "wait", job, "--timeout", "10")
    assert json.loads(status) == {"status": "done", "error": None}
