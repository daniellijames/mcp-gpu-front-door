"""Serial dispatch and polling, with one worker per enabled box."""

import asyncio
from contextlib import ExitStack
from datetime import datetime, time, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx2

from .comfyui import ComfyUIClient, ComfyUIError
from .image_inputs import decode_image
from .event_log import event
from .prompting import Rewrite
from .jobs import IN_COMFYUI, InvalidTransition

TICK_SECONDS = 2
STARVATION = timedelta(seconds=600)
STALE = timedelta(hours=24)
MISSING_CONFIRMATION = timedelta(seconds=10)
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mov", ".mkv"}
MAX_OUTPUT_FILE_BYTES = 512 * 1024 * 1024
MAX_OUTPUT_JOB_BYTES = 1024 * 1024 * 1024


class OutputTooLarge(Exception):
    pass


def pick_job(waiting, family, now):
    return next((row for row in waiting if now - datetime.fromisoformat(row["queued_at"]) > STARVATION),
                next((row for row in waiting if row["family"] == family), waiting[0]))


class Dispatcher:
    def __init__(self, services, prompter=None):
        self.services = services
        self.prompter = prompter
        self.store = services.jobs
        self.registry = services.registry
        self.probe = services.probe
        self.now = services.now
        enabled = {model["box"] for model in self.registry.models.values() if model["enabled"]}
        self.clients = {
            box: ComfyUIClient(self.registry.boxes[box]["url"], timeout=10) for box in sorted(enabled)
        }
        self.window_retry = {}
        self.window_seen = set()
        self.missing_since = {}

    async def recover(self, sleep=asyncio.sleep):
        """Reconcile durable intents before dispatch starts on any box."""
        async def recover_box(box, rows):
            client = self.clients[box]
            for row in rows:
                try:
                    if row["status"] == "prompting" and row["attempts"] == 0:
                        self.store.requeue_prompting(row["id"], now=self.now())
                        continue
                    capabilities = self.probe.boxes.get(box)
                    if not capabilities or not capabilities.reachable:
                        continue
                    await self.advance(client, row)
                except (InvalidTransition, sqlite3.Error):
                    event("store_error", job_id=row["id"], token_id=row["token_id"], box=box)
                except (ComfyUIError, httpx2.TransportError):
                    self.missing_since.pop(row["id"], None)
                    self.probe.mark_unreachable(box)
                except (ValueError, KeyError, TypeError, IndexError):
                    self.missing_since.pop(row["id"], None)
                    event("comfy_error", job_id=row["id"], token_id=row["token_id"], box=box)
            candidates = [row for row in rows if row["id"] in self.missing_since]
            if candidates:
                await sleep(MISSING_CONFIRMATION.total_seconds())
                for row in candidates:
                    try:
                        await self.advance(client, row)
                    except (InvalidTransition, sqlite3.Error):
                        event("store_error", job_id=row["id"], token_id=row["token_id"], box=box)
                    except (ComfyUIError, httpx2.TransportError):
                        self.missing_since.pop(row["id"], None)
                        self.probe.mark_unreachable(box)
                        break
                    except (ValueError, KeyError, TypeError, IndexError):
                        self.missing_since.pop(row["id"], None)
                        event("comfy_error", job_id=row["id"], token_id=row["token_id"], box=box)

        try:
            rows = self.store.jobs_for_recovery()
        except sqlite3.Error:
            event("store_error")
            return
        await asyncio.gather(*(
            recover_box(box, [row for row in rows if row["box"] == box]) for box in self.clients
        ))

    async def close(self):
        await asyncio.gather(*(client.aclose() for client in self.clients.values()))

    async def run_box(self, box):
        while True:
            await self.tick(box)
            await asyncio.sleep(TICK_SECONDS)

    def window_boundary(self, box, now):
        window = self.registry.night_window
        if box not in window["applies_to_boxes"]:
            return None
        zone = ZoneInfo(window["timezone"])
        local = now.astimezone(zone)
        end = datetime.combine(local.date(), time.fromisoformat(window["end"]), zone)
        return (end if end <= local else end - timedelta(days=1)).isoformat()

    async def tick(self, box):
        try:
            await self._tick(box)
        except (InvalidTransition, sqlite3.Error):
            event("store_error", box=box)

    async def _tick(self, box):
        now = self.now()
        held = self.services.window_active(box, now)
        if held:
            self.window_seen.add(box)
        for row in self.store.active_on_box(box):
            if row["status"] in ("queued", "held_night_window") and now - datetime.fromisoformat(
                row["created_at"]
            ) > STALE:
                self.store.fail_stale(row["id"], now=now)
            elif held and row["status"] == "queued":
                self.store.hold(row["id"])
            elif not held and row["status"] == "held_night_window":
                self.window_seen.add(box)
                self.store.release(row["id"], now=now)
        rows = self.store.active_on_box(box)
        waiting = [row for row in rows if row["status"] == "queued"]
        capabilities = self.probe.boxes.get(box)
        if not capabilities or not capabilities.reachable:
            self.wait_reason(waiting, "box_unreachable")
            return
        client = self.clients[box]
        active = next((row for row in rows if row["status"] in (*IN_COMFYUI, "prompting")), None)
        try:
            if active:
                await self.advance(client, active)
                return
            if held:
                return
            boundary = self.window_boundary(box, now)
            window_free = (
                boundary is not None and (bool(waiting) or box in self.window_seen)
                and boundary != self.store.last_window_free(box)
            )
            if not waiting and not window_free:
                return
            if window_free and box in self.window_retry and now < self.window_retry[box]:
                self.wait_reason(waiting, "box_busy")
                return
            if (await client.queue()).busy:
                self.wait_reason(waiting, "box_busy")
                if window_free:
                    self.window_retry[box] = now + timedelta(seconds=60)
                return
            previous = self.store.last_dispatch(box)
            if window_free:
                await client.free()
                self.store.save_window_free(box, boundary)
                self.window_retry.pop(box, None)
                self.window_seen.discard(box)
                previous = None
            if waiting:
                self.wait_reason(waiting, None)
                eligible = [row for row in waiting if self.probe.available(row["model"])]
                if not eligible:
                    return
                job = pick_job(eligible, previous["family"] if previous else None, now)
                if previous and (
                    previous["family"] != job["family"]
                    or self.registry.boxes[box].get("free_on_workflow_change", False)
                    and self.registry.models.get(previous["model"], {}).get("workflow")
                    != self.registry.models[job["model"]]["workflow"]
                ):
                    await client.free()
                await self.dispatch(client, job)
        except (InvalidTransition, sqlite3.Error):
            raise
        except (ComfyUIError, httpx2.TransportError):
            if active:
                self.missing_since.pop(active["id"], None)
            self.probe.mark_unreachable(box)
            event("box_unreachable", box=box)
            self.wait_reason(waiting, "box_unreachable")
        except (ValueError, KeyError, TypeError, IndexError):
            if active:
                self.missing_since.pop(active["id"], None)
            event("comfy_error", box=box)

    def wait_reason(self, waiting, reason):
        for row in waiting:
            if row["reason"] != reason:
                self.store.set_reason(row["id"], reason)

    async def optimize(self, row, model) -> Rewrite:
        if self.prompter is None:
            return Rewrite(row["brief"], True)
        style = self.registry.tools.get(row["tool"], {}).get("prompt_style", model["prompt_style"])
        return await self.prompter.optimize(row["brief"], style)

    async def dispatch(self, client, row):
        job_id = row["id"]
        model = self.registry.models[row["model"]]
        workflow = self.registry.workflows[row["model"]]
        self.store.start_prompting(job_id, now=self.now())
        event("job_prompting", job_id=job_id, token_id=row["token_id"])
        self.store.record_submit_intent(job_id, row["brief"], True, now=self.now())
        params = json.loads(row["params_json"])
        values = {key: value for key, value in params.items() if key in workflow.parameters and key != "last_image"}
        overrides = {}
        posting = False
        try:
            if model["character_reference"]:
                reference = Path(model["character_reference"]).expanduser()
                if reference.stat().st_size > 4 * 1024 * 1024:
                    raise ValueError("character_reference exceeds 4 MB")
                data = reference.read_bytes()
                digest = sha256(data).hexdigest()
                uploaded = self.store.character_upload(row["box"], digest)
                if uploaded is None:
                    uploaded = await client.upload(data, f"character_{digest[:8]}.png")
                    self.store.save_character_upload(row["box"], digest, uploaded)
                slot = model["slots"]["reference_image"]
                overrides[f'{slot["node"]}.{slot["input"]}'] = uploaded
            elif "image" in params:
                for key, slot in (("image", "reference_image"), ("last_image", "last_image")):
                    if key in params:
                        data, extension, _, _ = decode_image(params[key])
                        name = f"edit_{sha256(data).hexdigest()[:16]}.{extension}"
                        values[slot] = await client.upload(data, name)
                if row["tool"] == "character_video":
                    values["last_image"] = values["reference_image"]
            result = await self.optimize(row, model)
            self.store.set_final_prompt(job_id, result.prompt, result.fallback)
            self.store.record_rewrite_usage(job_id, result.model, result.usage)
            if result.fallback:
                event("gateway_fallback", job_id=job_id, token_id=row["token_id"])
            values["prompt"] = result.prompt
            graph = workflow.build(workflow.validate(values), overrides)
            if self.services.window_active(row["box"], self.now()):
                self.store.requeue_prompting(job_id, now=self.now())
                self.store.hold(job_id)
                return
            if (await client.queue()).busy:
                self.store.requeue_prompting(job_id, now=self.now())
                self.store.set_reason(job_id, "box_busy")
                return
            posting = True
            prompt_id = await client.queue_prompt(graph, client_id=job_id)
            self.store.mark_submitted(job_id, prompt_id)
            event("job_submitted", job_id=job_id, token_id=row["token_id"])
        except ComfyUIError as exc:
            event("comfy_error", job_id=job_id, token_id=row["token_id"], http_status=exc.status)
            if exc.status is None:
                self.probe.mark_unreachable(row["box"])
                # An accepted request can lose its response. Reconcile that
                # intent before permitting another submit on this box.
                cause = exc.__cause__
                if not posting:
                    self.store.requeue_prompting(job_id, now=self.now(), reason="box_unreachable")
                elif isinstance(cause, (httpx2.ConnectError, httpx2.ConnectTimeout)):
                    self.store.submit_connection_failed(job_id, now=self.now())
            else:
                self.store.submit_rejected(job_id, f"HTTP {exc.status}", now=self.now())
        except (InvalidTransition, sqlite3.Error):
            raise
        except (OSError, ValueError, TypeError, KeyError):
            if posting:
                event("comfy_error", job_id=job_id, token_id=row["token_id"])
            else:
                self.store.submit_rejected(job_id, "could not prepare the workflow", now=self.now())

    def confirm_missing(self, row):
        job_id = row["id"]
        now = self.now()
        first = self.missing_since.setdefault(job_id, now)
        if now >= first + MISSING_CONFIRMATION:
            if row["status"] == "prompting":
                self.store.requeue_prompting(job_id, now=now)
            else:
                self.store.fail_lost(job_id, now=now)
                event("job_failed", job_id=job_id, token_id=row["token_id"], error="lost_by_comfyui")
            self.missing_since.pop(job_id, None)

    async def reconcile_prompting(self, client, row):
        job_id = row["id"]
        if row["attempts"] == 0:
            self.store.requeue_prompting(job_id, now=self.now())
            return
        queue = await client.queue()
        entries = queue.running + queue.pending
        entries.extend(entry["prompt"] for entry in (await client.history(max_items=200)).values() if "prompt" in entry)
        for entry in entries:
            if isinstance(entry[3], dict) and entry[3].get("client_id") == job_id:
                self.store.mark_submitted(job_id, str(UUID(entry[1])))
                self.missing_since.pop(job_id, None)
                return
        self.confirm_missing(row)

    async def advance(self, client, row):
        if row["status"] == "prompting":
            await self.reconcile_prompting(client, row)
            return
        job_id, prompt_id = row["id"], row["comfy_prompt_id"]
        entry = (await client.history(prompt_id)).get(prompt_id)
        if entry:
            self.missing_since.pop(job_id, None)
            status = entry.get("status", {})
            if status.get("status_str") == "error":
                self.store.fail_execution(job_id, "comfy_error", now=self.now())
                return
            if status.get("completed"):
                try:
                    outputs = await self.download(client, job_id, entry.get("outputs", {}))
                except OutputTooLarge:
                    self.store.fail_execution(job_id, "comfy_error: output too large", now=self.now())
                    return
                except ComfyUIError as exc:
                    if exc.status is None or exc.status >= 500:
                        raise
                    self.store.fail_execution(job_id, "comfy_error: output unavailable", now=self.now())
                    return
                except OSError:
                    self.store.fail_execution(job_id, "comfy_error: output storage failed", now=self.now())
                    return
                self.store.mark_done(job_id, outputs, now=self.now())
                event("job_done", job_id=job_id, token_id=row["token_id"], outputs=len(outputs))
                return
        position = (await client.queue()).position(prompt_id)
        if position is not None:
            self.missing_since.pop(job_id, None)
        else:
            # A job can finish between the first history and queue requests.
            if not entry and (await client.history(prompt_id)).get(prompt_id):
                return
            if not entry:
                self.confirm_missing(row)
                return
        timeout = self.registry.models[row["model"]]["timeout_s"]
        if self.now() >= datetime.fromisoformat(row["submitted_at"]) + timedelta(seconds=timeout):
            self.missing_since.pop(job_id, None)
            self.store.fail_timeout(job_id, timeout, now=self.now())
            event("job_failed", job_id=job_id, token_id=row["token_id"], error="timeout")
        elif position == 0 and row["status"] == "submitted":
            self.store.mark_running(job_id, now=self.now())

    async def download(self, client, job_id, nodes):
        outputs = []
        directory = self.store.path.parent / "outputs" / str(UUID(job_id))
        total = 0
        with ExitStack() as cleanup:
            for node in nodes.values():
                for files in node.values():
                    if not isinstance(files, list):
                        continue
                    for item in files:
                        if not isinstance(item, dict) or item.get("type") != "output" or "filename" not in item:
                            continue
                        name = item["filename"]
                        extension = Path(name).suffix.lower() if isinstance(name, str) else ""
                        if extension not in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS:
                            continue
                        async with client.view(name, item.get("subfolder", "")) as response:
                            directory.mkdir(parents=True, exist_ok=True)
                            path = directory / f"{len(outputs)}{extension}"
                            staging = path.with_suffix(".part")
                            size = 0
                            try:
                                with staging.open("wb") as target:
                                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                                        size += len(chunk)
                                        total += len(chunk)
                                        if size > MAX_OUTPUT_FILE_BYTES or total > MAX_OUTPUT_JOB_BYTES:
                                            raise OutputTooLarge
                                        target.write(chunk)
                                staging.replace(path)
                            finally:
                                staging.unlink(missing_ok=True)
                            cleanup.callback(path.unlink, missing_ok=True)
                        outputs.append({"kind": "image" if extension in IMAGE_EXTENSIONS else "video",
                                        "name": Path(name).name, "file": path.name})
            cleanup.pop_all()
        return outputs
