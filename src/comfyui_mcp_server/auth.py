"""Per-designer bearer authentication for the ASGI transport."""

from contextvars import ContextVar
from hashlib import sha256
import hmac
from pathlib import Path
import re

from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
import yaml

from .config import Settings


authenticated_token_id: ContextVar[str | None] = ContextVar("authenticated_token_id", default=None)
PROTECTED_PREFIXES = ("/mcp", "/outputs/")


def tokens_path() -> Path:
    value = Settings.tokens_path()
    if not value:
        raise ValueError("FRONT_DOOR_TOKENS_FILE is required")
    return Path(value)


def read_tokens(path: Path) -> list[dict]:
    try:
        document = yaml.safe_load(path.read_text())
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"FRONT_DOOR_TOKENS_FILE: cannot read token configuration at {path}") from exc
    if not isinstance(document, dict) or set(document) != {"tokens"} or not isinstance(document["tokens"], list):
        raise ValueError("FRONT_DOOR_TOKENS_FILE: expected a tokens list")
    ids, hashes = set(), set()
    for index, row in enumerate(document["tokens"]):
        if (not isinstance(row, dict) or set(row) != {"id", "name", "sha256", "enabled"}
                or not all(isinstance(row[key], str) and row[key].strip() for key in ("id", "name", "sha256"))
                or not re.fullmatch(r"[0-9a-f]{64}", row["sha256"]) or type(row["enabled"]) is not bool):
            raise ValueError(f"FRONT_DOOR_TOKENS_FILE: invalid tokens[{index}]")
        if row["id"] in ids or row["sha256"] in hashes:
            raise ValueError(f"FRONT_DOOR_TOKENS_FILE: duplicate id or hash in tokens[{index}]")
        ids.add(row["id"])
        hashes.add(row["sha256"])
    return document["tokens"]


def load_tokens(path: str | None = None) -> list[dict]:
    path = Path(path) if path else tokens_path()
    try:
        mode = path.stat().st_mode
    except OSError as exc:
        raise ValueError(f"FRONT_DOOR_TOKENS_FILE: cannot stat token configuration at {path}") from exc
    if mode & 0o077:
        raise ValueError("FRONT_DOOR_TOKENS_FILE: group and other permissions must be unset")
    rows = read_tokens(path)
    if not any(row["enabled"] for row in rows):
        raise ValueError("FRONT_DOOR_TOKENS_FILE: at least one enabled token is required")
    return rows


def match_token(presented: bytes, rows: list[dict]) -> str | None:
    digest = sha256(presented).hexdigest()
    token_id = None
    for row in rows:
        if hmac.compare_digest(digest, row["sha256"]) and row["enabled"]:
            token_id = row["id"]
    return token_id


class BearerTokenMiddleware:
    def __init__(self, app: ASGIApp, rows: list[dict], jobs=None):
        self.app = app
        self.rows = rows
        self.jobs = jobs

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(PROTECTED_PREFIXES):
            await self.app(scope, receive, send)
            return
        headers = [value for name, value in scope["headers"] if name.lower() == b"authorization"]
        supplied = headers[0] if len(headers) == 1 else b""
        scheme, _, credential = supplied.partition(b" ")
        token_id = match_token(credential, self.rows) if scheme.lower() == b"bearer" and credential else None
        if token_id is None:
            if self.jobs is not None:
                self.jobs.record_call("unauthorized", remote_addr=(scope.get("client") or (None,))[0])
            if len(headers) <= 1 and scope["path"].startswith("/outputs/"):
                response = JSONResponse({"error": "not_found"}, 404)
            else:
                response = JSONResponse({"error": "unauthorized"}, 401, {"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        # The SDK checks this principal against the owner of each MCP session.
        scope["user"] = AuthenticatedUser(AccessToken(token="", client_id=token_id, scopes=[]))
        scope.setdefault("state", {})["token_id"] = token_id
        context = authenticated_token_id.set(token_id)
        try:
            await self.app(scope, receive, send)
        finally:
            authenticated_token_id.reset(context)
