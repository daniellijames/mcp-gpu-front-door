from contextlib import closing
import socket

from mcp import Client

from comfyui_mcp_server.mcp_server import create_mcp_server

from comfyui_mcp_server.probe import CapabilityProbe


async def test_probe_available(comfy, read_registry, registry_data):
    probe = CapabilityProbe(read_registry(registry_data))
    await probe.refresh()
    assert probe.available("klein_t2i")
    assert comfy[0].requests == [("GET", "/system_stats"), ("GET", "/object_info")]


async def test_probe_hides_unmet_requires(read_registry, registry_data):
    requires = registry_data["models"]["klein_t2i"]["requires"]
    for classes in (None, [], ["MissingNode"]):
        requires["node_classes"] = classes
        probe = CapabilityProbe(read_registry(registry_data))
        await probe.refresh()
        assert not probe.available("klein_t2i")


async def test_ideogram_stays_hidden(comfy, read_registry, registry_data, front_door):
    model = registry_data["models"]["ideogram46_edit"]
    comfy[0].classes.update(dict.fromkeys(model["requires"]["node_classes"], {}))
    registry_data["tools"]["edit_image"]["models"] = ["ideogram46_edit"]
    for enabled, version in [(False, "0.48.2"), (True, "0.44.0")]:
        model["enabled"] = enabled
        comfy[0].version = version
        front_door.registry = front_door.probe.registry = read_registry(registry_data)
        await front_door.probe.refresh()
        assert not front_door.probe.available("ideogram46_edit")
        async with Client(create_mcp_server(front_door)) as client:
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert names.isdisjoint({"edit_image", "ideogram46_edit"})
            health = (await client.call_tool("list_tools_health", {})).structured_content
            tools = {tool["name"]: tool for tool in health["tools"]}
            assert "ideogram46_edit" not in tools
            assert tools["edit_image"]["available"] is False

    comfy[0].version = "0.48.0"
    await front_door.probe.refresh()
    assert front_door.route("edit_image") == "ideogram46_edit"


async def test_probe_skips_boxes_without_enabled_models(comfy, custom_comfy, read_registry, registry_data):
    registry_data["boxes"]["gpu-b"]["url"] = custom_comfy[1]
    probe = CapabilityProbe(read_registry(registry_data))
    await probe.refresh()
    assert comfy[0].requests == [("GET", "/system_stats"), ("GET", "/object_info")]
    assert custom_comfy[0].requests == []
    assert set(probe.boxes) == {"gpu-a"}


async def test_unreachable_box_hidden(read_registry, registry_data):
    with closing(socket.socket()) as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        registry_data["boxes"]["gpu-a"]["url"] = f"http://127.0.0.1:{unavailable.getsockname()[1]}"
        probe = CapabilityProbe(read_registry(registry_data))
        await probe.refresh()
    assert not probe.boxes["gpu-a"].reachable
    assert not probe.available("klein_t2i")


async def test_probe_exception_isolated(read_registry, registry_data, caplog):
    import logging

    registry_data["models"]["klein_t2i"]["box"] = "gpu-b"
    probe = CapabilityProbe(read_registry(registry_data))
    probe.registry.boxes["gpu-a"]["url"] = None
    with caplog.at_level(logging.INFO, logger="model_front_door"):
        await probe.refresh()
    assert not probe.boxes["gpu-a"].reachable
    assert probe.available("klein_t2i")
    assert ("box_unreachable", {"box": "gpu-a"}) in [
        (record.mfd["event"], record.mfd["detail"]) for record in caplog.records if hasattr(record, "mfd")
    ]


def test_unknown_model_unavailable(read_registry, registry_data):
    assert CapabilityProbe(read_registry(registry_data)).available("unknown") is False
