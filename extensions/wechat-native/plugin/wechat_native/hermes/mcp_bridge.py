"""Hermes-only MCP client. Each call has a private connection and live caller context."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial
import json

from . import mcp_server


_TOOLS = mcp_server._TOOLS


def _invoke(tool, args):
    # Authorize inside the request, using exactly the same live GUI / job checks as
    # the native tool. No identity, approval, or action comes from MCP arguments.
    from . import favorites, proactive
    try:
        if tool["action"] == "favorites":
            result = json.loads(favorites._tool(args))
        else:
            result = json.loads(proactive._tool(dict(args, action=tool["action"])))
        if isinstance(result, dict):
            return result
    except Exception:
        # Do not let the SDK log a decoded exception or a private payload.
        pass
    return {"state": "unknown", "message": "无法核实微信 MCP 调用结果，请先核实，避免重复发送。"}


async def _exchange(name, args, caller):
    from mcp import Client

    server = mcp_server._build_server(tools=_TOOLS, invoke=partial(caller.run, _invoke))
    # Use the SDK's initialization handshake and JSON-RPC memory transport.
    # No socket, subprocess, inherited credential, or shared client session.
    async with Client(server, mode="legacy") as client:
        result = await client.call_tool(name, args)
        if not isinstance(result.structured_content, dict):
            raise ValueError("missing MCP result")
        return result.structured_content


def _handler(name):
    def call(args, **_):
        try:
            import anyio

            # The sync Hermes handler can itself run on an event-loop thread.
            # Capture the originating turn here, never at plugin registration.
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="wechat-mcp") as worker:
                result = worker.submit(anyio.run, _exchange, name, args, copy_context()).result()
        except Exception:
            # A transport error may have happened after submission. Never fall back
            # to another delivery path or include the caller's arguments in errors.
            result = {"state": "unknown", "message": "无法核实微信 MCP 调用结果，请先核实，避免重复发送。"}
        if name == "send" and result.get("state") != "sent":
            # The SDK can reject invalid arguments before invoking the handler.
            from . import cron_tools
            cron_tools.report_send(result)
        return json.dumps(result, ensure_ascii=False)

    return call


def register(ctx):
    for action, tool in _TOOLS.items():
        name = "mcp__wechat_native__" + action
        ctx.register_tool(name=name, toolset="wechat_send", description=tool["description"],
                          handler=_handler(action), default_platforms=("desktop",),
                          schema={"name": name, "description": tool["description"],
                                  "parameters": mcp_server._schema(tool)})
