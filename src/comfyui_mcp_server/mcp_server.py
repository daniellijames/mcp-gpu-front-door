"""Curated tools on the upstream MCP transport."""


import json
import secrets
from time import monotonic
from math import sqrt
from uuid import UUID

from mcp import MCPError, types
from mcp.server import Server
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler, ToolsListChanged

from . import __version__
from .auth import authenticated_token_id
from .event_log import event, redact, summarize
from .image_inputs import decode_image
from .http_routes import job_result
from .services import ToolError

VIDEO = ("broll_video", "animate_image", "character_video")
VIDEO_ASPECTS = {"16:9": "16:9 (Widescreen)", "9:16": "9:16 (Portrait Widescreen)", "1:1": "1:1 (Square)"}
GENERATION = ("character_image", "poster_with_text", "edit_image", *VIDEO)
JOB_TOOLS = ("job_status", "job_result", "send_feedback")
ASPECTS = {
    "square": (1024, 1024),
    "portrait_4x5": (832, 1024),
    "portrait_9x16": (576, 1024),
    "landscape_16x9": (1024, 576),
}


def tool_schema(name):
    properties = {}
    required = []
    if name in GENERATION:
        properties = {
            "brief": {"type": "string", "minLength": 1, "maxLength": 2000},
            "seed": {"type": "integer", "minimum": 0, "maximum": 2**63 - 1},
            "aspect": {"type": "string", "enum": list(ASPECTS), "default": "portrait_4x5"},
            "client_tag": {"type": "string", "maxLength": 64},
        }
        required = ["brief"]
        if name in VIDEO:
            properties.pop("aspect")
            properties["duration"] = {"type": "integer", "minimum": 2, "maximum": 10, "default": 5}
        if name == "broll_video":
            properties["aspect"] = {"type": "string", "enum": list(VIDEO_ASPECTS), "default": "16:9"}
        if name in ("edit_image", "animate_image", "character_video"):
            properties["image"] = {"type": "string", "contentEncoding": "base64"}
            required.append("image")
        if name == "animate_image":
            properties["last_image"] = properties["image"]
    elif name in JOB_TOOLS:
        properties = {"job_id": {"type": "string", "format": "uuid"}}
        if name == "send_feedback":
            properties["rating"] = {"type": "string", "enum": ["good", "usable", "bad"]}
            properties["note"] = {"type": "string", "maxLength": 1000}
        required = list(properties)
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def result(data, *, error=False):
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(data))],
        structured_content=data,
        is_error=error,
    )


def validated_params(name, args):
    schema = tool_schema(name)
    if args.keys() - schema["properties"].keys() or set(schema["required"]) - args.keys():
        raise ToolError("invalid_input", "missing or unexpected tool inputs")
    for key, value in args.items():
        field = schema["properties"][key]
        if field["type"] == "integer":
            valid = type(value) is int and field["minimum"] <= value <= field["maximum"]
        else:
            valid = isinstance(value, str) and field.get("minLength", 0) <= len(value) <= field.get(
                "maxLength", len(value)
            ) and ("enum" not in field or value in field["enum"])
        if not valid:
            raise ToolError("invalid_input", f"invalid {key}")
    if name not in GENERATION:
        return {}
    params = {"seed": args["seed"] if "seed" in args else secrets.randbits(32)}
    if name in VIDEO:
        # Whole seconds at 24 fps give 8k+1 frames via the template's duration * fps + 1.
        params["duration"] = args.get("duration", 5)
        if name == "broll_video":
            params["aspect"] = VIDEO_ASPECTS[args.get("aspect", "16:9")]
    else:
        params["width"], params["height"] = ASPECTS[args.get("aspect", "portrait_4x5")]
    for key in ("image", "last_image"):
        if key not in args:
            continue
        try:
            _, _, width, height = decode_image(args[key])
        except ValueError as exc:
            raise ToolError("invalid_input", str(exc)) from None
        params[key] = args[key]
        if key == "image" and name in VIDEO:
            params["width"], params["height"] = video_size(width, height)
    return params


