"""Upstream transport checks adapted to the health and MCP routes."""


async def test_bearer_token(http_app):
    _, http = http_app
    assert (await http.get("/health")).status_code == 200
    assert (await http.post("/mcp", json={})).status_code == 401
    assert (await http.get("/api/workflows", headers={"Authorization": "Bearer owner"})).status_code == 404


async def test_mcp_over_streamable_http(http_app):
    app, http = http_app
    headers = {
        "Authorization": "Bearer owner",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "0"},
        },
    }
    async with app.router.lifespan_context(app):
        response = await http.post("/mcp", json=init, headers=headers)
    assert response.status_code == 200
    assert "comfyui-mcp-server" in response.text
