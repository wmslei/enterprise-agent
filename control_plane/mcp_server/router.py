"""Minimal MCP server on POST /mcp (docs/08 §5).

JSON-RPC 2.0 over plain HTTP POST ("streamable HTTP" shape, v1 simplification:
no SSE streams, no MCP-level session header — the X-Session-Id + X-Run-Id pair
plays that role). Supports initialize / notifications/initialized / ping /
tools/list / tools/call.

Auth per request (docs/08 §5.1):
  1. `Authorization: Bearer ${K_AGENT_MCP}` — the agent service credential;
  2. `X-Session-Id` + `X-Run-Id`, always as a pair (docs/05 §7.2).

authorization_lost is a structured JSON-RPC error (code -32001), never a
tool result: the agent fails the run deterministically without feeding it
to the model (docs/07 §5.2). authorization_required (code -32002,
docs/10 §7) is the same shape for "this system was never bound": the agent
ends the run and the hub sends an on-demand bind link.
"""

import json
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from common.errors import ApiError
from common.validation import validation_error_summary
from control_plane.errors import AuthorizationLost, InternalError, Unavailable
from control_plane.mcp_server.resolve import Resolver
from control_plane.mcp_server.tools import CallRequest, _denied, build_tools

log = logging.getLogger("control_plane")

router = APIRouter()

AUTH_LOST_CODE = -32001
AUTH_REQUIRED_CODE = -32002
TOOLS = {t.name: t for t in build_tools()}


def _result(req_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _error(req_id, code: int, message: str, data: dict | None = None) -> dict:
    err = {"code": code, "message": message}
    if data:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _tool_content(out: dict) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False, default=str)}],
            "isError": "error" in out}


@router.post("/mcp")
async def mcp(request: Request):
    hub = request.app.state.hub
    if request.headers.get("Authorization", "") != f"Bearer {hub.s.k_agent_mcp}":
        await hub.audit.write(None, "mcp", "security.invalid_credentials")
        raise ApiError(401, "unauthorized", "invalid or missing bearer token")
    session_id = request.headers.get("X-Session-Id")
    run_id = request.headers.get("X-Run-Id")
    agent_user_id = request.headers.get("X-Agent-User-Id")
    if not session_id or not run_id:  # must appear as a pair (docs/05 §7.2)
        raise ApiError(400, "bad_request", "X-Session-Id and X-Run-Id are required together")

    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(_error(None, -32700, "parse error"))
    if not isinstance(body, dict) or not isinstance(body.get("method"), str):
        return JSONResponse(_error(None, -32600, "invalid request"))
    method, req_id, params = body["method"], body.get("id"), body.get("params") or {}
    notification = "id" not in body

    if method == "initialize":
        return JSONResponse(_result(req_id, {
            "protocolVersion": "2025-03-26",
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "enterprise-agent-control-plane", "version": "0.2.0"},
        }))
    if method in ("notifications/initialized", "initialized"):
        return Response(status_code=202)
    if method == "ping":
        return JSONResponse(_result(req_id, {}))
    if method in ("tools/list", "tools/call"):
        pass
    elif notification:
        return Response(status_code=202)  # unknown notification: ignore
    else:
        return JSONResponse(_error(req_id, -32601, "method not found"))

    try:
        user = await hub.mcp_resolver.resolve(agent_user_id, run_id)
    except AuthorizationLost:
        await hub.audit.write(None, "mcp", "authorization_lost", session_id)
        if notification:
            return Response(status_code=202)
        return JSONResponse(_error(req_id, AUTH_LOST_CODE, "authorization_lost"))

    if method == "tools/list":
        # v1: every active user sees the same set; per-user filtering is an extension point
        tools_out = []
        for t in TOOLS.values():
            schema = t.args.model_json_schema()
            schema.pop("title", None)
            tools_out.append({"name": t.name, "description": t.description, "inputSchema": schema})
        return JSONResponse(_result(req_id, {"tools": tools_out}))
    return JSONResponse(await _call(hub, user, params, req_id))


async def _call(hub, user, params: dict, req_id):
    name = params.get("name")
    arguments = params.get("arguments") or {}
    context = (params.get("_meta") or {}).get("context")
    actor = f"mcp:{user.run_id}"
    tool = TOOLS.get(name) if isinstance(name, str) else None
    if tool is None:
        await hub.audit.write(user.agent_user_id, actor, "tool.call", str(name), {"status": "unknown_tool"})
        return _result(req_id, _tool_content({"error": f"未知工具：{name}"}))
    try:
        args = tool.args.model_validate(arguments)
    except ValidationError as e:
        await hub.audit.write(user.agent_user_id, actor, "tool.call", name, {"status": "invalid_args"})
        # Name the failing fields — a bare "invalid arguments" gives the model
        # nothing to self-correct from.
        return _result(req_id, _tool_content({"error": "参数不符合要求：" + validation_error_summary(e)}))

    # per-system vault gate (docs/10 §7): revoked => reauth (-32001);
    # never bound / pending => on-demand bind (-32002). The gate payload rides
    # `data` so agent_core can relay it verbatim into the run's terminal event
    # and gateway-back renders the user-facing link (docs/13 §5.3).
    vstatus = await hub.vault.status(user.agent_user_id, tool.system)
    display = hub.s.systems[tool.system].display_name
    if vstatus in (None, "pending_bind"):
        ticket = await hub.identity.create_ticket("bind", tool.system, agent_user_id=user.agent_user_id)
        bind_url = f"{hub.s.hub_public_url}/oauth/bind?ticket={ticket}"
        await hub.audit.write(user.agent_user_id, actor, "tool.call", name,
                              {"status": "authorization_required", "system": tool.system})
        return _error(req_id, AUTH_REQUIRED_CODE, "authorization_required",
                      {"system": tool.system, "bind_url": bind_url, "display": display})
    if vstatus == "revoked":
        ticket = await hub.identity.create_ticket("reauth", tool.system, agent_user_id=user.agent_user_id)
        reauth_url = f"{hub.s.hub_public_url}/oauth/reauth?ticket={ticket}"
        await hub.audit.write(user.agent_user_id, actor, "tool.call", name, {"status": "authorization_lost"})
        return _error(req_id, AUTH_LOST_CODE, "authorization_lost",
                      {"system": tool.system, "reauth_url": reauth_url})

    try:
        out = await tool.handler(hub, user, CallRequest(args=args, run_id=user.run_id, context=context))
        status = "ok"
    except AuthorizationLost:
        await hub.audit.write(user.agent_user_id, actor, "tool.call", name, {"status": "authorization_lost"})
        return _error(req_id, AUTH_LOST_CODE, "authorization_lost")
    except InternalError as e:
        status = f"http_{e.status}"
        out = _denied(e)
    except Unavailable:
        status = "unavailable"
        out = {"error": "内部系统暂不可用，请稍后重试"}
    except Exception:
        log.exception("tool %s failed", name)
        status = "error"
        out = {"error": "工具执行失败"}
    await hub.audit.write(user.agent_user_id, actor, "tool.call", name, {"status": status})
    return _result(req_id, _tool_content(out))