def video_size(width, height):
    scale = min(1024 / max(width, height), sqrt(500_000 / (width * height)))
    w, h = (max(1, round(side * scale / 64)) * 64 for side in (width, height))
    # Rounding both sides can exceed the budget. Trim the more enlarged side.
    if w * h > 500_000:
        if w * height > h * width:
            w -= 64
        else:
            h -= 64
    return w, h


async def publish_availability(services, bus, available):
    while True:
        await services.probe.changed.wait()
        services.probe.changed.clear()
        current = {name for name in GENERATION if services.route(name)}
        if current != available:
            available = current
            await bus.publish(ToolsListChanged())


def request_token_id(ctx):
    return getattr(getattr(ctx.request, "state", None), "token_id", None) or authenticated_token_id.get()


def create_mcp_server(services, bus=None):
    bus = bus if bus is not None else InMemorySubscriptionBus()
    async def on_list_tools(ctx, params):
        try:
            names = [name for name in GENERATION if services.route(name)] + [*JOB_TOOLS, "list_tools_health"]
            return types.ListToolsResult(tools=[
                types.Tool(name=name, input_schema=tool_schema(name),
                           description=services.registry.tools.get(name, {}).get("description"))
                for name in names
            ])
        except ToolError:
            raise
        except Exception:
            event("internal_error", token_id=request_token_id(ctx))
            raise MCPError(code=types.INTERNAL_ERROR, message="internal_error",
                           data={"error": "internal_error"}) from None

    async def on_call_tool(ctx, params):
        start = monotonic()
        init = ctx.session.client_params
        client = init.client_info if init else None
        client_name = redact(client.name)[:128] if client else None
        token = request_token_id(ctx)
        response = dispatch(params, token, client_name)
        data = response.structured_content
        detail = data.get("detail")
        services.jobs.record_call(
            data["error"] if response.is_error else "ok", token_id=token,
            client_name=client_name, client_version=redact(client.version)[:128] if client else None,
            tool=redact(params.name), error_detail=redact(detail)[:256] if detail else None,
            job_id=data.get("job_id") if params.name in GENERATION else None,
            args=summarize(params.arguments or {}), duration_ms=round((monotonic() - start) * 1000),
        )
        return response

    def dispatch(params, token, client_name):
        name = params.name
        if name not in (*GENERATION, *JOB_TOOLS, "list_tools_health"):
            return result({"error": "unknown_tool"}, error=True)
        args = params.arguments or {}
        job_id = None
        try:
            resolved = validated_params(name, args)
            if name == "list_tools_health":
                return result(services.health(GENERATION, (*JOB_TOOLS, "list_tools_health")))
            if token is None:
                raise ToolError("not_found")
            if name in GENERATION:
                return result(services.submit(token, name, args, resolved, client_name=client_name))
            try:
                job_id = str(UUID(args["job_id"]))
            except ValueError:
                raise ToolError("not_found") from None
            if name == "send_feedback":
                if not services.jobs.add_feedback(job_id, token, args["rating"], redact(args["note"])):
                    raise ToolError("not_found")
                return result({"job_id": job_id, "rating": args["rating"]})
            row = services.jobs.get_job(job_id, token)
            if row is None:
                raise ToolError("not_found")
            if name == "job_status":
                return result({"job_id": job_id, "prompt_fallback": bool(row["prompt_fallback"]), **{
                    key: row[key] for key in (
                        "status", "queue_position", "model", "box", "reason", "created_at",
                        "started_at", "finished_at", "error",
                    ) if row[key] is not None
                }})
            data, images = job_result(services.jobs, row)
            response = result(data)
            response.content.extend(images)
            return response
        except ToolError as exc:
            data = {"error": exc.code}
            if exc.detail:
                data["detail"] = exc.detail
            return result(data, error=True)
        except Exception:
            event("internal_error", job_id=job_id, token_id=token)
            return result({"error": "internal_error"}, error=True)

    return Server(
        "comfyui-mcp-server", version=__version__, on_list_tools=on_list_tools,
        on_call_tool=on_call_tool, on_subscriptions_listen=ListenHandler(bus),
    )
