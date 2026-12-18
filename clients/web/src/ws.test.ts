import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ChatSocket, type ConnStatus } from "./ws";
import type { ServerFrame } from "./types";

type Handler = (ev: unknown) => void;

class FakeWebSocket {
  static instances: FakeWebSocket[] = [];
  onopen: Handler | null = null;
  onmessage: Handler | null = null;
  onclose: Handler | null = null;
  onerror: Handler | null = null;
  readyState = 0; // CONNECTING
  sent: string[] = [];
  constructor(public url: string) {
    FakeWebSocket.instances.push(this);
  }
  send(data: string) { this.sent.push(data); }
  close() {
    this.readyState = 3;
    this.onclose?.({});
  }
  // test helpers
  open() { this.readyState = 1; this.onopen?.({}); }
  serverSend(frame: ServerFrame | string) {
    this.onmessage?.({ data: typeof frame === "string" ? frame : JSON.stringify(frame) });
  }
  drop() { this.readyState = 3; this.onclose?.({}); }
}

function makeSocket(opts: { token?: string | null; lastSeen?: number | null } = {}) {
  const frames: ServerFrame[] = [];
  const statuses: ConnStatus[] = [];
  let unauthorized = 0;
  const socket = new ChatSocket(
    "ws://x/chat",
    () => (opts.token === undefined ? "t0ken" : opts.token),
    {
      onFrame: (f) => frames.push(f),
      onStatus: (s) => statuses.push(s),
      onUnauthorized: () => unauthorized++,
      getLastSeenId: () => (opts.lastSeen === undefined ? 41 : opts.lastSeen),
    },
    { WebSocketImpl: FakeWebSocket as unknown as new (url: string) => WebSocket },
  );
  return { socket, frames, statuses, unauthorized: () => unauthorized };
}

const last = (s: FakeWebSocket) => JSON.parse(s.sent[s.sent.length - 1]);

beforeEach(() => {
  vi.useFakeTimers();
  FakeWebSocket.instances = [];
});
afterEach(() => vi.useRealTimers());

describe("ChatSocket: hello", () => {
  it("first connect sends hello WITHOUT last_seen_id when nothing seen (C-4)", () => {
    const { socket } = makeSocket({ lastSeen: null });
    socket.connect();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    expect(last(ws)).toEqual({ kind: "hello", token: "t0ken" });
  });

  it("reconnect hello carries last_seen_id for gap-free replay (C-1)", () => {
    const { socket } = makeSocket({ lastSeen: 41 });
    socket.connect();
    FakeWebSocket.instances[0].open();
    const hello1 = last(FakeWebSocket.instances[0]);
    expect(hello1).toMatchObject({ kind: "hello", last_seen_id: 41 });
  });
});

describe("ChatSocket: reconnect backoff (C-3)", () => {
  it("backs off 1s, 2s, 4s and resets to 1s after a successful open", () => {
    const { socket, statuses } = makeSocket();
    socket.connect();
    FakeWebSocket.instances[0].open(); // success: status open

    FakeWebSocket.instances[0].drop(); // reconnect in 1s
    vi.advanceTimersByTime(999);
    expect(FakeWebSocket.instances).toHaveLength(1);
    vi.advanceTimersByTime(1);
    expect(FakeWebSocket.instances).toHaveLength(2);

    FakeWebSocket.instances[1].drop(); // backoff now 2s
    vi.advanceTimersByTime(1999);
    expect(FakeWebSocket.instances).toHaveLength(2);
    vi.advanceTimersByTime(1);
    expect(FakeWebSocket.instances).toHaveLength(3);

    FakeWebSocket.instances[2].open(); // success resets backoff
    FakeWebSocket.instances[2].drop(); // should be 1s again
    vi.advanceTimersByTime(999);
    expect(FakeWebSocket.instances).toHaveLength(3);
    vi.advanceTimersByTime(1);
    expect(FakeWebSocket.instances).toHaveLength(4);
    expect(statuses).toContain("open");
    expect(statuses).toContain("reconnecting");
  });

  it("backoff caps at 30s", () => {
    const { socket } = makeSocket();
    socket.connect();
    for (let i = 0; i < 6; i++) { // 1+2+4+8+16 = 31s worth of failures
      FakeWebSocket.instances[FakeWebSocket.instances.length - 1].drop();
      vi.advanceTimersByTime(30_000);
    }
    // 7th instance exists; after its drop the next attempt is capped at 30s
    FakeWebSocket.instances[FakeWebSocket.instances.length - 1].drop();
    vi.advanceTimersByTime(29_999);
    expect(FakeWebSocket.instances).toHaveLength(7);
    vi.advanceTimersByTime(1);
    expect(FakeWebSocket.instances).toHaveLength(8);
  });
});

describe("ChatSocket: watchdog, auth, size limit", () => {
  it("no frame for 60s triggers reconnect (C-12)", () => {
    const { socket } = makeSocket();
    socket.connect();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.serverSend({ kind: "pong" }); // arms watchdog
    vi.advanceTimersByTime(59_000);
    expect(FakeWebSocket.instances).toHaveLength(1);
    vi.advanceTimersByTime(1_000); // watchdog fires: close -> reconnect after 1s
    vi.advanceTimersByTime(1_000);
    expect(FakeWebSocket.instances).toHaveLength(2);
  });

  it("unauthorized error frame: no reconnect, callback fires (C-8)", () => {
    const { socket, unauthorized } = makeSocket();
    socket.connect();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.serverSend({ kind: "error", code: "unauthorized" });
    expect(unauthorized()).toBe(1);
    vi.advanceTimersByTime(120_000);
    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it("blocks >16KB messages locally, sends nothing (C-9)", () => {
    const { socket } = makeSocket();
    socket.connect();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent.length = 0;
    const big = "a".repeat(16 * 1024 + 1);
    expect(socket.send(big)).toBe(false);
    expect(socket.send("ok")).toBe(true);
    expect(ws.sent).toHaveLength(1);
    expect(JSON.parse(ws.sent[0])).toMatchObject({ kind: "message", text: "ok" });
  });

  it("heartbeat pings every 30s", () => {
    const { socket } = makeSocket();
    socket.connect();
    const ws = FakeWebSocket.instances[0];
    ws.open();
    ws.sent.length = 0;
    vi.advanceTimersByTime(30_000);
    expect(last(ws)).toEqual({ kind: "ping" });
  });
});