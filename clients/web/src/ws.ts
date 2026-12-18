/**
 * WebSocket transport for the simple_chat adapter (docs/04 §2.1, §6.1).
 * Framework-agnostic so vitest can drive it with a fake WebSocket:
 * connect + hello within 5s, heartbeat every 30s, 60s silence => reconnect,
 * exponential backoff 1s->2s->...->30s capped, reset on success.
 */
import { MAX_TEXT_BYTES, type ClientFrame, type ServerFrame } from "./types";

export type ConnStatus = "connecting" | "open" | "reconnecting" | "closed";

export interface SocketHandlers {
  onFrame: (frame: ServerFrame) => void;
  onStatus: (status: ConnStatus) => void;
  /** Token came back invalid: caller must clear it and go to login. */
  onUnauthorized: () => void;
  /** Last processed outbound message id, sent in every hello (C-1, C-4). */
  getLastSeenId: () => number | null;
}

export interface SocketOptions {
  WebSocketImpl?: new (url: string) => WebSocket;
  heartbeatMs?: number;
  watchdogMs?: number;
  maxBackoffMs?: number;
}

export class ChatSocket {
  private ws: WebSocket | null = null;
  private status: ConnStatus = "connecting";
  private backoffMs: number;
  private heartbeatMs: number;
  private watchdogMs: number;
  private maxBackoffMs: number;
  private wsImpl: new (url: string) => WebSocket;
  private timers: ReturnType<typeof setTimeout>[] = [];
  private watchdog: ReturnType<typeof setTimeout> | null = null;
  private closedByUser = false;
  private helloSent = false;

  constructor(private url: string, private getToken: () => string | null,
              private handlers: SocketHandlers, options: SocketOptions = {}) {
    this.wsImpl = options.WebSocketImpl ?? WebSocket;
    this.heartbeatMs = options.heartbeatMs ?? 30_000;
    this.watchdogMs = options.watchdogMs ?? 60_000;
    this.maxBackoffMs = options.maxBackoffMs ?? 30_000;
    this.backoffMs = 1000;
  }

  connect(): void {
    this.closedByUser = false;
    this.open();
  }

  /** Returns false when offline or the text exceeds 16 KB (blocked locally, C-9). */
  send(text: string): boolean {
    return this.sendWithId(crypto.randomUUID(), text);
  }

  /** Send with a caller-chosen client_msg_id so the ack can be matched (C-11). */
  sendWithId(clientMsgId: string, text: string): boolean {
    if (this.status !== "open" || !this.ws) return false;
    if (new TextEncoder().encode(text).length > MAX_TEXT_BYTES) return false;
    const frame: ClientFrame = { kind: "message", client_msg_id: clientMsgId, text };
    this.ws.send(JSON.stringify(frame));
    return true;
  }

  sendAction(messageRef: string, actionToken: string, actionId: string): boolean {
    if (this.status !== "open" || !this.ws) return false;
    const frame: ClientFrame = {
      kind: "action", message_ref: messageRef, action_token: actionToken, action_id: actionId,
    };
    this.ws.send(JSON.stringify(frame));
    return true;
  }

  close(): void {
    this.closedByUser = true;
    this.teardown();
    this.setStatus("closed");
  }

  private open(): void {
    const token = this.getToken();
    if (!token) {
      this.setStatus("closed");
      return;
    }
    this.helloSent = false;
    this.setStatus(this.backoffMs === 1000 ? "connecting" : "reconnecting");
    let ws: WebSocket;
    try {
      ws = new this.wsImpl(this.url);
    } catch {
      this.scheduleReconnect();
      return;
    }
    this.ws = ws;
    ws.onopen = () => {
      if (this.ws !== ws) return;
      this.backoffMs = 1000; // reset after a successful connect (C-3)
      this.setStatus("open");
      this.sendHello();
      this.armHeartbeat();
    };
    ws.onmessage = (ev: MessageEvent) => {
      if (this.ws !== ws) return;
      this.armWatchdog();
      let frame: ServerFrame;
      try {
        frame = JSON.parse(String(ev.data));
      } catch {
        return;
      }
      if (frame.kind === "error" && frame.code === "unauthorized") {
        this.handlers.onUnauthorized();
        this.closedByUser = true; // no reconnect: token is gone (C-8)
        this.teardown();
        this.setStatus("closed");
        return;
      }
      this.handlers.onFrame(frame);
    };
    ws.onclose = () => {
      if (this.ws !== ws) return;
      this.teardown();
      if (!this.closedByUser) this.scheduleReconnect();
    };
    ws.onerror = () => {
      /* onclose follows; reconnect handled there */
    };
  }

  private sendHello(): void {
    if (this.helloSent || !this.ws) return;
    this.helloSent = true;
    const lastSeenId = this.handlers.getLastSeenId();
    const hello: ClientFrame = lastSeenId == null
      ? { kind: "hello", token: this.getToken() ?? "" }
      : { kind: "hello", token: this.getToken() ?? "", last_seen_id: lastSeenId };
    this.ws.send(JSON.stringify(hello));
  }

  private armHeartbeat(): void {
    this.later(() => {
      if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify({ kind: "ping" }));
      this.armHeartbeat();
    }, this.heartbeatMs);
  }

  /** No frame for watchdogMs => treat the connection as dead (C-12). */
  private armWatchdog(): void {
    if (this.watchdog) clearTimeout(this.watchdog);
    this.watchdog = setTimeout(() => {
      if (this.ws) this.ws.close(); // triggers onclose -> reconnect
    }, this.watchdogMs);
  }

  private scheduleReconnect(): void {
    this.setStatus("reconnecting");
    const delay = this.backoffMs;
    this.backoffMs = Math.min(this.backoffMs * 2, this.maxBackoffMs);
    this.later(() => this.open(), delay);
  }

  private teardown(): void {
    for (const t of this.timers) clearTimeout(t);
    this.timers = [];
    if (this.watchdog) clearTimeout(this.watchdog);
    this.watchdog = null;
    if (this.ws) {
      this.ws.onopen = this.ws.onmessage = this.ws.onclose = this.ws.onerror = null;
      try {
        this.ws.close();
      } catch {
        /* already closed */
      }
      this.ws = null;
    }
  }

  private later(fn: () => void, ms: number): void {
    this.timers.push(setTimeout(fn, ms));
  }

  private setStatus(s: ConnStatus): void {
    if (this.status !== s) {
      this.status = s;
      this.handlers.onStatus(s);
    }
  }
}