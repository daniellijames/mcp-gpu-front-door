from copy import deepcopy
from pathlib import Path

import pytest
from mcp import Client

from comfyui_mcp_server.auth import authenticated_token_id
from comfyui_mcp_server.mcp_server import create_mcp_server, validated_params
from comfyui_mcp_server.services import ToolError


async def test_tool_list_equals_d6_set(front_door, read_registry, registry_data, custom_comfy):
    expected = {"character_image", "poster_with_text", "edit_image", "job_status", "job_result", "send_feedback", "list_tools_health"}
    async with Client(create_mcp_server(front_door)) as client:
        assert {tool.name for tool in (await client.list_tools()).tools} == expected
    registry_data["boxes"]["gpu-b"]["url"] = custom_comfy[1]
    custom_comfy[0].classes.update({name: {} for name in front_door.probe.boxes["gpu-a"].node_classes})
    for name in ("ltx25_t2v", "ltx25_i2v", "ltx25_flf2v"):
        model = deepcopy(registry_data["models"]["klein_t2i"])
        registry_data["models"][name] = dict(model, box="gpu-b", family="ltx25")
    front_door.registry = front_door.probe.registry = read_registry(registry_data)
    await front_door.probe.refresh()
    async with Client(create_mcp_server(front_door)) as client:
        assert {tool.name for tool in (await client.list_tools()).tools} == expected | {"broll_video", "character_video", "animate_image"}


async def test_hidden_tool_returns_tool_unavailable(front_door):
    context = authenticated_token_id.set("owner")
    try:
        async with Client(create_mcp_server(front_door)) as client:
            response = await client.call_tool("broll_video", {"brief": "video"})
            assert response.structured_content == {"error": "tool_unavailable"}
    finally:
        authenticated_token_id.reset(context)


def test_brief_length_validation():
    for brief in ("", "x" * 2001, 1):
        with pytest.raises(ToolError, match="invalid_input"):
            validated_params("character_image", {"brief": brief})
    assert validated_params("character_image", {"brief": "x" * 2000, "seed": 2**63 - 1})["seed"] == 2**63 - 1
    for seed in (True, -1, 2**63):
        with pytest.raises(ToolError):
            validated_params("character_image", {"brief": "x", "seed": seed})


def test_aspect_pixel_mapping():
    for aspect, size in {
        "square": (1024, 1024), "portrait_4x5": (832, 1024),
        "portrait_9x16": (576, 1024), "landscape_16x9": (1024, 576),
    }.items():
        params = validated_params("character_image", {"brief": "x", "aspect": aspect})
        assert (params["width"], params["height"]) == size
        assert 0 <= params["seed"] < 2**32


def test_edit_image_base64_caps():
    from base64 import b64encode

    png = Path("tests/fixtures/character.png").read_bytes()
    def encode(data):
        return b64encode(data).decode()

    assert validated_params("edit_image", {"brief": "x", "image": encode(png)})
    for bad in (png + bytes(8 * 1024**2), png[:16] + (4097).to_bytes(4) + png[20:],
                png[:16] + (4096).to_bytes(4) * 2 + png[24:], b"text"):
        with pytest.raises(ToolError):
            validated_params("edit_image", {"brief": "x", "image": encode(bad)})


def test_no_url_inputs(comfy):
    before = list(comfy[0].requests)
    with pytest.raises(ToolError, match="invalid_input"):
        validated_params("edit_image", {"brief": "x", "image": f"{comfy[1]}/view"})
    assert comfy[0].requests == before


def test_queue_caps(front_door):
    front_door.jobs.per_box_cap = 1
    front_door.jobs.global_cap = 2
    args = {"brief": "x"}
    params = validated_params("poster_with_text", args)
    for token in ("one", "two"):
        front_door.submit(token, "poster_with_text", args, params)
    for token, scope in (("one", "1/1"), ("three", "2/2")):
        with pytest.raises(ToolError) as error:
            front_door.submit(token, "poster_with_text", args, params)
        assert error.value.code == "queue_full" and scope in error.value.detail


def test_ram_fit_rule(front_door):
    args = {"brief": "x"}
    params = validated_params("poster_with_text", args)
    front_door.registry.families["klein"]["ram_gb"] = 60.01
    with pytest.raises(ToolError) as error:
        front_door.submit("owner", "poster_with_text", args, params)
    assert error.value.code == "invalid_input" and "60.01" in error.value.detail
    front_door.registry.families["klein"]["ram_gb"] = 60
    assert front_door.submit("owner", "poster_with_text", args, params)["queue_position"] == 1


async def test_health_only_routes_generation(front_door, monkeypatch):
    from comfyui_mcp_server.mcp_server import GENERATION

    routed = []

    def route(name):
        routed.append(name)
        return None

    monkeypatch.setattr(front_door, "route", route)
    async with Client(create_mcp_server(front_door)) as client:
        response = await client.call_tool("list_tools_health", {})
    tools = {item["name"]: item for item in response.structured_content["tools"]}
    for name in ("job_status", "job_result", "send_feedback", "list_tools_health"):
        assert tools[name] == {"name": name, "available": True}
    assert set(routed) == set(GENERATION)


async def test_tool_internal_error_is_redacted(front_door, monkeypatch, caplog):
    import logging
    from uuid import uuid4

    from mcp import MCPError

    job = str(uuid4())

    def broken(*args, **kwargs):
        raise RuntimeError("sensitive exception detail")

    context = authenticated_token_id.set("owner")
    try:
        with caplog.at_level(logging.INFO, logger="model_front_door"):
            async with Client(create_mcp_server(front_door)) as client:
                monkeypatch.setattr(front_door.jobs, "get_job", broken)
                response = await client.call_tool("job_status", {"job_id": job})
                assert response.is_error and response.structured_content == {"error": "internal_error"}
                assert "sensitive exception detail" not in response.content[0].text
                monkeypatch.setattr(front_door, "route", broken)
                with pytest.raises(MCPError, match="internal_error") as exc:
                    await client.list_tools()
                assert exc.value.error.data == {"error": "internal_error"}
    finally:
        authenticated_token_id.reset(context)
    assert [record.mfd for record in caplog.records if hasattr(record, "mfd")] == [
        {"event": "internal_error", "detail": {}, "job_id": job, "token_id": "owner"},
        {"event": "internal_error", "detail": {}, "token_id": "owner"},
    ]
