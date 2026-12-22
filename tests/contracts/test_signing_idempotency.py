"""docs/00 §9 「签名与幂等」: webhook signature/timestamp rules, key
interchangeability, event routing, event/msg/idempotency-key dedup — all at
the wire level against the live services (control plane is the webhook target
in the Phase A split)."""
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


def _inbox(svc, event_id):
    return read_rows(f"{svc.tmpdir}/control_plane.db",
                     "SELECT * FROM inbox WHERE event_id=?", (event_id,))


def test_bad_signature_and_stale_timestamp_never_enqueued(services):
    r = post_event(services.hub_url, "gateway", "not-the-right-key",
                   "message.received", MSG, event_id="evt_bad_sig")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_signature"

    r = post_event_stale_ts(services.hub_url, "gateway",
                            services.hub.k_gateway_to_hub, "message.received", MSG)
    assert r.status_code == 401

    # nothing from the gateway source made it into the inbox
    rows = read_rows(f"{services.tmpdir}/control_plane.db",
                     "SELECT COUNT(*) c FROM inbox WHERE source='gateway'")
    assert rows[0]["c"] == 0


def test_keys_are_not_interchangeable(services):
    # K_GATEWAY->HUB key on a system endpoint
    r = post_event(services.hub_url, "systems/oa", services.hub.k_gateway_to_hub,
                   "approval.created", APPROVAL)
    assert r.status_code == 401
    # a system webhook secret on the gateway endpoint
    r = post_event(services.hub_url, "gateway", services.hub.systems["oa"].webhook_secret,
                   "message.received", MSG)
    assert r.status_code == 401


def test_event_type_must_match_endpoint(services):
    r = post_event(services.hub_url, "gateway", services.hub.k_gateway_to_hub,
                   "approval.created", APPROVAL)
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_event_type"
    r = post_event(services.hub_url, "systems/oa", services.hub.systems["oa"].webhook_secret,
                   "message.received", MSG)
    assert r.status_code == 422 and r.json()["error"]["code"] == "unknown_event_type"


def test_duplicate_event_id_returns_202_but_processes_once(services):
    eid = "evt_contract_dup"
    for _ in range(3):
        r = post_event(services.hub_url, "gateway", services.hub.k_gateway_to_hub,
                       "message.received", MSG, event_id=eid)
        assert r.status_code == 202
    assert len(_inbox(services, eid)) == 1


def test_duplicate_msg_id_delivers_once(services):
    """Repeated POST /messages with the same msg_id: one delivery, same ref."""
    from tests.e2e.helpers import bind_user
    bind_user(services, "ct_msg_user", "zhangsan")

    au = read_rows(f"{services.tmpdir}/control_plane.db",
                   "SELECT agent_user_id FROM agent_users ORDER BY created_at DESC LIMIT 1"
                   )[0]["agent_user_id"]
    body = json.dumps({"msg_id": "m_dup_contract", "to": au,
                       "message": {"type": "text", "text": "契约消息"}}).encode()
    headers = {"Content-Type": "application/json",
               **signing.make_headers(services.gateway.k_hub_to_gateway, body)}
    url = f"{services.gateway_url}/messages"
    r1 = httpx.post(url, content=body, headers=headers, timeout=10)
    assert r1.status_code == 200, r1.text
    r2 = httpx.post(url, content=body, headers=headers, timeout=10)
    assert r2.status_code == 200, r2.text
    j1, j2 = r1.json(), r2.json()
    assert j1["message_ref"] == j2["message_ref"]
    assert j1["status"] == "delivered" == j2["status"]

    delivered = read_rows(f"{services.tmpdir}/gateway.db",
                          "SELECT COUNT(*) c FROM chat_messages WHERE channel_user_id=? "
                          "AND direction='out' AND payload_json LIKE ?",
                          ("ct_msg_user", "%契约消息%"))
    assert delivered[0]["c"] == 1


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
