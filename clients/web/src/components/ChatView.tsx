import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { fetchHistory, logout, wsUrl } from "../api";
import {
  addLocalMessage, applyFrame, applyHistory, ChatState, failPendingLocals,
  initialState, markCardClickPending, markCardClickTimedOut, type Item,
} from "../store";
import { ChatSocket, ConnStatus } from "../ws";
import type { ServerFrame } from "../types";
import { MessageView } from "./MessageView";

const HISTORY_PAGE = 50;

interface Props {
  token: string;
  user: string;
  onLoggedOut: () => void;
}

export function ChatView({ token, user, onLoggedOut }: Props) {
  const [state, setState] = useState<ChatState>(initialState);
  const [status, setStatus] = useState<ConnStatus>("connecting");
  const [bound, setBound] = useState<boolean | null>(null);
  const [draft, setDraft] = useState("");
  const [notice, setNotice] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);

  const stateRef = useRef(state);
  stateRef.current = state;
  const listRef = useRef<HTMLDivElement>(null);
  const stickToBottom = useRef(true);
  const socketRef = useRef<ChatSocket | null>(null);
  const clickTimers = useRef(new Map<string, ReturnType<typeof setTimeout>>());

  const apply = useCallback((reducer: (s: ChatState) => ChatState) => {
    setState((prev) => reducer(prev));
  }, []);

  const onFrame = useCallback((frame: ServerFrame) => {
    if (frame.kind === "ready") {
      setBound(frame.bound);
      return;
    }
    if (frame.kind === "error") {
      const hints: Record<string, string> = {
        rate_limited: "发送太频繁，请稍后再试",
        too_long: "消息超过 16 KB，已拦截",
        unknown_message_ref: "卡片已失效",
      };
      setNotice(hints[frame.code] ?? `服务端错误：${frame.code}`);
      return;
    }
    apply((s) => applyFrame(s, frame));
  }, [apply]);

  useEffect(() => {
    const socket = new ChatSocket(wsUrl(), () => token, {
      onFrame,
      onStatus: setStatus,
      onUnauthorized: onLoggedOut,
      getLastSeenId: () => stateRef.current.lastSeenId,
    });
    socketRef.current = socket;
    socket.connect();

    // Backfill history once on mount (C-32).
    fetchHistory(token)
      .then((frames) => apply((s) => applyHistory(s, frames)))
      .catch(() => setNotice("历史加载失败"));

    return () => {
      socket.close();
      for (const t of clickTimers.current.values()) clearTimeout(t);
      clickTimers.current.clear();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Disconnect => pending locals fail, not auto-resent (C-10).
  useEffect(() => {
    if (status !== "open") apply((s) => failPendingLocals(s));
  }, [status, apply]);

  // Auto-scroll only while the user is near the bottom (C-31).
  useEffect(() => {
    const el = listRef.current;
    if (el && stickToBottom.current) el.scrollTop = el.scrollHeight;
  }, [state.items]);

  function onScroll() {
    const el = listRef.current;
    if (!el) return;
    stickToBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
  }

  function send() {
    const text = draft.trim();
    if (!text) return;
    const clientMsgId = crypto.randomUUID();
    const ok = socketRef.current?.sendWithId(clientMsgId, text) ?? false;
    if (ok) {
      apply((s) => addLocalMessage(s, clientMsgId, text));
      setDraft("");
    } else {
      setNotice("连接不可用，消息未发送");
    }
  }

  function onCardAction(messageRef: string, actionToken: string, actionId: string) {
    apply((s) => markCardClickPending(s, messageRef));
    const ok = socketRef.current?.sendAction(messageRef, actionToken, actionId);
    if (!ok) {
      apply((s) => markCardClickTimedOut(s, messageRef));
      return;
    }
    const timer = setTimeout(() => {
      apply((s) => markCardClickTimedOut(s, messageRef));
      clickTimers.current.delete(messageRef);
    }, 15_000);
    clickTimers.current.set(messageRef, timer);
  }

  async function loadMore() {
    const ids = state.items
      .filter((it): it is Extract<Item, { kind: "message" }> => !it.key.startsWith("local:"))
      .map((it) => Number(it.key));
    const beforeId = ids.length ? Math.min(...ids) : undefined;
    setLoadingMore(true);
    try {
      const frames = await fetchHistory(token, beforeId, HISTORY_PAGE);
      apply((s) => applyHistory(s, frames));
    } finally {
      setLoadingMore(false);
    }
  }

  const statusLabel = useMemo(() => ({
    connecting: "连接中", open: "已连接", reconnecting: "重连中", closed: "离线",
  }[status]), [status]);

  return (
    <div className="chat-page">
      <header className="chat-header">
        <div>
          <strong>{user}</strong>
          <span className={`status status-${status}`}> {statusLabel}</span>
        </div>
        <div className="muted">
          {bound === null ? "" : bound ? "已绑定内部账号" : "未绑定：发任意消息获取绑定链接"}
        </div>
        <button
          className="logout"
          onClick={async () => {
            await logout(token);
            onLoggedOut();
          }}
        >
          退出
        </button>
      </header>

      <div className="message-list" ref={listRef} onScroll={onScroll}>
        <button className="load-more" onClick={loadMore} disabled={loadingMore}>
          {loadingMore ? "加载中…" : "加载更早消息"}
        </button>
        {state.items.length === 0 && (
          <p className="muted center">还没有消息。发一句“你好”开始吧。</p>
        )}
        {state.items.map((it) => (
          <MessageView key={it.key} item={it} onCardAction={onCardAction} />
        ))}
      </div>

      {notice && <div className="notice" onClick={() => setNotice(null)}>{notice}</div>}

      <form
        className="chat-input"
        onSubmit={(e) => {
          e.preventDefault();
          send();
        }}
      >
        <input
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          placeholder={status === "open" ? "输入消息，回车发送" : "离线中，重连后可发送…"}
          disabled={status !== "open"}
        />
        <button type="submit" disabled={status !== "open"}>发送</button>
      </form>
    </div>
  );
}