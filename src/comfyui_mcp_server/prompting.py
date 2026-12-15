"""Gateway prompt optimization with bounded fallback."""

import asyncio
from pathlib import Path
import re
import time

import httpx2

SYSTEM_SECTION = re.compile(r"^## System prompt[ \t]*\n(.*?)(?=^#{1,2}[ \t]|\Z)", re.M | re.S)


class Prompter:
    def __init__(self, settings, *, now=time.monotonic):
        self.url = settings.gateway_url
        self.key = settings.gateway_key
        self.model = settings.gateway_model
        self.now = now
        self.failures = 0
        self.skip_until = 0
        self.lock = asyncio.Lock()

    async def optimize(self, brief, style):
        if not self.url or not self.model:
            return brief, True
        async with self.lock:
            if self.now() < self.skip_until:
                return brief, True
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
                content = response.json()["choices"][0]["message"]["content"]
                if len(content) > 4000:
                    raise ValueError("gateway response too long")
                prompt = content.strip()
                if len(prompt) >= 2 and prompt[0] == prompt[-1] and prompt[0] in "\"'":
                    prompt = prompt[1:-1].strip()
                if not prompt:
                    raise ValueError("empty gateway response")
        except (httpx2.HTTPError, TimeoutError, OSError, AttributeError, KeyError, IndexError, TypeError, ValueError):
            async with self.lock:
                self.failures += 1
                if self.failures >= 3:
                    self.skip_until = self.now() + 300
                    self.failures = 0
                return brief, True
        async with self.lock:
            self.failures = 0
        return prompt, False
