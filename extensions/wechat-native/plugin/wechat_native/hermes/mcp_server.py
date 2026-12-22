"""One MCP contract for dedicated owner stdio clients and the Hermes in-process bridge."""
from copy import deepcopy
import hashlib
import json
import os
import secrets
import sys

from . import favorites


_TARGET = {"type": "string", "maxLength": 256, "description": "好友昵称、备注、微信 ID、群名或完整群 ID。已核实的来源群可用 current_room 或本群。"}
_MEMBER = {"type": "string", "maxLength": 256, "description": "群成员昵称或微信 ID。"}
_TARGETS = {"type": "array", "items": _TARGET}
_MEMBERS = {"type": "array", "items": _MEMBER}
_RECIPIENTS = {
    "target": {"anyOf": [_TARGET, _TARGETS]},
    "targets": _TARGETS,
    "request_id": {"type": "string", "minLength": 1, "description": "可选。同一操作跨连接重试时复用原值，新操作使用新值。"},
}
_TOOLS = {
    "send": {
        "action": "send",
        "description": "直接向一个或多个微信好友或群发送文字、附件或原生群提醒。target 可传名称、ID 或数组，也可用 targets。"
                       "群内 @ 可用 member 或 members 传一人或多人，text 填正文。先下载云盘文件，再将 Hermes 可读的绝对路径传入 media。"
                       "同名或模糊候选请结合上下文选 ID。成员只应用于群，混发时好友收到普通正文和附件。"
                       "查看各收件人的实际回执，已发送的无需重试，未知结果勿盲目重发。",
        "required": (),
        "properties": {
            **_RECIPIENTS,
            "text": {"type": "string", "description": "发送正文。"},
            "media": {"type": "array", "items": {"type": "string"}, "description": "Hermes 可读的本地文件绝对路径数组。"},
            "member": {"anyOf": [_MEMBER, _MEMBERS]},
            "members": _MEMBERS,
        },
    },
    "search": {
        "action": "search",
        "description": "查询微信好友和群。target 可传名称、备注或 ID，省略时列出通讯录。",
        "required": (),
        "properties": {"target": _TARGET},
    },
    "members": {
        "action": "members",
        "description": "查询群成员。target 为群名或群 ID，可用 member 过滤昵称或微信 ID。",
        "required": ("target",),
        "properties": {"target": _TARGET, "member": _MEMBER},
    },
    "favorites": {
        "action": "favorites",
        "description": favorites.DESCRIPTION,
        "required": ("action",),
        "properties": favorites.PROPERTIES,
    },
    "schedule": {
        "action": "schedule",
        "description": "创建一次性或周期任务。用 target 或 targets 指定最终报告收件人。"
                       "在管理员微信私聊和群聊中省略收件人时，默认回复当前聊天。"
                       "显式传 targets=[] 可仅按任务条件主动发送，不投递最终报告。投递回本群可用 target=current_room。",
        "required": ("schedule", "prompt"),
        "properties": {
            **_RECIPIENTS,
            "schedule": {"type": "string", "description": "Hermes 时间表达式。in 1m 表示一分钟后执行一次，every 1m 表示每分钟执行。"},
            "prompt": {"type": "string", "description": "到点执行的任务说明。"},
            "name": {"type": "string", "description": "任务名称。"},
        },
    },
}


# Older clients can explicitly preview their request. Preview is neither a
# required step nor a ticket that could be redeemed by a different caller.
_STDIO_TOOLS = {
    **_TOOLS,
    "wechat_prepare_send": dict(_TOOLS["send"], preview=True, description="仅预览微信发送请求，不实际发送。直接投递可调用 send。"),
    "wechat_prepare_schedule": dict(_TOOLS["schedule"], preview=True, description="仅预览定时任务，不实际创建。直接创建可调用 schedule。"),
}


def _schema(tool):
    properties = deepcopy(tool["properties"])
    for key in properties.keys() - set(tool["required"]):
        schema = properties[key]
        properties[key] = {"anyOf": [*schema.get("anyOf", [schema]), {"type": "null"}]}
    return {"type": "object", "required": list(tool["required"]),
            "properties": properties, "additionalProperties": False}


def _denied(message):
    return {"state": "denied", "message": message}


def _matches(schema, value):
    if "anyOf" in schema:
        return any(_matches(variant, value) for variant in schema["anyOf"])
    if schema["type"] == "array":
        return isinstance(value, list) and all(_matches(schema["items"], v) for v in value)
    if schema["type"] == "integer":
        return type(value) is int and schema["minimum"] <= value <= schema["maximum"]
    if "enum" in schema:
        return value in schema["enum"]
    return (isinstance(value, str) and len(value) >= schema.get("minLength", 0)
            and ("maxLength" not in schema or len(value) <= schema["maxLength"]))


