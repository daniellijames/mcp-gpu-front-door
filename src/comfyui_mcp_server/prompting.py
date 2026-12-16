"""Gateway prompt optimization with bounded fallback."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
import re
import time

import httpx2

SYSTEM_SECTION = re.compile(r"^## System prompt[ \t]*\n(.*?)(?=^#{1,2}[ \t]|\Z)", re.M | re.S)
# A rewrite must stay a plain text prompt for the image model. A response shaped
# like a ComfyUI graph, carrying image data or a credential means the gateway is
# misconfigured or was injected; fall back to the operator's brief instead.
GRAPH_SHAPE = re.compile(r'"class_type"|"workflow"\s*:|\{\s*"\d+"\s*:\s*\{')
BASE64_BLOB = re.compile(r"[A-Za-z0-9+/]{150,}={0,2}")
BEARER_SECRET=re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{8,}")


@dataclass(frozen=True)
class Rewrite:
    """Result of one optimization attempt. Usage survives a rejected response
    because the gateway consumed those tokens either way."""

    prompt: str
    fallback: bool
    model: str = ""
    usage: dict | None = None


def _usage_fields(payload):
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return None
    fields = {key: usage.get(key) for key in ("prompt_tokens", "completion_tokens")}
    return fields if any(isinstance(value, int) for value in fields.values()) else None


class Prompter:
    def __init__(self, settings, *, now=time.monotonic):
        self.url = settings.gateway_url
        self.key = settings.gateway_key
        self.model = settings.gateway_model
        self.now = now
        self.failures = 0
        self.skip_until = 0
        self.lock = asyncio.Lock()

    async def optimize(self, brief, style) -> Rewrite:
        if not self.url or not self.model:
            return Rewrite(brief, True)
        async with self.lock:
            if self.now() < self.skip_until:
                return Rewrite(brief, True)
        usage = None
        try:
            match = SYSTEM_SECTION.search(Path(style).expanduser().read_text())
            if match is None or not match[1].strip():
                raise ValueError("missing system prompt")
            async with asyncio.timeout(60), httpx2.AsyncClient(timeout=60, trust_env=False) as client:
                response = await client.post(
                    f"{self.url.rstrip('/')}/v1/chat/completions",
                    headers={"Authorization": f"Bearer {self.key}"},
                    json={"model": self.model, "messages": [
                        {"role": "system", "content": match[1].strip()},
                        {"role": "user", "content": brief},
                    ]},
                )
                response.raise_for_status()
                payload = response.json()
                usage = _usage_fields(payload)
                content = payload["choices"][0]["message"]["content"]
                if len(content) > 4000:
                    raise ValueError("gateway response too long")
                prompt = content.strip()
                if len(prompt) >= 2 and prompt[0] == prompt[-1] and prompt[0] in "\"'":
                    prompt = prompt[1:-1].strip()
                if not prompt:
                    raise ValueError("empty gateway response")
                if GRAPH_SHAPE.search(prompt) or BASE64_BLOB.search(prompt) or BEARER_SECRET.search(prompt):
                    raise ValueError("gateway response is not a text prompt")
        except (httpx2.HTTPError, TimeoutError, OSError, AttributeError, KeyError, IndexError, TypeError, ValueError):
            async with self.lock:
                self.failures += 1
                if self.failures >= 3:
                    self.skip_until = self.now() + 300
                    self.failures = 0
            return Rewrite(brief, True, self.model, usage)
        async with self.lock:
            self.failures = 0
        return Rewrite(prompt, False, self.model, usage)
