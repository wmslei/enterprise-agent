"""Confirmation card templates. All content comes from re-fetched internal data, never from model output."""

from datetime import datetime, timezone

TYPE_LABELS = {"purchase": "采购", "leave": "请假", "expense": "报销"}
LABELS = {"approve": ("同意", "primary"), "reject": ("拒绝", "danger"), "cancel": ("取消", "default")}


def _clip(s: str | None, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[:n] + "…"


def approval_card(approval: dict, token: str, actions: list[str], expires_at: float, comment: str | None = None,
                  summary: str = "") -> dict:
    who = approval.get("applicant_name") or "未知申请人"
    label = TYPE_LABELS.get(approval.get("type"), approval.get("type") or "")
    dept = approval.get("applicant_department")
    details = [{"label": "申请人", "value": f"{who}（{dept}）" if dept else who}]
    if approval.get("amount") is not None:
        details.append({"label": "金额", "value": f"¥{approval['amount']:,.2f}"})
    details.append({"label": "事由", "value": _clip(approval.get("reason"), 200)})
    details.append({"label": "单据版本", "value": f"v{approval['version']}"})
    if comment:
        details.append({"label": "备注", "value": _clip(comment, 200)})
    return {
        "type": "confirm_request",
        "action_token": token,
        "title": f"审批：{who}的{label}申请",
        "summary": summary or _clip(approval.get("title"), 80),
        "details": details,
        "actions": [{"id": a, "label": LABELS[a][0], "style": LABELS[a][1]} for a in actions],
        "expires_at": datetime.fromtimestamp(expires_at, timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def result(status: str, text: str) -> dict:
    return {"type": "action_result", "status": status, "text": text}
