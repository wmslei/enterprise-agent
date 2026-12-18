import type { Item } from "../store";
import { ConfirmCard } from "./ConfirmCard";

/**
 * Renders one list item. All server text goes through React text nodes —
 * never innerHTML (docs/04 §2.4, §4.3, C-19/C-22). URLs are the only thing
 * turned into markup, and only http/https schemes (C-21).
 */
export function MessageView({ item, onCardAction }: {
  item: Item;
  onCardAction: (messageRef: string, actionToken: string, actionId: string) => void;
}) {
  if (item.kind === "card") {
    return (
      <div className="bubble out">
        <ConfirmCard card={item} onAction={onCardAction} />
      </div>
    );
  }

  // direction is the wire semantics (docs/02): "in" = user->bot, "out" = bot->user.
  const cls = item.direction === "in" ? "bubble out user" : "bubble out bot";
  return (
    <div className={cls}>
      <PlainText text={item.text} />
      {item.local === "pending" && <span className="muted small"> 送达中…</span>}
      {item.failed && (
        <span className="failed small"> 发送失败（重连后不会自动重发）</span>
      )}
    </div>
  );
}

// Note: ASCII ? and ! are allowed inside URLs so query strings survive;
// only whitespace, markup chars and CJK punctuation terminate a URL.
export const URL_RE = /(https?:\/\/[^\s<>"'）)，,。；;、]+)/g;

export function PlainText({ text }: { text: string }) {
  const parts = text.split(URL_RE);
  return (
    <span className="plain-text">
      {parts.map((part, i) =>
        /^https?:\/\//.test(part) ? (
          <a key={i} href={part} target="_blank" rel="noopener noreferrer">{part}</a>
        ) : (
          <span key={i} style={{ whiteSpace: "pre-wrap" }}>{part}</span>
        ),
      )}
    </span>
  );
}