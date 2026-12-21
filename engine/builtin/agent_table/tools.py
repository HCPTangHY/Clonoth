"""Engine tool declarations. Session and sender are never model arguments."""
from __future__ import annotations

import json
from functools import partial

import httpx


async def _call(name, args, ctx):
    try:
        response = await ctx.http.post(
            f"{ctx.supervisor_url}/v1/plugins/agent_table/tools/{name}",
            params={"task_id": ctx.task_id, "worker_id": ctx.worker_id,
                    "generation": ctx.session_generation, "execution_id": ctx.execution_id,
                    "tool_call_id": ctx.tool_call_id},
            json=args, timeout=15.0,
        )
        data = response.json()
        if response.is_error:
            detail = data.get("detail") if isinstance(data, dict) else None
            raise ValueError(f"{response.status_code}: {detail or 'Table request failed'}")
        return {"ok": True, "data": {"result": json.dumps(data, ensure_ascii=False)}}
    except (httpx.HTTPError, ValueError) as exc:
        text = f"Table 操作未确认成功：{exc}。写入前请先核对当前状态。"
        return {"ok": False, "error": text, "data": {"result": text}}


def _object(properties, *required):
    # Some providers require every key. The router treats null as omitted.
    fields = {}
    for key, prop in properties.items():
        if key not in required:
            prop = {**prop, "type": [prop["type"], "null"]}
            if "enum" in prop:
                prop["enum"] = [*prop["enum"], None]
        fields[key] = prop
    return {"type": "object", "properties": fields, "required": list(required),
            "additionalProperties": False}


def _tool(name, description, properties, *required):
    spec = {"name": name, "description": description + " 未使用的可选参数可省略或填 null。",
            "func": partial(_call, name), "input_schema": _object(properties, *required)}
    if "action" in properties:
        spec["action_field"] = "action"
    return spec


_TEXT = {"type": "string"}
_ID = {"type": "integer", "minimum": 1}
_MEMBER = _object({"name": _TEXT, "node": _TEXT}, "name")

TOOLS = [
    _tool("spawn_table", "向一组平级成员委派目标。非空 members 优先，否则使用 count（默认 3）。默认 fresh；fork 复制初始上下文。成果异步返回。", {
        "objective": _TEXT, "name": _TEXT, "count": {**_ID, "maximum": 8},
        "members": {"type": "array", "items": _MEMBER, "maxItems": 8},
        "context_mode": {"type": "string", "enum": ["fresh", "fork"]},
    }, "objective"),
    _tool("table_read", "成员查看本桌任务、成员和公屏。after 为已读消息编号，limit 为条数（默认 50，最多 200）。", {
        "after": {"type": "integer", "minimum": 0}, "limit": {**_ID, "maximum": 200},
    }),
    _tool("table_post", "本桌公开发言或回复。用 mentions 指定需处理消息的成员名。pin 和 unpin 必须单独调用，发言时两者都填 null。", {
        "text": _TEXT, "mentions": {"type": "array", "items": _TEXT},
        "reply_to": _ID, "pin": _ID, "unpin": _ID,
    }),
    _tool("table_todo", "成员查看和维护共享待办。创建时给出 title，修改或认领时指定 id；depends_on 为依赖的待办编号。", {
        "action": {"type": "string", "enum": ["list", "create", "claim", "release", "update", "complete"]},
        "id": _ID, "title": _TEXT, "note": _TEXT, "depends_on": {"type": "array", "items": _ID},
    }, "action"),
    _tool("table_result", "读取结果文档时 text 和 revision 均填 null。修改时提供完整 text 和读取时的 revision；空字符串会清空正文。", {
        "text": _TEXT, "revision": {"type": "integer", "minimum": 0},
    }),
    _tool("manage_table", "管理自己创建的 Table。除 list 外指定 table_id；message 用 text 补充任务说明。", {
        "action": {"type": "string", "enum": ["list", "status", "message", "pause", "resume", "cancel"]},
        "table_id": _TEXT, "text": _TEXT,
    }, "action"),
]
