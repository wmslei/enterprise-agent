"""docs/00 §9 「签名与幂等」: webhook signature/timestamp rules, key
interchangeability, event routing and event/msg dedup — all at the wire level
against the live services, on the post-split topology (docs/13): the panel
ingests gateway-back action clicks (/webhooks/back) and system events
(/webhooks/systems/{system}); gateway-back ingests front/agent events
(/webhooks/front, /webhooks/agent) and panel-originated sends (POST /messages)."""
import json

import httpx

from common import signing

from tests.contracts.helpers import (api, internal_token, post_event,
                                     post_event_stale_ts, read_rows)

MSG = {"agent_user_id": "au_contract_unknown", "message_id": "m_contract_1",
       "context": {"conversation_id": "c1", "scope": "direct", "channel_metadata": {}},
       "content": "hi", "attachments": []}
APPROVAL = {"approval_id": "ap_9999", "version": 1,
            "approver_uid": "lisi", "applicant_uid": "zhangsan"}
ACTION = {"agent_user_id": "au_contract_unknown", "action_token": "tok_contract",
          "action_id": "approve",
          "context": {"conversation_id": "c1", "message_ref": "mr_1", "scope": "direct",
                      "channel_metadata": {}}}


def _panel_inbox(svc, event_id):
    return read_rows(f"{svc.tmpdir}/control_plane.db",
                     "SELECT * FROM inbox WHERE event_id=?", (event_id,))


def test_bad_signature_and_stale_timestamp_never_enqueued(services):
    r = post_event(services.hub_url, "back", "not-the-right-key",
                   "action.invoked", ACTION, event_id="evt_bad_sig")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_signature"

    r = post_event_stale_ts(services.hub_url, "back",
                            services.back.k_back_to_panel, "action.invoked", ACTION)
    assert r.status_code == 401

    # nothing from the back source made it into the panel inbox
    rows = read_rows(f"{services.tmpdir}/control_plane.db",
                     "SELECT COUNT(*) c FROM inbox WHERE source='back'")
    assert rows[0]["c"] == 0


def test_keys_are_not_interchangeable(services):
    # K_BACK->PANEL key on a system endpoint
    r = post_event(services.hub_url, "systems/oa", services.back.k_back_to_panel,
                   "approval.created", APPROVAL)
    assert r.status_code == 401
    # a system webhook secret on the back-action endpoint
    r = post_event(services.hub_url, "back", services.hub.systems["oa"].webhook_secret,
                   "action.invoked", ACTION)
    assert r.status_code == 401
    # front key on the agent endpoint, agent key on the front endpoint (back's webhooks)
    r = post_event(services.back_url, "agent", services.back.k_front_to_back,
                   "message.completed", {})
    assert r.status_code == 401
    r = post_event(services.back_url, "front", services.back.k_agent_to_back,
                   "inbound.message", {})
    assert r.status_code == 401


def test_event_type_must_match_endpoint(services):
    r = post_event(services.hub_url, "back", services.back.k_back_to_panel,
                   "approval.created", APPROVAL)
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_event_type"
    r = post_event(services.hub_url, "systems/oa", services.hub.systems["oa"].webhook_secret,
                   "message.received", MSG)
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_event_type"


def test_duplicate_event_id_returns_202_but_processes_once(services):
    eid = "evt_contract_dup"
    for _ in range(3):
        r = post_event(services.hub_url, "back", services.back.k_back_to_panel,
                       "action.invoked", ACTION, event_id=eid)
        assert r.status_code == 202
    assert len(_panel_inbox(services, eid)) == 1


