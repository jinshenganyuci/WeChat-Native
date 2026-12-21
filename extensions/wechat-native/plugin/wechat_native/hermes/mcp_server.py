"""MCP server shared by the draft-only stdio entry point and the Hermes client."""
from copy import deepcopy
import json
import os
import sys


_NULLABLE = frozenset({"media", "member", "name"})
_TARGET = {"type": "string", "maxLength": 128, "description": "好友昵称、备注、微信 ID、群名或完整群 ID。"}
_TOOLS = {
    "wechat_prepare_send": {
        "action": "send",
        "description": "为已配对的微信创建文字、附件或群成员 @ 草稿。返回草稿编号。需要管理员在 Hermes 查看并确认。",
        "required": ("target",),
        "properties": {
            "target": _TARGET,
            "text": {"type": "string", "maxLength": 32000, "description": "拟发送的文字。", "default": ""},
            "media": {"type": "array", "items": {"type": "string"}, "maxItems": 10,
                      "description": "调用端与 Hermes 共用的本地文件路径。"},
            "member": {"type": "string", "maxLength": 128, "description": "要 @ 的群成员昵称或微信 ID。"},
        },
    },
    "wechat_prepare_schedule": {
        "action": "schedule",
        "description": "为微信创建例行投递草稿。请在 Hermes 核对目标、时间及任务内容并确认。",
        "required": ("target", "schedule", "prompt"),
        "properties": {
            "target": _TARGET,
            "schedule": {"type": "string", "maxLength": 160, "description": "Hermes 例行任务支持的时间表达式。"},
            "prompt": {"type": "string", "maxLength": 10000, "description": "到点执行的任务说明。"},
            "name": {"type": "string", "maxLength": 120, "description": "例行任务名称。"},
        },
    },
}


def _schema(tool):
    properties = deepcopy(tool["properties"])
    for key in _NULLABLE.intersection(properties).difference(tool["required"]):
        properties[key] = {"anyOf": [properties[key], {"type": "null"}]}
    return {"type": "object", "required": list(tool["required"]),
            "properties": properties, "additionalProperties": False}


def _denied(message="无法创建微信草稿。请检查 Hermes 主智能体的配置和配对状态。"):
    return {"state": "denied", "message": message}


def _valid(tool, args):
    if (not isinstance(args, dict) or not set(tool["required"]) <= args.keys()
            or args.keys() - tool["properties"].keys()):
        return False
    for key, value in args.items():
        if key in _NULLABLE and key not in tool["required"] and value is None:
            continue
        if key == "media":
            if not isinstance(value, list) or len(value) > 10 or not all(isinstance(x, str) for x in value):
                return False
        elif not isinstance(value, str) or len(value) > tool["properties"][key]["maxLength"]:
            return False
    return True


def _prepare(tool, args):
    try:
        from .proactive import prepare_draft

        if args.get("media") and os.environ.get("WN_MCP_ENABLED") == "1":
            # stdio has its own process, so the gateway hasn't exported its attachment policy here.
            from ..compat.native import apply_media_policy_env
            apply_media_policy_env()
        result = prepare_draft({"action": tool["action"], **{k: v for k, v in args.items() if v is not None}})
        if isinstance(result, dict) and isinstance(result.get("message"), str):
            if result.get("state") == "denied":
                return _denied(result["message"])
            if result.get("state") == "draft" and isinstance(result.get("draft_id"), str) and result["draft_id"]:
                return {"state": "draft", "draft_id": result["draft_id"], "message": result["message"]}
    except Exception:
        pass
    return _denied()


def _build_server(*, tools=_TOOLS, invoke=_prepare):
    import anyio
    import mcp_types as types
    from mcp.server import Server

    async def list_tools(_ctx, _params):
        return types.ListToolsResult(tools=[
            types.Tool(name=name, description=tool["description"], input_schema=_schema(tool))
            for name, tool in tools.items()
        ])

    async def call_tool(_ctx, params):
        # Validate unmodified arguments ourselves so an SDK validation diagnostic cannot echo the payload.
        tool = tools.get(params.name)
        arguments = params.arguments
        invalid = tool is None or not _valid(tool, arguments)
        result = (_denied("工具名称或参数不受支持。") if invalid
                  else await anyio.to_thread.run_sync(invoke, tool, arguments))
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))],
            structured_content=result, is_error=invalid or "error" in result,
        )

    return Server("wechat-native", on_list_tools=list_tools, on_call_tool=call_tool)


async def _serve(wire):
    import anyio
    from mcp.server.stdio import stdio_server

    protocol = _build_server()
    async with stdio_server(stdout=anyio.wrap_file(wire)) as (reader, writer):
        await protocol.run(reader, writer, protocol.create_initialization_options())


def main():
    # Give the SDK a dedicated copy of stdout. Incidental prints from imported packages or
    # service calls must never become protocol messages or expose drafts in the process log.
    try:
        sys.stdout.flush()
        with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8") as wire, open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), sys.stdout.fileno())
            import anyio

            anyio.run(_serve, wire)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"WeChat Native MCP could not start or serve stdio ({type(exc).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
