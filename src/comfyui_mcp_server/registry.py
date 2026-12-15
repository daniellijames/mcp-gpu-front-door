"""Load the model registry and bind its slots to upstream workflows."""

from dataclasses import dataclass
from datetime import time
import json
import math
from .config import setting
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .config import Settings
from .workflows import Workflow, WorkflowDefinitionError, check_graph, parse_workflow, resolve_target


class RegistryError(ValueError):
    pass


@dataclass
class Registry:
    boxes: dict
    families: dict
    models: dict
    tools: dict
    night_window: dict
    workflows: dict[str, Workflow]

    def pinned_reference(self, model_id: str, slot: str) -> str | None:
        return self.models[model_id]["character_reference"] if slot == "reference_image" else None


def _mapping(value, path):
    if not isinstance(value, dict):
        raise RegistryError(f"{path}: expected a mapping")
    for key in value:
        if not isinstance(key, str) or not key:
            raise RegistryError(f"{path}: expected nonempty string keys")
    return value


def _fields(value, path, required, optional=None):
    _mapping(value, path)
    optional = optional or {}
    for key in value.keys() - required.keys() - optional.keys():
        raise RegistryError(f"{path}.{key}: unknown field")
    for key, kinds in (required | optional).items():
        if key not in value:
            if key in required:
                raise RegistryError(f"{path}.{key}: required")
            continue
        if type(value[key]) not in kinds:
            raise RegistryError(f"{path}.{key}: invalid type")


def _strings(items, path, choices=None):
    for index, item in enumerate(items):
        if not isinstance(item, str) or not item or (choices is not None and item not in choices):
            raise RegistryError(f"{path}[{index}]: invalid entry")


def _positive(value, path):
    if value is not None and (value <= 0 or not math.isfinite(value)):
        raise RegistryError(f"{path}: expected a positive finite number")


def _workflow(model_id, model, root, path):
    if model["workflow"] is None or model["slots"] is None:
        return None
    source = root / model["workflow"]
    try:
        graph = check_graph(json.loads(source.read_text()))
    except (OSError, ValueError) as exc:
        raise RegistryError(f"{path}.workflow: {exc}") from exc
    parameters = {}
    pinned_target = None
    targets = {}
    for name, slot in model["slots"].items():
        slot_path = f"{path}.slots.{name}"
        address = f'{slot["node"]}.{slot["input"]}'
        try:
            if slot["node"] not in graph:
                raise WorkflowDefinitionError("unknown node id")
            targets[name] = resolve_target(graph, address)
        except WorkflowDefinitionError as exc:
            raise RegistryError(f"{slot_path}: {exc}") from exc
        if name == "reference_image" and model["character_reference"] is not None:
            pinned_target = targets[name]
            continue
        parameter = {"target": address, "type": SLOT_TYPES[slot["type"]], "required": slot["default"] is None}
        if slot["default"] is not None:
            parameter["default"] = slot["default"]
        if slot["max"] is not None:
            parameter["maximum"] = slot["max"]
        parameters[name] = parameter
    if model["character_reference"] is not None:
        if pinned_target is None or model["slots"]["reference_image"]["type"] != "image":
            raise RegistryError(f"{path}.slots.reference_image: required image slot for character_reference")
        for name in parameters:
            if targets[name] == pinned_target:
                raise RegistryError(f"{path}.slots.{name}: targets the pinned character reference")
    try:
        return parse_workflow(model_id, graph, {"parameters": parameters}, source)
    except WorkflowDefinitionError as exc:
        raise RegistryError(f"{path}.slots: {exc}") from exc


NULL = type(None)
STRING = (str,)
STRING_OR_NULL = (str, NULL)
NUMBER = (int, float)
SLOT_TYPES = {"int": "integer", "string": "string", "image": "image"}


