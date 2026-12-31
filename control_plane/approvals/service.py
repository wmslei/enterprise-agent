"""Deterministic approval workflows (docs/03 §9). No LLM is involved in any function here."""

import json
import logging
from datetime import datetime

from common.ids import new_id
from control_plane import cards, db
from control_plane.errors import AuthorizationLost, InternalError, Unavailable
from control_plane.systems import SYSTEM_OA
from common import clock

log = logging.getLogger("control_plane.approvals")

TYPE = "approval_decision"
ACTION_TEXT = {"approve": "同意", "reject": "拒绝"}


def _hhmm() -> str:
    return datetime.fromtimestamp(clock.now()).strftime("%H:%M")


def context_from_action(c: dict) -> dict:
    return {"conversation_id": c["conversation_id"], "channel_metadata": c.get("channel_metadata", {})}


async def issue_card(hub, uid: str, approval: dict, actions: list[str], origin: str, *, context: dict | None = None,
                     comment: str | None = None, summary: str = "", run_id: str | None = None) -> str:
    """Create a Pending Action and queue its confirm card via gateway-back.

    `run_id` (docs/13 §7): run-originated cards are registered in back's run_cards
    so the run's final text message is dropped when it only repeats the card.
    """
    params = {"approval_id": approval["id"]}
    if comment:
        params["comment"] = comment
    token, old = await hub.pending.create(uid, TYPE, approval["id"], params, approval["version"], actions, origin)
    for o in old:
        if o["card_msg_id"]:
            await _update_card(hub, o, "cancelled", "已被新的确认取代")
    row = await hub.pending.get(token)
    card = cards.approval_card(approval, token, actions, row["expires_at"], comment, summary)
    msg_id = new_id("msg")
    payload = {"msg_id": msg_id, "to": uid, "message": card, "context": context,
               "delivery": {"mode": "reply" if context else "push", "must_deliver": False}}
    if run_id:
        payload["run_id"] = run_id
    status, _ = await hub.back.send(payload)
    if status not in (200, 202):
        log.warning("back rejected card for %s: http %s", uid, status)
    await hub.pending.set_card(row["token_hash"], msg_id)
    return token


async def _update_card(hub, row, status: str, text: str) -> None:
    if row["card_msg_id"]:
        await hub.back.update_message(row["agent_user_id"], row["card_msg_id"], cards.result(status, text))


# --- approval.created -----------------------------------------------------------


async def on_created(hub, uid: str, data: dict) -> None:
    try:
        approval = await hub.systems.for_user(uid, SYSTEM_OA).get_approval(data["approval_id"])
    except AuthorizationLost:
        await hub.notify_reauth(uid, SYSTEM_OA)
        return
    except InternalError:
        await hub.audit.write(uid, "workflow", "approval.fetch_denied", data["approval_id"])
        return
    if approval["status"] != "pending":
        return
    if approval["version"] > data["version"]:  # stale event; the newer state has its own event
        return
    if approval.get("approver_uid") != await hub.identity.external_uid(uid, SYSTEM_OA):
        return
    await issue_card(hub, uid, approval, ["approve", "reject"], "workflow")


# --- approval.changed -----------------------------------------------------------


async def on_changed(hub, uid: str, data: dict) -> None:
    for row in await hub.pending.pending_for_target(TYPE, data["approval_id"]):
        if row["agent_user_id"] != uid or data["version"] <= row["source_version"]:
            continue
        if not await hub.pending.finish(row["token_hash"], "superseded", {"by": "approval.changed"},
                                         from_status=("pending",)):
            continue
        if data["status"] == "pending":
            # 申请人改了单（仍 pending）：旧确认失效，立即按最新内容重发一张，
            # 审批人无需等模型重新发起。沿用旧卡的动作集（模型发起的卡带取消）。
            await _update_card(hub, row, "cancelled", "单据已变更，已按最新内容重新发送确认")
            try:
                approval = await hub.systems.for_user(uid, SYSTEM_OA).get_approval(data["approval_id"])
            except AuthorizationLost:
                await hub.notify_reauth(uid, SYSTEM_OA)
                continue
            except InternalError:
                await hub.audit.write(uid, "workflow", "approval.fetch_denied", data["approval_id"])
                continue
            if approval["status"] == "pending":
                await issue_card(hub, uid, approval, json.loads(row["allowed_actions_json"]), row["origin"])
        elif data["status"] == "withdrawn":
            text = "申请已被撤回"
        else:
            op = await hub.identity.by_external_uid(SYSTEM_OA, data["operator_uid"])
            who = "你" if op == uid else ((await hub.identity.display_name(op)) if op else "其他人")
            text = f"已由{who or '其他人'}处理"
        await _update_card(hub, row, "cancelled", text)

    # Applicant notification: someone else decided their approval (deterministic text, no LLM).
    if data["status"] not in ("approved", "rejected"):
        return
    external = await hub.identity.external_uid(uid, SYSTEM_OA)
    if data["applicant_uid"] != external or data["operator_uid"] == external:
        return
    try:
        approval = await hub.systems.for_user(uid, SYSTEM_OA).get_approval(data["approval_id"])
    except AuthorizationLost:
        await hub.notify_reauth(uid, SYSTEM_OA)
        return
    except InternalError:
        await hub.audit.write(uid, "workflow", "approval.fetch_denied", data["approval_id"])
        return
    op = await hub.identity.by_external_uid(SYSTEM_OA, data["operator_uid"])
    who = (await hub.identity.display_name(op)) if op else ""
    verb = "同意" if data["status"] == "approved" else "拒绝"
    title = approval.get("title") or data["approval_id"]
    await hub.reply(uid, f"你提交的《{title}》已由{who or '其他人'}{verb}。")


