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


class Context(Strict):
    conversation_id: str
    reply_to: str | None = None
    scope: Literal["direct", "group"] = "direct"
    channel_metadata: dict[str, Any] = Field(default_factory=dict)


# --- C1: gateway -> core events (§3.3) ------------------------------------


class MessageReceived(Strict):
    agent_user_id: str
    message_id: str
    context: Context
    content: str = Field(max_length=16 * 1024)
    attachments: list[Any] = Field(default_factory=list, max_length=0)


class BindingRemoved(Strict):
    agent_user_id: str
    channel: str
    reason: Literal["user_request", "admin", "offboarding"]
    remaining_bindings: int = Field(ge=0)


class ActionContext(Strict):
    conversation_id: str
    message_ref: str
    scope: Literal["direct", "group"] = "direct"
    channel_metadata: dict[str, Any] = Field(default_factory=dict)


class ActionInvoked(Strict):
    agent_user_id: str
    action_token: str
    action_id: str
    context: ActionContext


CONNECTION_EVENTS: dict[str, type[BaseModel]] = {
    "message.received": MessageReceived,
    "binding.removed": BindingRemoved,
    "action.invoked": ActionInvoked,
}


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


class Delivery(Strict):
    mode: Literal["reply", "push"] = "push"
    must_deliver: bool = False


class SendMessageRequest(Strict):
    msg_id: str
    to: str
    message: Message
    context: SendContext | None = None
    delivery: Delivery = Field(default_factory=Delivery)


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
    state: str
    agent_user_id: str
    system: str | None = None  # which internal system was authorized (docs/10 §6.2, record-only)
    display: BindingDisplay


class UnbindRequest(Strict):
    agent_user_id: str
    channel: str | None = None
    reason: Literal["user_request", "admin", "offboarding"]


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
    """POST /sessions/{session_id}/messages body. `session_id` is opaque to the agent."""
    source: Literal["user", "workflow", "system"] = "user"
    text: str = Field(max_length=16 * 1024)
    context: dict[str, Any] | None = None
    idempotency_key: str = Field(min_length=1, max_length=128)
