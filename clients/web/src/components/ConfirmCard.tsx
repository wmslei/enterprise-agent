import { useEffect, useState } from "react";
import type { CardItem } from "../store";
import { PlainText } from "./MessageView";

const STATUS_LABEL: Record<string, string> = {
  success: "已完成", failed: "处理失败", expired: "已过期", cancelled: "已取消",
};

function countdown(expiresAt: number | null, now: number): string | null {
  if (expiresAt == null) return null;
  const left = Math.round(expiresAt * 1000 - now);
  if (left <= 0) return "已过等待期限（以服务端判定为准）";
  const min = Math.floor(left / 60000);
  const sec = Math.floor((left % 60000) / 1000);
  return `剩余 ${min} 分 ${sec.toString().padStart(2, "0")} 秒`;
}

export function ConfirmCard({ card, onAction }: {
  card: CardItem;
  onAction: (messageRef: string, actionToken: string, actionId: string) => void;
}) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);

  if (card.result) {
    return (
      <div className="card resolved">
        <div className="card-title"><PlainText text={card.title} /></div>
        <div className={`card-result result-${card.result.status}`}>
          {STATUS_LABEL[card.result.status] ?? card.result.status}：{card.result.text}
        </div>
      </div>
    );
  }

  const remain = countdown(card.expiresAt, now);
  return (
    <div className="card">
      <div className="card-title"><PlainText text={card.title} /></div>
      {card.summary && <div className="card-summary"><PlainText text={card.summary} /></div>}
      <table className="card-details">
        <tbody>
          {card.details.map((d, i) => (
            <tr key={i}>
              <td className="label"><PlainText text={d.label} /></td>
              <td><PlainText text={d.value} /></td>
            </tr>
          ))}
        </tbody>
      </table>
      {remain && <div className="muted small">{remain}</div>}
      <div className="card-actions">
        {card.actions.map((a) => (
          <button
            key={a.id}
            className={a.style === "danger" ? "danger" : a.style === "primary" ? "primary" : ""}
            disabled={card.clickPending}
            // Client never judges expiry itself (C-18): the core decides.
            onClick={() => onAction(card.messageRef, card.actionToken, a.id)}
          >
            {card.clickPending ? "处理中…" : a.label}
          </button>
        ))}
      </div>
      {card.clickHint && <div className="muted small">{card.clickHint}</div>}
    </div>
  );
}