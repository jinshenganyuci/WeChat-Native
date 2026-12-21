"""Hermes-only MCP client. Each call has a private connection and live caller context."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial
import json

from . import mcp_server


_TOOLS = {
    "send": dict(mcp_server._TOOLS["wechat_prepare_send"], description=(
        "直接发送微信文字、附件或群内 @ 给本人指定的好友或群。本人授权的定时任务可按条件发送，"
        "例如有 Telegram 更新才推送。云盘文件先下载到 Hermes，再把本地绝对路径填入 media。"
        "群内 @ 通过 member 指定一人，text 填正文，不混附件。重名请本人选择。回执未知时勿重发。")),
    "search": {
        "action": "search",
        "description": "按本人提供的名称、备注或 ID 查找微信发送目标，包括好友和群。",
        "required": ("target",),
        "properties": {"target": mcp_server._TARGET},
    },
    "members": {
        "action": "members",
        "description": "在指定微信群中查找发送 @ 提醒的对象，target 填群名或群 ID，member 填成员昵称或 ID。",
        "required": ("target", "member"),
        "properties": {"target": mcp_server._TARGET,
                       "member": mcp_server._TOOLS["wechat_prepare_send"]["properties"]["member"]},
    },
    "schedule": dict(mcp_server._TOOLS["wechat_prepare_schedule"], description=(
        "按本人要求创建一次性或周期微信任务，将执行结果自动发送给指定好友或群。"
        "同一份内容只用一种发送方式，避免在任务中重复推送。")),
}


def _invoke(tool, args):
    # Authorize inside the request, using exactly the same live GUI / job checks as
    # the native tool. No identity, approval, or action comes from MCP arguments.
    from . import proactive
    payload = {key: value for key, value in args.items() if value is not None}
    try:
        result = json.loads(proactive._tool(dict(payload, action=tool["action"])))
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
            return json.dumps(result, ensure_ascii=False)
        except Exception:
            # A transport error may have happened after submission. Never fall back
            # to another delivery path or include the caller's arguments in errors.
            return json.dumps({"state": "unknown", "message": "无法核实微信 MCP 调用结果，请先核实，避免重复发送。"},
                              ensure_ascii=False)

    return call


def register(ctx):
    for action, tool in _TOOLS.items():
        name = "mcp__wechat_native__" + action
        ctx.register_tool(name=name, toolset="wechat_send", description=tool["description"],
                          handler=_handler(action), default_platforms=("desktop",),
                          schema={"name": name, "description": tool["description"],
                                  "parameters": mcp_server._schema(tool)})
