"""Thin async client for the ComfyUI HTTP API."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx2

VIEW_TYPES = ("output", "input", "temp")


class ComfyUIError(Exception):
    """ComfyUI rejected a request or could not be reached."""

    def __init__(self, message: str, *, status: int | None = None, details: Any = None):
        super().__init__(message)
        self.status = status
        self.details = details


@dataclass
class QueueState:
    running: list
    pending: list

    @property
    def busy(self):
        return bool(self.running or self.pending)

    def position(self, prompt_id):
        if any(item[1] == prompt_id for item in self.running):
            return 0
        return next((index for index, item in enumerate(self.pending, 1) if item[1] == prompt_id), None)


class ComfyUIClient:
    def __init__(
        self,
        base_url: str,
        *,
        api_key: str = "",
        timeout: float = 600.0,
        transport: httpx2.AsyncBaseTransport | None = None,
    ):
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        # A trailing slash makes relative request paths append to any prefix
        # (e.g. llama-swap's /upstream/comfyui) instead of replacing it.
        self._http = httpx2.AsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers=headers,
            timeout=httpx2.Timeout(timeout, connect=min(timeout, 5.0)),
            transport=transport,
            trust_env=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx2.Response:
        try:
            response = await self._http.request(method, path.lstrip("/"), **kwargs)
        except httpx2.HTTPError as exc:
            raise ComfyUIError(f"ComfyUI unreachable: {exc}") from exc
        if response.status_code >= 400:
            try:
                details: Any = response.json()
            except ValueError:
                details = response.text[:2000]
            raise ComfyUIError(
                _error_message(details) or f"ComfyUI returned HTTP {response.status_code} for {path}",
                status=response.status_code,
                details=details,
            )
        return response

    async def queue_prompt(self, workflow: dict[str, Any], *, client_id: str) -> str:
        response = await self._request("POST", "prompt", json={"prompt": workflow, "client_id": client_id})
        body = response.json()
        if body.get("node_errors"):
            raise ComfyUIError("ComfyUI rejected the workflow", status=400)
        return str(UUID(body["prompt_id"]))

    async def history(self, prompt_id: str | None = None, *, max_items: int | None = None) -> dict[str, Any]:
        path = f"history/{prompt_id}" if prompt_id else "history"
        params = {"max_items": max_items} if max_items is not None else None
        return (await self._request("GET", path, params=params)).json()

    async def queue(self) -> QueueState:
        body = (await self._request("GET", "queue")).json()
        return QueueState(running=body["queue_running"], pending=body["queue_pending"])

    async def free(self) -> None:
        await self._request("POST", "free", json={"unload_models": True, "free_memory": True})

    async def upload(self, data: bytes, filename: str, *, subfolder: str = "") -> str:
        """Store a file in ComfyUI's input directory and return the name loaders expect."""
        files = {"image": (filename, data, "application/octet-stream")}
        form = {"type": "input", "overwrite": "true", "subfolder": subfolder}
        body = (await self._request("POST", "upload/image", files=files, data=form)).json()
        name = body["name"]
        return f"{body['subfolder']}/{name}" if body.get("subfolder") else name

    @asynccontextmanager
    async def view(self, filename: str, subfolder: str = "", type_: str = "output"):
        if type_ not in VIEW_TYPES:
            raise ComfyUIError(f"invalid file type {type_!r}", status=400)
        if any(not isinstance(value, str) or ".." in value or value.startswith(("/", "\\"))
               for value in (filename, subfolder)):
            raise ComfyUIError("invalid output path", status=400)
        params = {"filename": filename, "subfolder": subfolder, "type": type_}
        try:
            async with self._http.stream(
                "GET", "view", params=params, headers={"Accept-Encoding": "identity"}
            ) as response:
                if response.status_code >= 400:
                    raise ComfyUIError("ComfyUI could not serve the output", status=response.status_code)
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise ComfyUIError("unexpected output encoding", status=400)
                yield response
        except httpx2.HTTPError as exc:
            raise ComfyUIError("ComfyUI output stream failed") from exc


def _error_message(details: Any) -> str:
    if not isinstance(details, dict):
        return ""
    error = details.get("error")
    if isinstance(error, dict):
        message = error.get("message", "")
        if error.get("details"):
            message = f"{message}: {error['details']}"
        return message
    return str(error) if error else ""