# --- action.invoked -------------------------------------------------------------


async def on_action(hub, uid: str, data: dict) -> None:
    ctx = context_from_action(data["context"])
    row = await hub.pending.get(data["action_token"])
    if not row:
        await hub.audit.write(uid, "user", "security.unknown_token")
        await hub.reply(uid, "操作无效", ctx)
        return
    if row["agent_user_id"] != uid:
        await hub.audit.write(uid, "user", "security.token_owner_mismatch", row["token_hash"][:12])
        return
    status = row["status"]
    if status in ("executed", "executing"):
        await hub.reply(uid, "已处理", ctx)
        return
    if status == "pending" and row["expires_at"] <= clock.now():
        await hub.pending.finish(row["token_hash"], "expired", from_status=("pending",))
        await _update_card(hub, row, "expired", "确认已过期")
        return
    if status != "pending":
        await hub.reply(uid, "该确认已失效", ctx)
        return
    action_id = data["action_id"]
    if action_id not in json.loads(row["allowed_actions_json"]):
        await hub.audit.write(uid, "user", "security.action_not_allowed", row["token_hash"][:12],
                               {"action": action_id})
        await hub.reply(uid, "操作无效", ctx)
        return
    if not await hub.pending.cas_executing(row["token_hash"], action_id):
        await hub.reply(uid, "已处理", ctx)
        return
    await hub.audit.write(uid, "user", "pending.clicked", row["token_hash"][:12], {"action": action_id})
    if action_id == "cancel":
        await hub.pending.finish(row["token_hash"], "cancelled", chosen="cancel", from_status=("executing",))
        await _update_card(hub, row, "cancelled", "已取消")
        return
    await execute(hub, await hub.pending.by_hash(row["token_hash"]))


async def execute(hub, row) -> None:
    """Run an `executing` approval_decision. Safe to call again for the same row (same Idempotency-Key)."""
    uid, th = row["agent_user_id"], row["token_hash"]
    approval_id = row["target"]
    decision = row["chosen_action"]
    internal = hub.systems.for_user(uid, SYSTEM_OA)
    params = json.loads(row["params_json"])
    try:
        approval = await internal.get_approval(approval_id)
        stale = approval["version"] != row["source_version"] or approval["status"] != "pending"
        if stale:
            await hub.pending.finish(th, "superseded", {"reason": "version_changed"}, from_status=("executing",))
            await _update_card(hub, row, "cancelled", "单据已变更，请重新确认")
            if approval["status"] == "pending" and approval.get("approver_uid") == await hub.identity.external_uid(uid, SYSTEM_OA):
                await issue_card(hub, uid, approval, ["approve", "reject"], "workflow")
            return
        await internal.decide(approval_id, decision, row["source_version"], params.get("comment"),
                              "pa:" + th[:16])
    except AuthorizationLost:
        await hub.pending.finish(th, "failed", {"reason": "authorization_lost"}, from_status=("executing",))
        await _update_card(hub, row, "failed", "授权已失效，请重新授权后再试")
        await hub.notify_reauth(uid, SYSTEM_OA)
        return
    except Unavailable:
        return  # stays `executing`; recovery retries with the same key
    except InternalError as e:
        if e.status == 409 and e.code == "version_conflict":
            await hub.pending.finish(th, "superseded", {"reason": "version_conflict"}, from_status=("executing",))
            await _update_card(hub, row, "cancelled", "单据已变更，请重新确认")
            try:
                latest = await internal.get_approval(approval_id)
                if latest["status"] == "pending" and latest.get("approver_uid") == await hub.identity.external_uid(uid, SYSTEM_OA):
                    await issue_card(hub, uid, latest, ["approve", "reject"], "workflow")
            except Exception:
                pass
            return
        text = "该申请已被处理" if e.status == 409 else "没有权限处理该申请"
        await hub.pending.finish(th, "failed", {"reason": f"http_{e.status}"}, from_status=("executing",))
        await _update_card(hub, row, "failed", text)
        return
    await hub.pending.finish(th, "executed", {"decision": decision}, from_status=("executing",))
    text = f"已由你于 {_hhmm()} {ACTION_TEXT[decision]}"
    await _update_card(hub, row, "success", text)


# --- maintenance ----------------------------------------------------------------


async def recover_executing(hub) -> None:
    for row in await hub.pending.stuck_executing():
        if row["attempts"] >= 3:
            if await hub.pending.finish(row["token_hash"], "failed", {"reason": "unknown_outcome"},
                                         from_status=("executing",)):
                await _update_card(hub, row, "failed", "结果未确认，请在审批系统中核实")
                await hub.reply(row["agent_user_id"], "审批结果未确认，请在审批系统中核实。")
            continue
        async with db.tx(hub.conn):
            await db.run(hub.conn, "UPDATE pending_actions SET attempts=attempts+1, consumed_at=? WHERE token_hash=?",
                         clock.now(), row["token_hash"])
        await execute(hub, await hub.pending.by_hash(row["token_hash"]))


async def expire_due(hub) -> None:
    for row in await hub.pending.due_expired():
        if await hub.pending.finish(row["token_hash"], "expired", from_status=("pending",)):
            await _update_card(hub, row, "expired", "确认已过期")