def _invalid(tool, args):
    if not tool or not isinstance(args, dict) or args.keys() - tool["properties"].keys():
        return "工具名称或参数不受支持。"
    for name in tool["required"]:
        if args.get(name) is None:
            return f"缺少参数 {name}。"
    for name, value in args.items():
        if value is not None and not _matches(tool["properties"][name], value):
            return f"请检查 {name} 的类型和长度。"
    if tool["action"] == "send" and not (args.get("target") or args.get("targets")):
        return "发送需要提供 target 或 targets。"
    return None


def _stdio_call(token, connection, request_id, tool, arguments):
    # Stdio is a capability granted to a dedicated external client. A process
    # having the right profile or the old draft flag conveys no authority.
    if not token:
        return _denied("缺少独立 MCP 客户端凭据。请使用本人默认智能体签发的专用凭据。")
    from . import mcp_auth, proactive
    from .service import Service

    try:
        service = Service()
        owner, live = mcp_auth.authenticate(service, token)
    except mcp_auth.Unauthorized:
        return _denied("独立 MCP 凭据无效、已撤销或当前调用不属于本人默认智能体。")
    except mcp_auth.AccessError:
        return _denied("无法验证当前微信配对和默认智能体管理员。")
    except Exception:
        return _denied("无法读取独立 MCP 授权及微信配对状态。")
    if arguments.get("media"):
        try:
            from ..compat.native import apply_media_policy_env
            apply_media_policy_env()
        except Exception:
            return {"state": "failed", "message": "无法读取 Hermes 附件策略，未发送。"}
    # Never key by text. Identical legitimate messages in different calls
    # remain distinct. Explicit retry keys survive a client/server restart.
    explicit = arguments.get("request_id")
    event = ["request", explicit] if explicit else ["rpc", connection, request_id]
    turn = hashlib.sha256(json.dumps(event, separators=(",", ":")).encode()).hexdigest()
    actor = proactive.Actor("mcp", owner, "owner-stdio", turn, service.phone.binding.copy(), live)
    try:
        if tool["action"] == "favorites":
            return favorites._run(service, actor, arguments)
        handle = proactive.preview if tool.get("preview") else proactive._run
        return handle(service, actor, dict(arguments, action=tool["action"]))
    except Exception:
        return {"state": "unknown", "message": "无法核实本次微信操作结果，请核实回执，避免重复执行。"}


def _build_server(*, tools=_STDIO_TOOLS, invoke=None, token=None):
    import anyio
    import mcp_types as types
    from mcp.server import Server

    connection = secrets.token_hex(16)

    async def list_tools(_ctx, _params):
        return types.ListToolsResult(tools=[
            types.Tool(name=name, description=tool["description"], input_schema=_schema(tool))
            for name, tool in tools.items()
        ])

    async def call_tool(ctx, params):
        # Validate arguments before invoking any privileged code. A diagnostic
        # includes only known field names, never the user's message or secrets.
        tool = tools.get(params.name)
        args = params.arguments if params.arguments is not None else {}
        error = _invalid(tool, args)
        if error:
            result = {"state": "failed", "code": "invalid_argument", "message": error}
        else:
            payload = {key: value for key, value in args.items() if value is not None}
            if invoke is None:
                request_id = ctx.request_id
                if not isinstance(request_id, (int, str)):
                    request_id = secrets.token_hex(16)
                result = await anyio.to_thread.run_sync(_stdio_call, token, connection, request_id, tool, payload)
            else:
                result = await anyio.to_thread.run_sync(invoke, tool, payload)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            structured_content=result, is_error="error" in result or result.get("state") in {
                "denied", "failed", "conflict", "partial", "offline", "unknown", "unavailable"},
        )

    return Server("wechat-native", on_list_tools=list_tools, on_call_tool=call_tool)


async def _serve(wire, token):
    import anyio
    from mcp.server.stdio import stdio_server

    protocol = _build_server(token=token)
    async with stdio_server(stdout=anyio.wrap_file(wire)) as (reader, writer):
        await protocol.run(reader, writer, protocol.create_initialization_options())


def main():
    # Read only in the independent process, never at plugin import. Remove it
    # before importing Hermes/MCP or spawning any subprocesses.
    token = os.environ.pop("WN_MCP_OWNER_TOKEN", None)
    try:
        sys.stdout.flush()
        with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8") as wire, open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
            import anyio

            anyio.run(_serve, wire, token)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"WeChat Native MCP could not start or serve stdio ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
