import json
from pathlib import Path

import pytest


@pytest.mark.parametrize("mode", ["t2v", "i2v", "flf2v"])
def test_ltx_graph(mode):
    schema = json.loads(Path("tests/fixtures/ltx_object_info.json").read_text())
    graph = json.loads(Path(f"workflows/ltx/{mode}.api.json").read_text())
    types = {"INT": (int,), "FLOAT": (int, float), "STRING": (str,), "BOOLEAN": (bool,)}
    for node in graph.values():
        kind, inputs = node["class_type"], node["inputs"]
        expected = schema[kind]["inputs"].copy()
        if kind == "ComfyMathExpression" and inputs["expression"] == "a/2":
            del expected["values.b"]
        assert inputs.keys() == expected.keys()
        for key, value in inputs.items():
            target = expected[key]
            if isinstance(value, list):
                source, index = value
                assert type(index) is int and index >= 0
                assert schema[graph[source]["class_type"]]["output"][index] in target.split(",")
            elif isinstance(target, list):
                assert value in target
            else:
                assert any(type(value) in types[t] for t in target.split(","))
        if kind == "LTXVDualCFGGuider":
            assert inputs["video_cfg"] == inputs["audio_cfg"] == 1
        if kind == "CreateVideo":
            assert inputs["fps"] == 24 and "audio" not in inputs
        if "frame_rate" in inputs:
            assert inputs["frame_rate"] == 24
    assert graph["348"]["class_type"] == "LTXVLatentUpsampler"
    assert graph["353"]["inputs"]["expression"] == graph["355"]["inputs"]["expression"] == "a/2"
    if mode == "flf2v":
        assert graph["208"]["inputs"] == {"eta": 0, "s_noise": 1}
        reference = json.loads(Path("workflows/ltx/i2v.api.json").read_text())
        assert graph["239"] == reference["397"] and graph["396"] == reference["396"]
        assert graph["371"] == reference["371"]
        assert graph["201"]["inputs"]["width"] == ["353", 1]
        assert graph["201"]["inputs"]["height"] == ["355", 1]
        assert graph["348"]["inputs"]["samples"] == ["200", 2]
        assert graph["219"]["inputs"]["samples"] == ["370", 2]
        for first, last, source, strength, concat, guider, crop, split in (
            ("206", "204", "201", 0.7, "210", "235", "200", "221"),
            ("357", "349", "348", 1.0, "340", "391", "370", "369"),
        ):
            a, b = graph[first]["inputs"], graph[last]["inputs"]
            assert (a["frame_idx"], b["frame_idx"]) == (0, -1)
            assert (a["image"], b["image"]) == (["199", 0], ["195", 0])
            assert a["strength"] == b["strength"] == strength
            assert a["latent"] == [source, 0] and b["latent"] == [first, 2]
            assert graph[concat]["inputs"]["video_latent"] == [last, 2]
            assert graph[crop]["inputs"]["latent"] == [split, 0]
            for index, key in enumerate(("positive", "negative")):
                assert b[key] == [first, index]
                assert graph[guider]["inputs"][key] == graph[crop]["inputs"][key] == [last, index]
    elif mode == "i2v":
        assert [graph[i]["inputs"]["strength"] for i in ("357", "349")] == [0.7, 1]


def test_video_params():
    from comfyui_mcp_server.mcp_server import validated_params, video_size
    from comfyui_mcp_server.services import ToolError

    assert video_size(1920, 1080) == (960, 512)
    assert video_size(832, 1024) == (640, 768)
    assert video_size(768, 640) == (768, 640)
    assert video_size(1090, 1200) == (640, 768)
    assert video_size(4096, 1) == (1024, 64)
    args = {"brief": "wave", "seed": 42}
    assert validated_params("broll_video", args) == {
        "seed": 42, "duration": 5, "aspect": "16:9 (Widescreen)",
    }
    for invalid in ({"duration": 1}, {"duration": 11}, {"duration": True}, {"aspect": "4:5"}):
        with pytest.raises(ToolError):
            validated_params("broll_video", args | invalid)
    for tool in ("character_video", "animate_image"):
        with pytest.raises(ToolError):
            validated_params(tool, args)


@pytest.mark.parametrize("tool,mode", [
    ("broll_video", "t2v"), ("animate_image", "i2v"), ("animate_image", "flf2v"), ("character_video", "flf2v"),
])
async def test_video_dispatch(tool, mode, tmp_path):
    from base64 import b64encode
    from datetime import datetime
    from unittest.mock import AsyncMock

    from comfyui_mcp_server.jobs import JobStore
    from comfyui_mcp_server.mcp_server import validated_params
    from comfyui_mcp_server.probe import BoxCapabilities, CapabilityProbe
    from comfyui_mcp_server.registry import load_registry
    from comfyui_mcp_server.scheduler import Dispatcher
    from comfyui_mcp_server.services import Services, ToolError

    registry = load_registry("config/registry.example.yaml")
    probe = CapabilityProbe(registry)
    model = registry.models["ltx25_" + mode]
    assert not model["enabled"]
    model["enabled"] = True
    probe.boxes["gpu-b"] = BoxCapabilities(True, "0.49.0", set(model["requires"]["node_classes"]))
    now = datetime.fromisoformat("2026-12-15T22:00:00+05:30")
    services = Services(registry, probe, JobStore(tmp_path), now=lambda: now)
    args = {"brief": "wave", "seed": 123, "duration": 10}
    if mode != "t2v":
        args["image"] = b64encode(Path("tests/fixtures/character.png").read_bytes()).decode()
    if tool == "animate_image":
        with pytest.raises(ToolError):
            validated_params(tool, args | {"last_image": "invalid"})
        if mode == "flf2v":
            args["last_image"] = args["image"]
        else:
            both = args | {"last_image": args["image"]}
            with pytest.raises(ToolError, match="tool_unavailable"):
                services.submit("owner", tool, both, validated_params(tool, both))
    params = validated_params(tool, args)
    job = services.submit("owner", tool, args, params)
    assert job["model"] == "ltx25_" + mode and job["status"] == "held_night_window"
    now = datetime.fromisoformat("2026-12-16T09:00:00+05:30")
    job = services.submit("owner", tool, args, params)
    assert job["status"] == "queued"
    client = AsyncMock()
    client.queue.return_value.busy = False
    client.upload.side_effect = ["first.png", "last.png"]
    client.queue_prompt.return_value = "prompt-id"
    from comfyui_mcp_server.prompting import Rewrite

    optimizer = AsyncMock()
    optimizer.optimize.return_value = Rewrite("motion", False)
    await Dispatcher(services, optimizer).dispatch(client, services.jobs.get_job(job["job_id"], "owner"))
    suffix = "_character" if tool == "character_video" else "" if mode == "t2v" else "_" + mode
    style = f"config/prompt_styles/ltx{suffix}.md"
    optimizer.optimize.assert_awaited_once_with("wave", style)
    assert "## System prompt" in Path(style).read_text()
    graph = client.queue_prompt.call_args.args[0]
    assert graph["198" if mode == "flf2v" else "362"]["inputs"]["value"] == 10
    assert graph["196" if mode == "flf2v" else "339"]["inputs"]["noise_seed"] == 123
    if mode != "t2v":
        assert graph["410"]["inputs"]["image"] == "first.png"
    if mode == "flf2v":
        assert graph["411"]["inputs"]["image"] == ("first.png" if tool == "character_video" else "last.png")
    stored = json.loads(services.jobs.get_job(job["job_id"], "owner")["params_json"])
    assert "image" not in stored and "last_image" not in stored
