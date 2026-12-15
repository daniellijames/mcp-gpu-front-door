"""Dependencies shared by the front-door transports."""

from dataclasses import dataclass
from collections.abc import Callable
from datetime import UTC, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from .event_log import event
from .jobs import JobStore, QueueFull
from .probe import CapabilityProbe
from .registry import Registry, load_registry


@dataclass
class Services:
    registry: Registry
    probe: CapabilityProbe
    jobs: JobStore
    now: Callable[[], datetime] = lambda: datetime.now(UTC)

    @classmethod
    def create(cls, settings):
        registry = load_registry(settings.registry)
        for model in registry.models.values():
            if model["enabled"] and model["character_reference"]:
                reference = Path(model["character_reference"]).expanduser()
                if reference.stat().st_size > 4 * 1024 * 1024:
                    raise ValueError("character_reference exceeds 4 MB")
        return cls(registry, CapabilityProbe(registry), JobStore(
            settings.state_dir, per_box_cap=settings.cap_per_token_per_box, global_cap=settings.cap_global
        ))

    def route(self, tool):
        entry = self.registry.tools.get(tool, {})
        return next((model for model in entry.get("models", [entry.get("model")])
                     if model and self.probe.available(model)), None)

    def health(self, generation_tools, utility_tools):
        tools = []
        for name in generation_tools:
            available = self.route(name) is not None
            item = {"name": name, "available": available}
            if not available:
                item["reason"] = "tool_unavailable"
            tools.append(item)
        tools.extend({"name": name, "available": True} for name in utility_tools)
        return {"tools": tools, "boxes": [
            {"id": box, "reachable": capabilities.reachable, "version": capabilities.version}
            for box, capabilities in sorted(self.probe.boxes.items())
        ]}

    def window_active(self, box, now):
        window = self.registry.night_window
        if box not in window["applies_to_boxes"]:
            return False
        local = now.astimezone(ZoneInfo(window["timezone"])).time()
        start, end = time.fromisoformat(window["start"]), time.fromisoformat(window["end"])
        return start <= local < end if start <= end else local >= start or local < end

    def submit(self, token, tool, args, params, *, client_name=None):
        if tool == "animate_image":
            # Guide count determines the graph. Never silently drop a last frame.
            model_id = "ltx25_flf2v" if "last_image" in args else "ltx25_i2v"
            if not self.probe.available(model_id):
                raise ToolError("tool_unavailable")
        else:
            model_id = self.route(tool)
        if model_id is None:
            raise ToolError("tool_unavailable")
        model = self.registry.models[model_id]
        tag = args.get("client_tag")
        box_id, family_id = model["box"], model["family"]
        box = self.registry.boxes[box_id]
        needed = self.registry.families[family_id]["ram_gb"]
        capacity = box["ram_gb"] + box["vram_gb"]
        if needed > capacity:
            raise ToolError("invalid_input", f"family requires {needed} GB, box has {capacity} GB RAM + VRAM")
        maximum = model["slots"].get("seed", {}).get("max")
        if maximum is not None and params["seed"] > maximum:
            raise ToolError("invalid_input", f"seed exceeds model maximum {maximum}")
        now = self.now()
        try:
            job_id = self.jobs.create_job(
                token_id=token, tool=tool, model=model_id, box=box_id, family=family_id,
                brief=args["brief"], client_tag=tag, client_name=client_name, params=params, now=now,
                held=self.window_active(box_id, now),
            )
        except QueueFull as exc:
            raise ToolError("queue_full", str(exc)) from None
        row = self.jobs.get_job(job_id, token)
        event("job_queued", job_id=job_id, token_id=token, status=row["status"], box=box_id, model=model_id)
        return {"job_id": job_id, **{key: row[key] for key in ("status", "model", "queue_position")}}


class ToolError(ValueError):
    def __init__(self, code, detail=None):
        super().__init__(code)
        self.code = code
        self.detail = detail