def load_registry(path=None, *, project_root=None) -> Registry:
    """Load an explicit YAML path or MFD_REGISTRY, resolving graphs from the project root."""
    path = path if path is not None else Settings.registry_path()
    if not path:
        raise RegistryError("MFD_REGISTRY: registry path required")
    path = Path(path)
    root = Path(setting("PROJECT_ROOT") or project_root or path.resolve().parent.parent)
    try:
        data = yaml.safe_load(path.read_text())
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise RegistryError(f"registry: {exc}") from exc
    _fields(data, "registry", {"version": (int,), "night_window": (dict,), **dict.fromkeys(
        ("boxes", "families", "models", "tools"), (dict,)
    )})
    if data["version"] != 1:
        raise RegistryError("version: expected 1")
    boxes, families, models, tools = (_mapping(data[key], key) for key in ("boxes", "families", "models", "tools"))
    for name, box in boxes.items():
        field = f"boxes.{name}"
        _fields(box, field, {"url": STRING, "name": STRING, "ram_gb": (int,), "vram_gb": (int,),
                             "comfyui_version_observed": STRING}, {"notes": STRING, "free_on_workflow_change": (bool,)})
        try:
            url = urlsplit(box["url"])
            if url.scheme not in {"http", "https"} or not url.hostname or url.port == 0 or url.query or url.fragment:
                raise ValueError("expected an HTTP base URL")
        except ValueError as exc:
            raise RegistryError(f"{field}.url: {exc}") from exc
        for key in ("ram_gb", "vram_gb"):
            _positive(box[key], f"{field}.{key}")
    window = data["night_window"]
    _fields(window, "night_window", {"start": STRING, "end": STRING, "timezone": STRING,
                                   "applies_to_boxes": (list,), "action": STRING})
    for key in ("start", "end"):
        try:
            if time.fromisoformat(window[key]).strftime("%H:%M") != window[key]:
                raise ValueError
        except ValueError as exc:
            raise RegistryError(f"night_window.{key}: expected HH:MM") from exc
    try:
        ZoneInfo(window["timezone"])
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise RegistryError("night_window.timezone: expected an IANA timezone") from exc
    if window["action"] != "hold_queued":
        raise RegistryError("night_window.action: expected hold_queued")
    _strings(window["applies_to_boxes"], "night_window.applies_to_boxes", boxes)
    for name, family in families.items():
        field = f"families.{name}"
        _fields(family, field, {"ram_gb": NUMBER, "vram_gb": (*NUMBER, NULL), "members": (list,)}, {"note": STRING})
        for key in ("ram_gb", "vram_gb"):
            _positive(family[key], f"{field}.{key}")
        _strings(family["members"], f"{field}.members")

    workflows = {}
    for name, model in models.items():
        field = f"models.{name}"
        _fields(model, field, {
            "box": STRING, "family": STRING, "workflow": STRING_OR_NULL, "slots": (dict, NULL),
            "requires": (dict,), "prompt_style": STRING, "timeout_s": (int,), "licence": (dict,),
            "enabled": (bool,), "character_reference": STRING_OR_NULL,
        }, {"encoder_box": (NULL,)})
        for key, choices in (("box", boxes), ("family", families)):
            if model[key] not in choices:
                raise RegistryError(f"{field}.{key}: unknown {key}")
        _positive(model["timeout_s"], f"{field}.timeout_s")
        requires = model["requires"]
        _fields(requires, f"{field}.requires", {"comfyui_min": STRING_OR_NULL, "node_classes": (list, NULL)})
        minimum = requires["comfyui_min"]
        if minimum is not None and not all(part.isascii() and part.isdecimal() for part in minimum.split(".")):
            raise RegistryError(f"{field}.requires.comfyui_min: expected a dotted numeric version")
        _strings(requires["node_classes"] or [], f"{field}.requires.node_classes")
        licence = model["licence"]
        _fields(licence, f"{field}.licence", {"commercial_ok": (bool, str, NULL), "note": STRING_OR_NULL})
        if isinstance(licence["commercial_ok"], str) and licence["commercial_ok"] != "conditional":
            raise RegistryError(f"{field}.licence.commercial_ok: expected true, false, conditional or null")
        if model["slots"] is not None:
            for slot_name, slot in _mapping(model["slots"], f"{field}.slots").items():
                slot_path = f"{field}.slots.{slot_name}"
                scalar = (str, int, float, bool, NULL)
                _fields(slot, slot_path, {"node": STRING, "input": STRING, "type": STRING,
                                          "default": scalar, "max": scalar})
                kind = slot["type"]
                if kind not in SLOT_TYPES:
                    raise RegistryError(f"{slot_path}.type: expected int, string or image")
                if slot["default"] is not None and type(slot["default"]) is not (int if kind == "int" else str):
                    raise RegistryError(f"{slot_path}.default: incompatible with {kind}")
                if slot["max"] is not None and (kind != "int" or type(slot["max"]) is not int):
                    raise RegistryError(f"{slot_path}.max: expected an integer slot bound")
                if slot["max"] is not None and slot["default"] is not None and slot["default"] > slot["max"]:
                    raise RegistryError(f"{slot_path}.default: exceeds max")
        workflow = _workflow(name, model, root, field)
        if workflow is not None:
            workflows[name] = workflow

    for name, tool in tools.items():
        field = f"tools.{name}"
        _fields(tool, field, {"description": STRING}, {"model": STRING, "models": (list,), "prompt_style": STRING})
        if ("model" in tool) == ("models" in tool) or tool.get("models") == []:
            raise RegistryError(f"{field}: expected one of model or a nonempty models list")
        if "model" in tool and tool["model"] not in models:
            raise RegistryError(f"{field}.model: unknown model")
        _strings(tool.get("models", []), f"{field}.models", models)
    return Registry(boxes, families, models, tools, window, workflows)
