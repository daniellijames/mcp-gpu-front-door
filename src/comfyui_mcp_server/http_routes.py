"""Token-scoped download routes and output retention."""

import asyncio
import base64
from datetime import timedelta
import json
import mimetypes
from pathlib import Path
from uuid import UUID

from mcp import types
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from .image_inputs import MAX_BYTES


def output_files(row):
    if row["status"] == "done" and not row["outputs_expired"]:
        return json.loads(row["outputs_json"] or "[]")
    return []


def output_path(store, row, item):
    job_id = str(UUID(row["id"]))
    filename = item["file"]
    if Path(filename).name != filename or filename in (".", ".."):
        raise ValueError("invalid output filename")
    root = (store.path.parent / "outputs").resolve()
    job_root = root / job_id
    path = job_root / filename
    if path.parent.resolve() != job_root.resolve() or job_root.is_symlink() or path.is_symlink():
        raise ValueError("invalid output location")
    return path


def job_result(store, row):
    outputs = []
    images = []
    for index, item in enumerate(output_files(row)):
        url = f'/outputs/{row["id"]}/{index}'
        outputs.append({"kind": item["kind"], "name": item["name"], "url": url})
        if item["kind"] == "image":
            try:
                path = output_path(store, row, item)
                with path.open("rb") as image:
                    data = image.read(MAX_BYTES + 1)
                if len(data) > MAX_BYTES:
                    continue
                data = base64.b64encode(data).decode("ascii")
            except (ValueError, OSError, KeyError):
                continue
            mime_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            images.append(types.ImageContent(type="image", data=data, mime_type=mime_type))
    return {
        "job_id": row["id"], "status": row["status"], "final_prompt": row["final_prompt"],
        "prompt_fallback": bool(row["prompt_fallback"]),
        "outputs": outputs, "outputs_expired": bool(row["outputs_expired"]),
    }, images


def routes(store):
    async def health(request):
        return JSONResponse({"ok": True})

    async def output(request):
        token = getattr(request.state, "token_id", None)
        if token is not None:
            try:
                job_id = str(UUID(request.path_params["job_id"]))
                number = request.path_params["number"]
                if not number.isascii() or not number.isdecimal():
                    raise ValueError("invalid output index")
                row = store.get_job(job_id, token)
                if row:
                    path = output_path(store, row, output_files(row)[int(number)])
                    if path.is_file():
                        return FileResponse(path, headers={"Cache-Control": "private, no-store"})
            except (ValueError, IndexError, OSError, KeyError):
                pass
        return JSONResponse({"error": "not_found"}, 404)

    return [Route("/health", health), Route("/outputs/{job_id}/{number}", output)]


def retention_sweep(store, now, days):
    for row in store.expired_candidates(now - timedelta(days=days)):
        try:
            for item in output_files(row):
                output_path(store, row, item).unlink(missing_ok=True)
        except (ValueError, OSError, KeyError):
            continue
        store.expire_outputs(row["id"])


async def run_retention(services, days):
    while True:
        retention_sweep(services.jobs, services.now(), days)
        await asyncio.sleep(24 * 60 * 60)
