"""Pydantic form of the contracts in docs/00-contracts.md.

Nothing in here may carry channel-specific fields (open_id, channel name, ...);
`channel_metadata` is opaque and only passed through by the core.
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- webhook envelope (§3.1) -------------------------------------------------


class Envelope(Strict):
    event_id: str = Field(min_length=1, max_length=128)
    type: str
    ts: datetime
    data: dict[str, Any]


# --- C1: gateway-front -> gateway-back events (docs/13 §5.1) -----------------


class InboundMessage(Strict):
    """front → back: a normalized inbound channel message. `conversation_id` is
    front's internal conversations-table id (reply targeting); `message_id` is
    front's internal message id and doubles as the agent idempotency key."""
    channel: str
    channel_user_id: str
    conversation_id: str
    conversation_ref: dict[str, Any] = Field(default_factory=dict)
    text: str = Field(max_length=16 * 1024)
    message_id: str
    idempotency_key: str = Field(min_length=1, max_length=128)
    tenant_id: str = "default"  # docs/14 T1: the adapter's tenant, stamped by front
    metadata: dict[str, Any] = Field(default_factory=dict)


class FrontActionInvoked(Strict):
    """front → back: a normalized confirm/cancel click. back resolves the
    binding and forwards an ActionInvoked to the panel."""
    channel: str
    channel_user_id: str
    conversation_id: str
    scope: Literal["direct", "group"] = "direct"
    action_token: str
    action_id: str
    message_ref: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


FRONT_EVENTS: dict[str, type[BaseModel]] = {
    "inbound.message": InboundMessage,
    "action.invoked": FrontActionInvoked,
}


class ActionContext(Strict):
    conversation_id: str
    message_ref: str
    scope: Literal["direct", "group"] = "direct"
    channel_metadata: dict[str, Any] = Field(default_factory=dict)


class ActionInvoked(Strict):
    """back → panel webhook (docs/13 §5.6): agent_user_id is resolved by back
    from its own channel_bindings."""
    agent_user_id: str
    action_token: str
    action_id: str
    context: ActionContext


# --- C2: internal system -> core events (§3.4) --------------------------------

ApprovalStatus = Literal["pending", "approved", "rejected", "withdrawn"]


class ApprovalCreated(Strict):
    approval_id: str
    version: int = Field(ge=1)
    approver_uid: str
    applicant_uid: str


class ApprovalChanged(Strict):
    approval_id: str
    version: int = Field(ge=1)
    status: ApprovalStatus
    operator_uid: str
    applicant_uid: str


class UserToggled(Strict):
    uid: str


# Event type registry per system (docs/10 §8.3): the webhook route carries the
# system, so payloads with bare uids can never be attributed to the wrong system.
SYSTEM_EVENTS: dict[str, dict[str, type[BaseModel]]] = {
    "oa": {
        "approval.created": ApprovalCreated,
        "approval.changed": ApprovalChanged,
        "user.disabled": UserToggled,
        "user.enabled": UserToggled,
    },
    # v1: HR is read-only queries, no event source; structure kept for the future
    "hr": {},
}


# --- Message union (§4) -------------------------------------------------------


class TextMessage(Strict):
    type: Literal["text"] = "text"
    text: str


class Detail(Strict):
    label: str
    value: str


class ActionButton(Strict):
    id: str
    label: str
    style: Literal["primary", "danger", "default"] = "default"


class ConfirmRequest(Strict):
    type: Literal["confirm_request"] = "confirm_request"
    action_token: str
    title: str
    summary: str = ""
    details: list[Detail] = Field(default_factory=list)
    actions: list[ActionButton] = Field(min_length=1)
    expires_at: datetime | None = None


class ActionResult(Strict):
    type: Literal["action_result"] = "action_result"
    status: Literal["success", "failed", "expired", "cancelled"]
    text: str


class DeletedMessage(Strict):
    """Recall a previously delivered message (e.g. retire a placeholder)."""
    type: Literal["deleted"] = "deleted"


