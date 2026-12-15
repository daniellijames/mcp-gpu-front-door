import json
from pathlib import Path

import pytest


@pytest.mark.parametrize("name", ["edit", "t2i"])
def test_ideogram_graph(name):
    # Trimmed image schemas with dynamic inputs expanded for the template choices.
    schema = json.loads(Path("tests/fixtures/ideogram_object_info.json").read_text())
    graph = json.loads(Path(f"workflows/ideogram/{name}.api.json").read_text())
    types = {"INT": (int,), "FLOAT": (int, float), "STRING": (str,), "BOOLEAN": (bool,)}
    missing = set()
    for node in graph.values():
        inputs = schema[node["class_type"]]["inputs"]
        assert node["inputs"].keys() == inputs.keys()
        for key, value in node["inputs"].items():
            expected = inputs[key]
            if isinstance(value, list):
                source, index = value
                assert type(index) is int and index >= 0
                assert schema[graph[source]["class_type"]]["output"][index] == expected
            elif isinstance(expected, list):
                if value not in expected:
                    missing.add((key, value))
            else:
                assert type(value) in types[expected]
    # These official files were still being installed at snapshot time.
    assert missing == {
        ("unet_name", "ideogram_4.6_int8_convrot.safetensors"),
        ("clip_name", "qwen3vl_8b_int8_convrot.safetensors"),
    }


@pytest.mark.parametrize("path", ["config/registry.example.yaml", "tests/fixtures/registry.yaml"])
def test_edit_routing(path, tmp_path):
    from comfyui_mcp_server.jobs import JobStore
    from comfyui_mcp_server.probe import BoxCapabilities, CapabilityProbe
    from comfyui_mcp_server.registry import load_registry
    from comfyui_mcp_server.services import Services

    registry = load_registry(Path(path), project_root=Path.cwd())
    probe = CapabilityProbe(registry)
    services = Services(registry, probe, JobStore(tmp_path))
    classes = frozenset(json.loads(Path("tests/fixtures/ideogram_object_info.json").read_text())) | {"KSampler"}
    probe.boxes["gpu-a"] = BoxCapabilities(True, "0.48.2", classes - {"Ideogram46Snapback"})
    assert services.route("edit_image") == "klein_edit"
    probe.boxes["gpu-a"] = BoxCapabilities(True, "0.48.2", classes)
    assert services.route("edit_image") == "ideogram46_edit"
    assert services.route("character_image") == "klein_character_edit"
    assert services.route("poster_with_text") == "klein_t2i"
    assert not probe.available("ideogram46_t2i")

    from base64 import b64encode

    image = b64encode(Path("tests/fixtures/character.png").read_bytes()).decode()
    args = {"brief": "Add a blue stripe", "client_tag": "Studio", "image": image, "seed": 42}
    job = services.submit("owner", "edit_image", args, {"image": image, "seed": 42})
    assert job["status"] == "queued" and job["model"] == "ideogram46_edit"
    assert services.jobs.get_job(job["job_id"], "owner")["client_tag"] == "Studio"
