/**
 * Message-list state (docs/04 §2.2, §6.1). Pure reducer, no React:
 * dedupe by id, `card_update` replaces in place by message_ref (C-7),
 * optimistic local messages reconciled by ack (C-11), and last_seen_id
 * advances only after a frame has been applied (C-6).
 */
import type { CardAction, Detail, ServerFrame } from "./types";

export type LocalState = "pending" | "sent" | "failed";

export interface TextItem {
  key: string; // server id as string for remote items, client key for locals
  kind: "message";
  direction: "in" | "out";
  text: string;
  version: number; // server frame version; 0 for optimistic locals
  local?: LocalState; // present => optimistic placeholder, not yet confirmed by ack
  failed?: boolean;   // marked failed after a disconnect without ack (C-10)
}

export interface CardItem {
  key: string;
  kind: "card";
  messageRef: string;
  actionToken: string;
  title: string;
  summary: string;
  details: Detail[];
  actions: CardAction[];
  expiresAt: number | null;
  result: { status: string; text: string } | null; // set by card_update (C-16)
  clickPending: boolean;                           // an action frame was sent, awaiting update (C-14)
  clickHint: string | null;                        // e.g. 15s timeout: restore buttons (C-15)
}

export type Item = TextItem | CardItem;

export interface ChatState {
  items: Item[];
  lastSeenId: number | null;
}

export const initialState: ChatState = { items: [], lastSeenId: null };

export function applyFrame(state: ChatState, frame: ServerFrame): ChatState {
  switch (frame.kind) {
    case "ready":
    case "pong":
      return state;

    case "error":
      // rate_limited / too_long etc. surface via UI callback; state itself is untouched.
      return state;

    case "ack": {
      if (!frame.client_msg_id) return state;
      const key = `local:${frame.client_msg_id}`;
      const idx = state.items.findIndex((it) => it.key === key);
      if (idx < 0) return state;
      const items = state.items.slice();
      const it = items[idx] as TextItem;
      if (it.local === "pending") items[idx] = { ...it, local: "sent" };
      return { ...state, items };
    }

    case "message": {
      const idx = state.items.findIndex((it) => it.key === String(frame.id));
      if (idx >= 0) {
        // Updates (e.g. a placeholder replaced by the real reply) arrive as a
        // new frame with the same id and a higher version; ignore stale ones.
        const it = state.items[idx] as TextItem;
        if (frame.version <= it.version) return state; // C-5
        const items = state.items.slice();
        items[idx] = { ...it, text: frame.text, version: frame.version };
        return { ...state, items };
      }
      const items = [...state.items, {
        key: String(frame.id), kind: "message" as const,
        direction: frame.direction, text: frame.text, version: frame.version,
      }];
      return advance(state, items, frame.id);
    }

    case "message_deleted": {
      // The message was recalled server-side (e.g. a placeholder retired after
      // a confirm card); drop it from the list.
      const key = String(frame.id);
      if (!state.items.some((it) => it.key === key)) return state;
      return { ...state, items: state.items.filter((it) => it.key !== key) };
    }

    case "card": {
      const key = String(frame.id);
      if (state.items.some((it) => it.key === key)) return state; // C-5
      const items = [...state.items, {
        key, kind: "card" as const,
        messageRef: frame.message_ref, actionToken: frame.action_token,
        title: frame.title, summary: frame.summary, details: frame.details,
        actions: frame.actions, expiresAt: frame.expires_at,
        result: null, clickPending: false, clickHint: null,
      }];
      return advance(state, items, frame.id);
    }

    case "card_update": {
      // Same row id as the original card: match by message_ref, replace in place (C-7).
      const idx = state.items.findIndex(
        (it) => it.kind === "card" && it.messageRef === frame.message_ref && !it.result,
      );
      if (idx < 0) return state; // unknown/expired card: nothing to replace
      const items = state.items.slice();
      const card = items[idx] as CardItem;
      items[idx] = {
        ...card, result: { status: frame.status, text: frame.text },
        clickPending: false, clickHint: null,
      };
      return { ...state, items };
    }
  }
}

/** last_seen_id only moves once the frame is in the list (C-6). */
function advance(state: ChatState, items: Item[], id: number): ChatState {
  const lastSeenId = state.lastSeenId == null ? id : Math.max(state.lastSeenId, id);
  return { items, lastSeenId };
}

/**
 * Merge a batch of history frames (newest-first on the wire). Server items
 * end up sorted by id regardless of what already exists (C-32); local
 * optimistic items keep their position after the confirmed ones.
 */
export function applyHistory(state: ChatState, frames: ServerFrame[]): ChatState {
  let next = state;
  for (const f of [...frames].reverse()) next = applyFrame(next, f);
  // applyFrame appends; re-sort server items by id so backfill lands in place.
  const server: Item[] = [];
  const locals: Item[] = [];
  for (const it of next.items) (isLocalKey(it.key) ? locals : server).push(it);
  const num = (k: string) => Number(k);
  server.sort((a, b) => num(a.key) - num(b.key));
  return { ...next, items: [...server, ...locals] };
}

function isLocalKey(key: string): boolean {
  return key.startsWith("local:");
}

// --- local (optimistic) user messages ------------------------------------------------

export function addLocalMessage(state: ChatState, clientMsgId: string, text: string): ChatState {
  // Wire semantics (docs/02): user->bot messages are direction "in".
  return { ...state, items: [...state.items, {
    key: `local:${clientMsgId}`, kind: "message", direction: "in", text, version: 0, local: "pending",
  }] };
}

/**
 * On disconnect: pending locals become "failed" (retryable) and are NOT resent
 * automatically (C-10, invariant 4).
 */
export function failPendingLocals(state: ChatState): ChatState {
  let changed = false;
  const items = state.items.map((it) => {
    if (it.kind === "message" && it.local === "pending") {
      changed = true;
      return { ...it, local: undefined, failed: true } as TextItem;
    }
    return it;
  });
  return changed ? { ...state, items } : state;
}

/** Card click bookkeeping: mark pending immediately (C-14, C-17). */
export function markCardClickPending(state: ChatState, messageRef: string): ChatState {
  const items = state.items.map((it) =>
    it.kind === "card" && it.messageRef === messageRef && !it.result
      ? { ...it, clickPending: true, clickHint: null }
      : it,
  );
  return { ...state, items };
}

/** 15s without an update: restore buttons and hint (C-15). */
export function markCardClickTimedOut(state: ChatState, messageRef: string): ChatState {
  const items = state.items.map((it) =>
    it.kind === "card" && it.messageRef === messageRef && it.clickPending
      ? { ...it, clickPending: false, clickHint: "未收到结果，可再试一次" }
      : it,
  );
  return { ...state, items };
}