Message = Annotated[TextMessage | ConfirmRequest | ActionResult | DeletedMessage, Field(discriminator="type")]


# --- C3: gateway operation API (§5) ----------------------------------------


class SendContext(Strict):
    conversation_id: str | None = None
    reply_to: str | None = None
    channel_metadata: dict[str, Any] = Field(default_factory=dict)
    tenant_id: str = "default"  # docs/14 T1: run context carries the tenant end-to-end


class Delivery(Strict):
    mode: Literal["reply", "push"] = "push"
    must_deliver: bool = False


class SendTarget(Strict):
    """One delivery target resolved by gateway-back from channel_bindings
    (docs/13 §5.1 back → front). `to` on the request is record-only."""
    channel: str
    channel_user_id: str
    conversation_ref: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class NoticeMeta(Strict):
    """Marks a /messages request as a rate-limited notice (docs/13 §5.5).

    gateway-back dedupes by (to, kind) via its notices table: a notice whose
    kind was delivered within notice_interval is suppressed (200 + queued=
    false) instead of reaching the user. force bypasses the check (e.g. the
    user was just re-enabled and must be notified). front never sees this
    field — back consumes it at the API edge and enqueues plain messages.
    """
    kind: str
    force: bool = False


class SendMessageRequest(Strict):
    msg_id: str
    to: str
    message: Message
    context: SendContext | None = None
    delivery: Delivery = Field(default_factory=Delivery)
    targets: list[SendTarget] = Field(default_factory=list)
    run_id: str | None = None  # agent run that issued a confirm card (docs/13 §7 dedupe)
    notice: NoticeMeta | None = None


class DeliveryResult(Strict):
    channel: str
    status: Literal["delivered", "failed"]
    error: str | None = None


class SendMessageResponse(Strict):
    msg_id: str
    message_ref: str
    status: Literal["delivered", "failed"]
    deliveries: list[DeliveryResult]


class UpdateMessageRequest(Strict):
    seq: int = Field(ge=1)
    message: Message


class BindingDisplay(Strict):
    name: str
    department: str | None = None


class BindingConfirmRequest(Strict):
    """panel → back (docs/13 §6 case b): panel already knows the agent_user_id."""
    state: str
    agent_user_id: str
    system: str | None = None  # which internal system was authorized (docs/10 §6.2, record-only)
    display: BindingDisplay


class BindingEnsureRequest(Strict):
    """panel → back (docs/13 §6 case a): panel only has the emp_no."""
    state: str
    emp_no: str
    system: str | None = None
    display: BindingDisplay


class BindingEnsureResponse(Strict):
    agent_user_id: str
    display_name: str = ""


class LifecycleStatusRequest(Strict):
    """panel → back (docs/13 §5.5a): OA user.disabled/enabled, local part done."""
    agent_user_id: str
    status: Literal["active", "disabled"]
    reason: str = ""


# --- C4: agent events (agent -> control plane, docs/05 §5.2, docs/07 §4) -------


class AgentEvent(Strict):
    """Event envelope pushed by the agent's event emitter. `seq` is monotonic
    within a run; replay uses GET /runs/{run_id}/events?after_seq=N instead."""
    event_id: str = Field(min_length=1, max_length=128)
    run_id: str
    session_id: str
    seq: int = Field(ge=1)
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    ts: datetime


# --- C5: command plane (control plane -> agent, docs/07 §3) --------------------


class AgentMessageIn(Strict):
    """POST /sessions/{session_id}/messages body. `session_id` is opaque to the
    agent. `agent_user_id` (docs/13 §5.2) is carried by gateway-back and stored
    inside runs.context_json; agent_core only passes it through to the tool planes."""
    source: Literal["user", "workflow", "system"] = "user"
    text: str = Field(max_length=16 * 1024)
    context: dict[str, Any] | None = None
    idempotency_key: str = Field(min_length=1, max_length=128)
    agent_user_id: str | None = None
    tenant_id: str = "default"  # docs/14 T1: rides into runs.context_json -> X-Tenant-Id
