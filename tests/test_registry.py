import json
from pathlib import Path

import pytest

from comfyui_mcp_server.registry import RegistryError


def test_registry_load(read_registry, registry_data):
    registry = read_registry(registry_data)
    assert registry.boxes["gpu-a"]["url"].startswith("http://127.0.0.1:")
    assert registry.models["klein_t2i"]["timeout_s"] == 900
    assert registry.tools["edit_image"]["models"] == ["ideogram46_edit", "klein_edit"]


def test_registry_malformed_refuses(read_registry, registry_data):
    registry_data["models"]["klein_t2i"]["timeout_s"] = True
    with pytest.raises(RegistryError, match=r"models\.klein_t2i\.timeout_s"):
        read_registry(registry_data)


def test_registry_unknown_null_stays_hidden(read_registry, registry_data):
    model = registry_data["models"]["ideogram46_edit"]
    model.update(workflow=None, slots=None)
    registry = read_registry(registry_data)
    assert registry.models["ideogram46_edit"]["workflow"] is None
    assert "ideogram46_edit" not in registry.workflows
    model["workflow"] = registry_data["models"]["klein_edit"]["workflow"]
    assert "ideogram46_edit" not in read_registry(registry_data).workflows


def test_slot_mapping_to_workflow_params(read_registry, registry_data):
    workflow = read_registry(registry_data).workflows["klein_edit"]
    assert workflow.parameters["seed"].type == "integer"
    assert workflow.parameters["prompt"].type == "string"
    assert workflow.parameters["reference_image"].type == "image"
    assert workflow.parameters["reference_image"].targets == [("100", "image")]
    assert workflow.input_schema()["properties"]["width"]["default"] == 832


def test_character_reference_overrides_slot_default(read_registry, registry_data):
    model = registry_data["models"]["klein_character_edit"]
    model["slots"]["reference_image"]["default"] = "ignored.png"
    registry = read_registry(registry_data)
    workflow = registry.workflows["klein_character_edit"]
    assert "reference_image" not in workflow.input_schema()["properties"]
    assert registry.pinned_reference("klein_character_edit", "reference_image") == model["character_reference"]


def test_registry_graph_root(monkeypatch, tmp_path):
    from pathlib import Path

    from comfyui_mcp_server.registry import load_registry

    root = Path(__file__).resolve().parents[1]
    fixture = root / "tests/fixtures/registry.yaml"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FRONT_DOOR_PROJECT_ROOT", str(root))
    assert "klein_t2i" in load_registry(fixture).workflows

    monkeypatch.delenv("FRONT_DOOR_PROJECT_ROOT")
    (tmp_path / "config").mkdir()
    (tmp_path / "workflows").symlink_to(root / "workflows", target_is_directory=True)
    registry = tmp_path / "config/registry.yaml"
    registry.write_text(fixture.read_text())
    monkeypatch.chdir(tmp_path / "config")
    assert "klein_t2i" in load_registry(registry).workflows


def test_shared_loaders_use_same_node_id(registry_data):
    ids = {}
    for model in registry_data["models"].values():
        if not model["workflow"]:
            continue
        graph = json.loads(Path(model["workflow"]).read_text())
        for node_id, node in graph.items():
            if "Loader" in node["class_type"]:
                key = model["family"], node["class_type"], json.dumps(node["inputs"], sort_keys=True)
                assert ids.setdefault(key, node_id) == node_id, key
