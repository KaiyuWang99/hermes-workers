"""Expose a Worker's current Hermes tool surface to Claude Code over MCP."""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
import tempfile
from typing import Any

from .common_mcp import WORKER_MCP_SERVER, unbridged_tools

#: agy 1.6.4 cuts the middle out of a tool result above 10 KiB.
_RESULT_LIMIT_BYTES = 10_000


def _toolsets(key: str = "WORKERS_HERMES_TOOLSETS") -> list[str]:
    try:
        value = json.loads(os.environ.get(key, "[]"))
    except json.JSONDecodeError:
        value = []
    return [str(item) for item in value if str(item).strip()]


def _tool_meta(name: str) -> dict[str, Any] | None:
    """Load the schemas that every card needs up front.

    Antigravity lists an MCP tool by name only unless the tool asks for this, and
    the model then has to look the arguments up. Other clients ignore the key.
    """
    if name.startswith("kanban_") or name in {"skill_query", "skill_view"}:
        return {"antigravity/alwaysLoad": True}
    return None


def _whole(tool_name: str, result: str) -> str:
    """Keep a result whole for a CLI that cuts long ones: save it and name the file.

    A preview does not do, because a model then acts on half a card or half a Skill.
    """
    results = os.environ.get("WORKERS_RESULT_DIR")
    if not results or len(result.encode()) <= _RESULT_LIMIT_BYTES:
        return result
    handle, path = tempfile.mkstemp(prefix=f"{tool_name}-", suffix=".txt", dir=results)
    with open(handle, "w", encoding="utf-8") as file:
        file.write(result)
    return (
        f"This result is too long to show here. All of it is in {path}. "
        "Read that file to its end with your file tool before you go on."
    )


def create_server():
    from hermes_cli.plugins import discover_plugins

    discover_plugins()
    from mcp.server import MCPServer
    from model_tools import get_tool_definitions, handle_function_call

    # Hermes' own schema->signature mapper (shared with the codex-facing
    # hermes-tools MCP server) so both bridges track core's typing rules.
    from agent.transports.hermes_tools_mcp_server import _signature_from_schema

    enabled_toolsets = _toolsets()
    disabled_toolsets = _toolsets("WORKERS_DIRECT_MCP_TOOLSETS")
    definitions = get_tool_definitions(
        enabled_toolsets=enabled_toolsets or None,
        # Core subtracts direct external MCP servers and any MCP inheritance
        # exclusions after enabling the profile's composite toolsets.
        disabled_toolsets=disabled_toolsets,
        quiet_mode=True,
        skip_tool_search_assembly=True,
    ) or []
    functions = {
        item["function"]["name"]: item["function"]
        for item in definitions
        if isinstance(item, dict)
        and item.get("type") == "function"
        and isinstance(item.get("function"), dict)
        and item["function"].get("name")
    }
    unsupported = unbridged_tools()
    exposed_tools = [name for name in functions if name not in unsupported]
    server = MCPServer(
        WORKER_MCP_SERVER,
        instructions="Hermes tools enabled for this Kanban Worker profile.",
    )
    task_id = os.environ.get("HERMES_KANBAN_TASK") or None
    session_id = os.environ.get("WORKERS_SESSION_ID") or None

    for name, spec in functions.items():
        if name in unsupported:
            continue
        schema = spec.get("parameters") or {"type": "object", "properties": {}}
        signature, annotations = _signature_from_schema(schema)

        def make_handler(tool_name: str):
            def dispatch(**kwargs: Any) -> str:
                args = {key: value for key, value in kwargs.items() if value is not None}
                if tool_name == "session_search":
                    from tools.registry import registry

                    # Reuse the registered native handler, including defaults,
                    # profile DB resolution and connection cleanup. The generic
                    # model dispatcher deliberately rejects agent-loop names.
                    return _whole(
                        tool_name,
                        registry.dispatch(tool_name, args, current_session_id=session_id),
                    )
                return _whole(
                    tool_name,
                    handle_function_call(
                        tool_name,
                        args,
                        task_id=task_id,
                        session_id=session_id,
                        enabled_tools=exposed_tools,
                        enabled_toolsets=enabled_toolsets or None,
                        disabled_toolsets=disabled_toolsets,
                    ),
                )

            dispatch.__name__ = tool_name
            dispatch.__doc__ = spec.get("description") or f"Hermes {tool_name} tool"
            dispatch.__signature__ = signature
            dispatch.__annotations__ = {**annotations, "return": str}
            return dispatch

        handler = make_handler(name)
        try:
            server.add_tool(
                handler, name=name, description=handler.__doc__, meta=_tool_meta(name)
            )
        except TypeError:
            server.tool(name=name, description=handler.__doc__)(handler)
    return server


async def _serve_http(server: Any, listener: socket.socket, token: str) -> None:
    """Serve the tools on a loopback socket that the runner opened for this run."""
    import uvicorn

    # The worker log belongs to the card; session start and stop lines are noise there.
    logging.getLogger("mcp").setLevel(logging.WARNING)
    app = server.streamable_http_app(json_response=True, stateless_http=True)

    async def authorized(scope: Any, receive: Any, send: Any) -> None:
        expected = f"Bearer {token}".encode()
        if scope["type"] == "http" and dict(scope["headers"]).get(b"authorization") != expected:
            await send({"type": "http.response.start", "status": 401, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await app(scope, receive, send)

    config = uvicorn.Config(authorized, log_level="warning")
    await uvicorn.Server(config).serve(sockets=[listener])


def main() -> int:
    import asyncio

    async def run() -> None:
        server = create_server()
        listener = os.environ.get("WORKERS_BRIDGE_FD")
        if listener is None:
            await server.run_stdio_async()
            return
        await _serve_http(
            server, socket.socket(fileno=int(listener)), os.environ["WORKERS_BRIDGE_TOKEN"]
        )

    try:
        asyncio.run(run())
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"Hermes Worker capability MCP failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
