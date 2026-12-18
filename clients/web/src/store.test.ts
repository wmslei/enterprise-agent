import { describe, it, expect } from "vitest";
import {
  addLocalMessage, applyFrame, applyHistory, failPendingLocals, initialState,
  markCardClickPending, markCardClickTimedOut, type ChatState, type CardItem,
} from "./store";
import type { ServerFrame } from "./types";

function msg(id: number, text: string, direction: "in" | "out" = "in"): ServerFrame {
  return { kind: "message", id, direction, version: 1, text };
}

function card(id: number, messageRef: string): ServerFrame {
  return {
    kind: "card", id, direction: "out", version: 1, message_ref: messageRef,
    action_token: "tok", title: "预算审批", summary: "张三提交", details: [],
    actions: [{ id: "approve", label: "同意", style: "primary" }], expires_at: null,
  };
}

describe("store: message frames", () => {
  it("dedupes messages by id (C-5)", () => {
    let s = applyFrame(initialState, msg(1, "a"));
    s = applyFrame(s, msg(1, "a"));
    expect(s.items).toHaveLength(1);
  });

  it("advances last_seen_id only after apply (C-6)", () => {
    let s = applyFrame(initialState, msg(7, "x"));
    expect(s.lastSeenId).toBe(7);
    s = applyFrame(s, msg(5, "dup")); // duplicate: no advance regression
    expect(s.lastSeenId).toBe(7);
    s = applyFrame(s, { kind: "ready", channel_user_id: "u", bound: true });
    expect(s.lastSeenId).toBe(7);
  });
});

describe("store: cards", () => {
  it("card_update replaces the card in place, keeping position (C-7)", () => {
    let s = applyFrame(initialState, msg(1, "hi"));
    s = applyFrame(s, card(2, "ref-1"));
    s = applyFrame(s, msg(3, "later"));
    const upd: ServerFrame = {
      kind: "card_update", id: 2, direction: "out", version: 2,
      message_ref: "ref-1", status: "success", text: "已同意",
    };
    s = applyFrame(s, upd);
    expect(s.items.map((it) => it.key)).toEqual(["1", "2", "3"]);
    const c = s.items[1] as CardItem;
    expect(c.result).toEqual({ status: "success", text: "已同意" });
  });

  it("card_update for an unknown message_ref is ignored", () => {
    const s = applyFrame(initialState, {
      kind: "card_update", id: 9, direction: "out", version: 2,
      message_ref: "nope", status: "success", text: "t",
    });
    expect(s).toBe(initialState);
  });

  it("click pending / 15s timeout restores buttons with hint (C-14/C-15/C-17)", () => {
    let s = applyFrame(initialState, card(2, "ref-1"));
    s = markCardClickPending(s, "ref-1");
    expect((s.items[0] as CardItem).clickPending).toBe(true);
    s = markCardClickTimedOut(s, "ref-1");
    const c = s.items[0] as CardItem;
    expect(c.clickPending).toBe(false);
    expect(c.clickHint).toBeTruthy();
  });

  it("click timeout does not touch a card that already got its result", () => {
    let s = applyFrame(initialState, card(2, "ref-1"));
    s = applyFrame(s, {
      kind: "card_update", id: 2, direction: "out", version: 2,
      message_ref: "ref-1", status: "success", text: "done",
    });
    s = markCardClickPending(s, "ref-1"); // must be a no-op on a resolved card
    expect((s.items[0] as CardItem).clickPending).toBe(false);
  });
});

describe("store: optimistic locals + ack", () => {
  it("ack flips the local pending message to sent (C-11)", () => {
    let s: ChatState = addLocalMessage(initialState, "c1", "你好");
    expect(s.items[0].key).toBe("local:c1");
    s = applyFrame(s, { kind: "ack", id: 42, client_msg_id: "c1" });
    expect(s.items[0]).toMatchObject({ text: "你好", local: "sent" });
  });

  it("ack for an unknown client id is ignored", () => {
    const s = applyFrame(initialState, { kind: "ack", id: 1, client_msg_id: "ghost" });
    expect(s).toBe(initialState);
  });

  it("disconnect fails pending locals and never auto-removes them (C-10)", () => {
    let s = addLocalMessage(initialState, "c1", "hi");
    s = failPendingLocals(s);
    expect(s.items[0]).toMatchObject({ failed: true });
    expect((s.items[0] as { local?: string }).local).toBeUndefined();
  });
});

describe("store: history", () => {
  it("history frames merge oldest-first without breaking order or dupes (C-32)", () => {
    let s = applyFrame(initialState, msg(10, "live"));
    const history: ServerFrame[] = [msg(3, "c"), msg(2, "b"), msg(1, "a")]; // newest-first
    s = applyHistory(s, history);
    expect(s.items.map((it) => it.key)).toEqual(["1", "2", "3", "10"]);
    expect(s.lastSeenId).toBe(10);
    s = applyHistory(s, history);
    expect(s.items).toHaveLength(4);
  });
});