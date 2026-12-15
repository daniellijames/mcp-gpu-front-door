"""GET-only capability checks for boxes with enabled models."""

import asyncio
from dataclasses import dataclass
import time

import httpx2

from .event_log import event
from .registry import Registry

PROBE_INTERVAL_S = 300
UNREACHABLE_INTERVAL_S = 60


@dataclass(frozen=True)
class BoxCapabilities:
    reachable: bool
    version: str | None = None
    node_classes: frozenset[str] = frozenset()


def _version(value: str) -> tuple[int, ...]:
    parts = value.split(".")
    if not all(part.isascii() and part.isdecimal() for part in parts):
        raise ValueError("expected numeric version")
    numbers = [int(part) for part in parts]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


class CapabilityProbe:
    def __init__(self, registry: Registry):
        self.registry = registry
        self.boxes: dict[str, BoxCapabilities] = {}
        self._due: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self.changed = asyncio.Event()

    def available(self, model_id: str) -> bool:
        model = self.registry.models.get(model_id)
        if model is None:
            return False
        box = self.boxes.get(model["box"])
        requires = model["requires"]
        classes = requires["node_classes"]
        if not (model["enabled"] and model_id in self.registry.workflows and box and box.reachable
                and classes and box.node_classes.issuperset(classes)):
            return False
        minimum = requires["comfyui_min"]
        if minimum is None:
            return True
        try:
            return box.version is not None and _version(box.version) >= _version(minimum)
        except ValueError:
            return False

    def mark_unreachable(self, box_id: str) -> None:
        self._set_capabilities(box_id, BoxCapabilities(False))
        self._due[box_id] = time.monotonic() + UNREACHABLE_INTERVAL_S
        self._wake.set()

    def _set_capabilities(self, box_id, capabilities):
        if self.boxes.get(box_id) != capabilities:
            self.boxes[box_id] = capabilities
            self.changed.set()

    async def _check(self, client, box_id):
        try:
            url = self.registry.boxes[box_id]["url"].rstrip("/")
            stats = await client.get(f"{url}/system_stats")
            stats.raise_for_status()
            info = await client.get(f"{url}/object_info")
            info.raise_for_status()
            version = stats.json().get("system", {}).get("comfyui_version")
            classes = info.json()
            if not isinstance(classes, dict):
                raise ValueError("invalid object info")
            self._set_capabilities(box_id, BoxCapabilities(
                True, version if isinstance(version, str) else None, frozenset(classes)
            ))
            self._due[box_id] = time.monotonic() + PROBE_INTERVAL_S
        except Exception:
            self.mark_unreachable(box_id)
            event("box_unreachable", box=box_id)

    async def refresh(self, *, due_only: bool = False) -> None:
        async with self._lock:
            now = time.monotonic()
            enabled = {model["box"] for model in self.registry.models.values() if model["enabled"]}
            async with httpx2.AsyncClient(timeout=5, trust_env=False) as client:
                await asyncio.gather(*(
                    self._check(client, box_id) for box_id in enabled
                    if not due_only or self._due.get(box_id, 0) <= now
                ))

    async def run(self) -> None:
        """Probe immediately, then recheck each box at its own deadline."""
        while True:
            self._wake.clear()
            await self.refresh(due_only=True)
            deadline = min(self._due.values(), default=time.monotonic() + PROBE_INTERVAL_S)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=max(0, deadline - time.monotonic()))
            except TimeoutError:
                continue
