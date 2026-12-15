from hashlib import sha256
from pathlib import Path
import stat
import subprocess
import sys

import httpx2
import pytest
from starlette.responses import JSONResponse
import yaml

from comfyui_mcp_server import auth
from comfyui_mcp_server.app import create_app
from comfyui_mcp_server.config import Settings


def _row(token, enabled=True):
    return {"id": token, "name": "Test", "sha256": sha256(token.encode()).hexdigest(), "enabled": enabled}


def test_auth_sha256_compare(monkeypatch):
    rows = [_row("one"), _row("two", False)]
    compare = auth.hmac.compare_digest
    calls = []

    def record(supplied, stored):
        calls.append((supplied, stored))
        return compare(supplied, stored)

    monkeypatch.setattr(auth.hmac, "compare_digest", record)
    assert auth.match_token(b"one", rows) == "one"
    assert calls == [(rows[0]["sha256"], row["sha256"]) for row in rows]


async def test_auth_rejects_unknown_and_missing():
    async def handler(scope, receive, send):
        await JSONResponse({"token": auth.authenticated_token_id.get()})(scope, receive, send)

    app = auth.BearerTokenMiddleware(handler, [_row("valid")])
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://testserver") as client:
        assert (await client.post("/mcp")).status_code == 401
        assert (await client.post("/mcp", headers={"Authorization": "Bearer unknown"})).status_code == 401
        response = await client.post("/mcp", headers={"Authorization": "Bearer valid"})
        assert response.json() == {"token": "valid"}
    assert auth.authenticated_token_id.get() is None


def test_empty_token_config_refuses_start(monkeypatch, tmp_path):
    monkeypatch.delenv("FRONT_DOOR_TOKENS_FILE", raising=False)
    with pytest.raises(ValueError, match="FRONT_DOOR_TOKENS_FILE"):
        create_app(Settings())
    path = tmp_path / "tokens.yaml"
    monkeypatch.setenv("FRONT_DOOR_TOKENS_FILE", str(path))
    for content in (None, "", "tokens: []", yaml.safe_dump({"tokens": [_row("off", False)]})):
        if content is not None:
            path.write_text(content)
            path.chmod(0o600)
        with pytest.raises(ValueError, match="FRONT_DOOR_TOKENS_FILE"):
            create_app(Settings())


def test_disabled_token_rejected():
    assert auth.match_token(b"disabled", [_row("disabled", False), _row("valid")]) is None


def test_mint_token_stores_hash_only(monkeypatch, tmp_path):
    path = tmp_path / "tokens.yaml"
    monkeypatch.setenv("FRONT_DOOR_TOKENS_FILE", str(path))
    script = Path(__file__).resolve().parents[1] / "tools/mint_token.py"
    issued = {}
    for token_id in ("first", "second"):
        result = subprocess.run([sys.executable, str(script), token_id, "Designer"],
                                check=True, capture_output=True, text=True)
        assert len(result.stdout.splitlines()) == 1
        token = result.stdout.strip()
        assert len(token) == 43
        assert token not in path.read_text()
        issued[token_id] = sha256(token.encode()).hexdigest()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert {row["id"]: row["sha256"] for row in auth.load_tokens()} == issued


async def test_startup_loads_and_probes_explicit_registry(monkeypatch, tmp_path, registry_data):
    tokens = tmp_path / "tokens.yaml"
    tokens.write_text(yaml.safe_dump({"tokens": [_row("valid")]}))
    tokens.chmod(0o600)
    monkeypatch.setenv("FRONT_DOOR_PROJECT_ROOT", str(Path(__file__).resolve().parents[1]))
    registry = tmp_path / "registry.yaml"
    registry.write_text(yaml.safe_dump(registry_data))
    monkeypatch.setenv("FRONT_DOOR_TOKENS_FILE", str(tokens))
    monkeypatch.setenv("MFD_REGISTRY", str(registry))
    monkeypatch.setenv("FRONT_DOOR_STATE_DIR", str(tmp_path / "state"))
    app = create_app(Settings())
    async with app.router.lifespan_context(app):
        assert app.state.capability_probe.available("klein_t2i")

    registry.write_text("version: 2")
    with pytest.raises(ValueError, match="registry"):
        create_app(Settings())


def test_tokens_require_private_permissions(tmp_path):
    path = tmp_path / "tokens.yaml"
    path.write_text(yaml.safe_dump({"tokens": [_row("valid")]}))
    for mode in (0o640, 0o601):
        path.chmod(mode)
        with pytest.raises(ValueError, match="permissions"):
            auth.load_tokens(str(path))
    path.chmod(0o600)
    assert auth.load_tokens(str(path)) == [_row("valid")]


async def test_duplicate_authorization_rejected():
    async def handler(scope, receive, send):
        pytest.fail("duplicate authorization reached the handler")

    app = auth.BearerTokenMiddleware(handler, [_row("valid")])
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://localhost") as client:
        headers = [("Authorization", "Bearer invalid"), ("Authorization", "Bearer valid")]
        for path in ("/mcp", "/outputs/job/0"):
            assert (await client.post(path, headers=headers)).status_code == 401


def test_main_disables_proxy_headers(monkeypatch):
    from comfyui_mcp_server import __main__

    monkeypatch.setattr(__main__, "configure", lambda: None)
    monkeypatch.setattr(__main__, "create_app", lambda settings: object())
    monkeypatch.setattr(__main__.uvicorn, "run", lambda app, **kwargs: (
        kwargs["proxy_headers"] is False and "forwarded_allow_ips" not in kwargs
        or pytest.fail("unsafe proxy configuration")
    ))
    __main__.main()
