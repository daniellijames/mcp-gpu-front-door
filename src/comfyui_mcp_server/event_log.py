"""Structured events with a fixed set of safe fields."""

import base64
from hashlib import sha256
import re
from datetime import UTC, datetime
import json
import logging


LOGGER = logging.getLogger("model_front_door")


def event(name, *, job_id=None, token_id=None, **detail):
    fields = {"event": name, "detail": detail}
    if job_id is not None:
        fields["job_id"] = job_id
    if token_id is not None:
        fields["token_id"] = token_id
    LOGGER.info(name, extra={"mfd": fields})


class EventFormatter(logging.Formatter):
    def format(self, record):
        fields = getattr(record, "mfd", None)
        if fields is None:
            fields = {"event": "runtime", "detail": {"logger": record.name, "level": record.levelname}}
        return json.dumps({"ts": datetime.fromtimestamp(record.created, UTC).isoformat(), **fields})


def configure():
    handler = logging.StreamHandler()
    handler.setFormatter(EventFormatter())
    logging.basicConfig(level=logging.WARNING, handlers=[handler], force=True)
    LOGGER.setLevel(logging.INFO)


def redact(text):
    text = re.sub(r"(?:data:image/[^,\s]+,|iVBORw0KGgo|/9j/)[A-Za-z0-9+/=]+", "[image]", text)
    return re.sub(r"(?i)bearer\s+\S+|(?<![\w-])[\w-]{43}(?![\w-])", "[redacted]", text)


def summarize(value, key=""):
    if any(field in key for field in ("token", "authorization", "password", "secret", "api_key")):
        return "[redacted]"
    if any(field in key for field in ("image", "base64", "b64")) or (
        isinstance(value, str) and value.startswith(("data:image/", "iVBORw0KGgo", "/9j/"))
    ):
        raw = value if isinstance(value, str) else json.dumps(value)
        try:
            data = base64.b64decode(raw.split(",", 1)[-1] if raw.startswith("data:") else raw, validate=True)
        except ValueError:
            data = raw.encode()
        return {"bytes": len(data), "sha256": sha256(data).hexdigest()}
    if isinstance(value, dict):
        return {redact(k): summarize(v, k.lower()) for k, v in value.items()}
    if isinstance(value, list):
        return [summarize(item) for item in value]
    if isinstance(value, str):
        return redact(value)[:2000]
    return value
