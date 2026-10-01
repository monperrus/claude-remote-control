"""Builders for the SDK stream-json payloads carried in /worker/events (§3, §5)."""

from __future__ import annotations

import uuid
from typing import Any

Json = dict[str, Any]


def new_uuid() -> str:
    return str(uuid.uuid4())


def assistant_text(text: str, session_id: str, model: str = "ccremote") -> Json:
    """An assistant turn with one text block."""
    return {
        "type": "assistant",
        "uuid": new_uuid(),
        "session_id": session_id,
        "parent_tool_use_id": None,
        "message": {
            "id": "msg_" + uuid.uuid4().hex[:24],
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    }


def result(session_id: str, text: str = "", is_error: bool = False,
           duration_ms: int = 0) -> Json:
    """End-of-turn marker."""
    return {
        "type": "result",
        "subtype": "error_during_execution" if is_error else "success",
        "uuid": new_uuid(),
        "session_id": session_id,
        "is_error": is_error,
        "result": text,
        "duration_ms": duration_ms,
        "duration_api_ms": 0,
        "num_turns": 1,
        "total_cost_usd": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def system_init(session_id: str, cwd: str, model: str = "ccremote",
                tools: list[str] | None = None) -> Json:
    return {
        "type": "system",
        "subtype": "init",
        "uuid": new_uuid(),
        "session_id": session_id,
        "cwd": cwd,
        "model": model,
        "tools": tools or [],
        "mcp_servers": [],
        "permissionMode": "default",
    }


def control_response(request_id: str, response: Json | None = None,
                     error: str | None = None) -> Json:
    """Answer to a control_request (§5)."""
    inner: Json = {"request_id": request_id}
    if error is not None:
        inner.update(subtype="error", error=error)
    else:
        inner.update(subtype="success", response=response or {})
    return {"type": "control_response", "uuid": new_uuid(), "response": inner}


def can_use_tool(request_id: str, tool_name: str, tool_input: Json, tool_use_id: str) -> Json:
    """Permission prompt shown on the phone (pair with worker_status=requires_action)."""
    return {
        "type": "control_request",
        "uuid": new_uuid(),
        "request_id": request_id,
        "request": {"subtype": "can_use_tool", "tool_name": tool_name, "input": tool_input,
                    "tool_use_id": tool_use_id},
    }


def user_text(payload: Json) -> str:
    """Plain text of an inbound `user` payload (string or content blocks)."""
    content = payload.get("message", {}).get("content", "")
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content
                     if isinstance(b, dict) and b.get("type") == "text")
