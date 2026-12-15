from contextlib import contextmanager
from http.server import HTTPServer
from pathlib import Path
import sys
from threading import Thread

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.fake_comfyui import FakeComfyUI, GRAPH, PNG
from tools.fake_gateway import Handler


@contextmanager
def serve(server):
    with server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def comfy(tmp_path):
    with serve(FakeComfyUI(0, tmp_path / "state.json", GRAPH, "error", version="0.44.0")) as instance:
        yield instance


@pytest.fixture
def gateway():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.delay = 0
    server.fail = False
    with serve(server) as instance:
        yield instance


@pytest.fixture
def registry_data(comfy):
    import yaml

    data = yaml.safe_load((ROOT / "tests/fixtures/registry.yaml").read_text())
    for box in data["boxes"].values():
        box["url"] = comfy[1]
    return data


@pytest.fixture
def read_registry(tmp_path):
    import yaml

    from comfyui_mcp_server.registry import load_registry

    def load(data):
        path = tmp_path / "registry.yaml"
        path.write_text(yaml.safe_dump(data))
        return load_registry(path, project_root=ROOT)

    return load


@pytest.fixture
def custom_comfy(tmp_path):
    object_info = tmp_path / "objects.json"
    object_info.write_text('["CustomNode"]')
    with serve(FakeComfyUI(0, tmp_path / "state.json", GRAPH, "error", "0.48.0", object_info)) as instance:
        yield instance


@pytest.fixture
async def front_door(tmp_path, read_registry, registry_data, comfy):
    from comfyui_mcp_server.jobs import JobStore
    from comfyui_mcp_server.probe import CapabilityProbe
    from comfyui_mcp_server.services import Services

    comfy[0].classes.update({"LoadImage": {}, "ReferenceMultiLatent": {}})
    registry = read_registry(registry_data)
    probe = CapabilityProbe(registry)
    await probe.refresh()
    return Services(registry, probe, JobStore(tmp_path / "front-door"))


@pytest.fixture
async def dispatcher(front_door):
    from datetime import UTC, datetime

    from comfyui_mcp_server.scheduler import Dispatcher

    clock = [datetime(2026, 12, 15, 12, tzinfo=UTC)]
    front_door.now = lambda: clock[0]
    dispatcher = Dispatcher(front_door)
    try:
        yield dispatcher, clock
    finally:
        await dispatcher.close()


@pytest.fixture
async def http_app(tmp_path, registry_data, monkeypatch):
    monkeypatch.setenv("FRONT_DOOR_PROJECT_ROOT", str(ROOT))
    monkeypatch.delenv("FRONT_DOOR_ALLOWED_HOSTS", raising=False)
    from hashlib import sha256

    import httpx2
    import yaml

    from comfyui_mcp_server.app import create_app
    from comfyui_mcp_server.config import Settings

    registry = tmp_path / "registry.yaml"
    registry.write_text(yaml.safe_dump(registry_data))
    tokens = tmp_path / "tokens.yaml"
    tokens.write_text(yaml.safe_dump({"tokens": [{
        "id": token, "name": token, "sha256": sha256(token.encode()).hexdigest(), "enabled": True,
    } for token in ("owner", "other")]}))
    tokens.chmod(0o600)
    app = create_app(Settings(registry=str(registry), tokens_file=str(tokens), state_dir=tmp_path / "state"))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://localhost:8765") as client:
        yield app, client
    await app.state.dispatcher.close()


@pytest.fixture(scope="session", autouse=True)
def character_pixel():
    """Use the fake server's single pixel for upload and reference tests."""
    path = ROOT / "tests/fixtures/character.png"
    with path.open("xb") as stream:
        stream.write(PNG)
    try:
        yield
    finally:
        path.unlink()
