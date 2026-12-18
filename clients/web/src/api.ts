/** HTTP API for the simple_chat adapter (docs/02 §9.2). Same-origin only. */
import type { ServerFrame } from "./types";

const TOKEN_KEY = "ea_chat_token";
const USER_KEY = "ea_chat_user";

export function savedToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function savedUser(): string | null {
  return localStorage.getItem(USER_KEY);
}

export function saveSession(token: string, user: string): void {
  localStorage.setItem(TOKEN_KEY, token);
  localStorage.setItem(USER_KEY, user);
}

export function clearSession(): void {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
}

export async function logout(token: string): Promise<void> {
  try {
    await fetch("/chat/logout", { method: "POST", headers: { Authorization: `Bearer ${token}` } });
  } catch {
    // best-effort: local clear proceeds even if the server call fails
  }
}

async function post(path: string, body: unknown): Promise<Response> {
  return fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

export async function register(username: string, password: string): Promise<void> {
  const r = await post("/chat/register", { username, password });
  if (!r.ok) {
    const detail = await r.json().catch(() => ({}));
    throw new Error(detail?.error?.message ?? `注册失败（${r.status}）`);
  }
}

export async function login(username: string, password: string): Promise<string> {
  const r = await post("/chat/login", { username, password });
  if (!r.ok) throw new Error("账号或密码错误");
  const j = await r.json();
  return j.token as string;
}

export async function fetchHistory(token: string, beforeId?: number, limit = 50): Promise<ServerFrame[]> {
  const q = new URLSearchParams({ limit: String(limit) });
  if (beforeId != null) q.set("before_id", String(beforeId));
  const r = await fetch(`/chat/history?${q}`, { headers: { Authorization: `Bearer ${token}` } });
  if (!r.ok) throw new Error(`历史加载失败（${r.status}）`);
  return (await r.json()).messages as ServerFrame[];
}

/** WS URL derived from the page origin; the dev proxy and static hosting keep it same-origin. */
export function wsUrl(): string {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  return `${proto}://${location.host}/chat/ws`;
}