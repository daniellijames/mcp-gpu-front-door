#!/usr/bin/env python3
"""Submit one generation job or wait for an existing job over MCP."""

import argparse
import asyncio
import json
import logging
import math
import os
import sys
from uuid import UUID

from contextlib import asynccontextmanager

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

IN_FLIGHT = {"queued", "held_night_window", "prompting", "submitted", "running"}
JOB_WAIT_SECONDS = 3600


@asynccontextmanager
async def connect(url, token, *, deadline):
    async with asyncio.timeout(deadline), httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token}"}, timeout=30, trust_env=False,
    ) as http:
        async with streamable_http_client(url, http_client=http) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                yield session


def result_payload(result):
    if isinstance(result.structured_content, dict):
        return result.structured_content
    for block in result.content:
        if block.type == "text":
            try:
                data = json.loads(block.text)
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
    return {}


def safe_json(data, tokens):
    output = json.dumps(data)
    for token in tokens:
        output = output.replace(json.dumps(token)[1:-1], "[redacted]")
    return output


def failure_evidence(exc):
    while isinstance(exc, ExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    detail = {"exception": type(exc).__name__}
    if isinstance(exc, MCPError):
        detail["message"] = exc.error.message
    return detail


GENERATION_TOOLS = ("character_image", "poster_with_text", "edit_image", "character_video", "broll_video", "animate_image")


async def run(args, token):
    deadline = args.timeout + 60 if args.command == "wait" else 60
    async with connect(args.url, token, deadline=deadline) as session:
        if args.command == "submit":
            result = await session.call_tool(args.tool, args.json_args, read_timeout_seconds=30)
            payload = result_payload(result)
            if result.is_error:
                print(safe_json({"error": payload.get("error") or "submit_failed"}, [token]), file=sys.stderr)
                return 1
            job_id = str(UUID(payload["job_id"]))
            print(job_id.replace(token, "[redacted]"))
            return 0

        try:
            async with asyncio.timeout(args.timeout):
                while True:
                    result = await session.call_tool(
                        "job_status", {"job_id": args.job_id}, read_timeout_seconds=30,
                    )
                    payload = result_payload(result)
                    status = payload.get("status")
                    if result.is_error or status not in IN_FLIGHT:
                        error = payload.get("error")
                        if result.is_error or status != "done":
                            error = error or payload.get("reason") or "job_not_done"
                        print(safe_json({"status": status, "error": error}, [token]))
                        return int(result.is_error or status != "done")
                    await asyncio.sleep(2)
        except TimeoutError:
            print(safe_json({"status": None, "error": "status_deadline_exceeded"}, [token]))
            return 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--token-env", required=True, metavar="NAME")
    commands = parser.add_subparsers(dest="command", required=True)
    submit = commands.add_parser("submit")
    submit.add_argument("tool", choices=GENERATION_TOOLS)
    submit.add_argument("json_args")
    wait = commands.add_parser("wait")
    wait.add_argument("job_id")
    wait.add_argument("--timeout", type=float, default=JOB_WAIT_SECONDS, metavar="SECONDS")
    args = parser.parse_args()
    if args.command == "submit":
        try:
            args.json_args = json.loads(args.json_args)
        except ValueError:
            parser.error("submit arguments must be a JSON object")
        if not isinstance(args.json_args, dict):
            parser.error("submit arguments must be a JSON object")
    else:
        try:
            args.job_id = str(UUID(args.job_id))
        except ValueError:
            parser.error("job_id must be a UUID")
        if not math.isfinite(args.timeout) or args.timeout <= 0:
            parser.error("--timeout must be a positive finite number")
    token = os.environ.get(args.token_env)
    if not token:
        parser.error("--token-env must name a set, nonempty environment variable")

    logging.disable(logging.CRITICAL)
    try:
        return asyncio.run(run(args, token))
    except Exception as exc:
        print(safe_json(failure_evidence(exc), [token]), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