def test_duplicate_msg_id_delivers_once(services):
    """Repeated POST /messages (panel -> back) with the same msg_id: one queue
    row, one delivery."""
    from tests.e2e.helpers import bind_user, wait_until
    ws, _token = bind_user(services, "ct_msg_user", "zhangsan")
    try:
        au = read_rows(f"{services.tmpdir}/gateway_back.db",
                       "SELECT agent_user_id FROM agent_users ORDER BY created_at DESC LIMIT 1"
                       )[0]["agent_user_id"]
        body = json.dumps({"msg_id": "m_dup_contract", "to": au,
                           "message": {"type": "text", "text": "契约消息"}}).encode()
        headers = {"Content-Type": "application/json",
                   **signing.make_headers(services.back.k_panel_to_back, body)}
        url = f"{services.back_url}/messages"
        r1 = httpx.post(url, content=body, headers=headers, timeout=10)
        assert r1.status_code == 200, r1.text
        r2 = httpx.post(url, content=body, headers=headers, timeout=10)
        assert r2.status_code == 200, r2.text
        assert r1.json()["msg_id"] == r2.json()["msg_id"] == "m_dup_contract"

        queued = read_rows(f"{services.tmpdir}/gateway_back.db",
                           "SELECT COUNT(*) c FROM outbox WHERE msg_id='m_dup_contract'")
        assert queued[0]["c"] == 1

        delivered = lambda: read_rows(  # noqa: E731
            f"{services.tmpdir}/gateway.db",
            "SELECT COUNT(*) c FROM chat_messages WHERE channel_user_id=? "
            "AND direction='out' AND payload_json LIKE ?",
            ("ct_msg_user", "%契约消息%"))[0]["c"]
        assert wait_until(delivered, timeout=15) == 1
    finally:
        ws.close()


def test_post_messages_strips_agent_user_id_context(services):
    """Panel may relay the agent's run context verbatim; it carries the
    agent_user_id pass-through key (docs/13 §5.2), which back must strip
    instead of rejecting the request."""
    from tests.e2e.helpers import bind_user
    ws, _token = bind_user(services, "ct_ctx_user", "zhangsan")
    try:
        au = read_rows(f"{services.tmpdir}/gateway_back.db",
                       "SELECT agent_user_id FROM agent_users ORDER BY created_at DESC LIMIT 1"
                       )[0]["agent_user_id"]
        body = json.dumps({"msg_id": "m_ctx_strip", "to": au,
                           "message": {"type": "text", "text": "透传键剥离"},
                           "context": {"conversation_id": "c_x", "reply_to": "m_y",
                                       "channel_metadata": {}, "agent_user_id": au}}).encode()
        headers = {"Content-Type": "application/json",
                   **signing.make_headers(services.back.k_panel_to_back, body)}
        r = httpx.post(f"{services.back_url}/messages", content=body, headers=headers, timeout=10)
        assert r.status_code == 200, r.text
        payload = json.loads(read_rows(f"{services.tmpdir}/gateway_back.db",
                                       "SELECT payload_json FROM outbox WHERE msg_id='m_ctx_strip'"
                                       )[0]["payload_json"])
        assert payload["context"]["conversation_id"] == "c_x"
        assert "agent_user_id" not in payload["context"]
    finally:
        ws.close()


def test_idempotency_key_decision_applies_once(services):
    tok_zs = internal_token(services, "zhangsan")
    r = api(services.internal_url, tok_zs, "POST", "/oa/api/approvals",
            json={"type": "purchase", "title": "契约幂等采购单", "reason": "r", "amount": 10})
    assert r.status_code == 201, r.text
    approval_id = r.json()["id"]

    tok_lisi = internal_token(services, "lisi")
    headers = {"Idempotency-Key": "idem-contract-1"}
    body = {"decision": "approve", "version": 1, "comment": "同意"}
    r1 = api(services.internal_url, tok_lisi, "POST", f"/oa/api/approvals/{approval_id}/decision",
             json=body, headers=headers)
    assert r1.status_code == 200, r1.text
    r2 = api(services.internal_url, tok_lisi, "POST", f"/oa/api/approvals/{approval_id}/decision",
             json=body, headers=headers)
    assert r2.status_code == 200, r2.text
    assert r2.json() == r1.json()  # replayed first result

    rows = read_rows(f"{services.tmpdir}/internal.db",
                     "SELECT * FROM idempotency_keys WHERE key='idem-contract-1'")
    assert len(rows) == 1
    hist = read_rows(f"{services.tmpdir}/internal.db",
                     "SELECT * FROM approval_history WHERE approval_id=?", (approval_id,))
    assert sum(1 for h in hist if h["action"] == "approve") == 1