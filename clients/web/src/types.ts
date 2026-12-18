/** Wire types for the simple_chat adapter (docs/02 §9.3, docs/04). */

export interface Detail {
  label: string;
  value: string;
}

export interface CardAction {
  id: string;
  label: string;
  style?: "primary" | "danger" | string;
}

/** adapter -> client frames, discriminated by `kind`. */
export type ServerFrame =
  | { kind: "ready"; channel_user_id: string; bound: boolean }
  | { kind: "ack"; id: number; client_msg_id: string | null }
  | { kind: "message"; id: number; direction: "in" | "out"; version: number; text: string }
  | { kind: "message_deleted"; id: number; direction: "in" | "out"; version: number }
  | {
      kind: "card"; id: number; direction: "in" | "out"; version: number;
      message_ref: string; action_token: string; title: string; summary: string;
      details: Detail[]; actions: CardAction[]; expires_at: number | null;
    }
  | {
      kind: "card_update"; id: number; direction: "in" | "out"; version: number;
      message_ref: string; status: string; text: string;
    }
  | { kind: "error"; code: string; message?: string }
  | { kind: "pong" };

/** client -> adapter frames. `action` never carries identity (docs/04 §5.2). */
export type ClientFrame =
  | { kind: "hello"; token: string; last_seen_id?: number }
  | { kind: "message"; client_msg_id: string; text: string }
  | { kind: "action"; message_ref: string; action_token: string; action_id: string }
  | { kind: "ping" };

export const MAX_TEXT_BYTES = 16 * 1024;