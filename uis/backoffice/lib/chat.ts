/**
 * WebSocket chat client for the first-line CX agent (M10 Part 2).
 *
 * Connects to ``/ws/chat/{session_id}`` with JWT auth via ``?token=``,
 * receives token-by-token streaming, supports interrupt, and reconnects
 * with exponential backoff + session rehydration.
 */

import { getToken } from "./auth";

// ── Types ───────────────────────────────────────────────────────────────

export type ChatEventData =
  | { event: "token_chunk"; data: { session_id: string; token: string; sequence: number; message_id: string } }
  | { event: "generation_completed"; data: { session_id: string; message_id: string } }
  | { event: "generation_interrupted"; data: { session_id: string; message_id: string; status: string } }
  | { event: "interrupt_requested"; data: { session_id: string; new_input: string; message_id: string } }
  | { event: "user_message"; data: { session_id: string; text: string; message_id: string } }
  | { event: "session_snapshot"; data: { session_id: string; messages: ChatMessage[] } }
  | { event: ":keepalive"; data: Record<string, never> };

export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
  message_id: string;
  interrupted?: boolean;
  timestamp?: string;
}

export type ChatEventHandler = (event: ChatEventData) => void;

// ── Constants ───────────────────────────────────────────────────────────

const INITIAL_DELAY_MS = 1000;
const MAX_DELAY_MS = 30_000;
const BACKOFF_FACTOR = 2;

// ── Chat client ─────────────────────────────────────────────────────────

export interface ChatClient {
  sendMessage(text: string): void;
  sendInterrupt(newInput: string): void;
  disconnect(): void;
}

/**
 * Open a WebSocket connection to the CX agent chat for a given session_id.
 *
 * Returns a ``ChatClient`` for sending messages/interrupts. The callbacks
 * receive parsed events as they arrive.
 */
export function connectChat(
  sessionId: string,
  onEvent: ChatEventHandler,
  onReconnected?: () => void,
  onError?: (error: unknown) => void,
): ChatClient {
  let ws: WebSocket | null = null;
  let cancelled = false;
  let retryDelay = INITIAL_DELAY_MS;

  function getWsUrl(): string | null {
    const token = getToken();
    if (!token) return null;
    // Derive base from API_BASE or current location
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    const host = window.location.host;
    return `${protocol}//${host}/ws/chat/${sessionId}?token=${encodeURIComponent(token)}`;
  }

  async function connect(): Promise<void> {
    while (!cancelled) {
      const url = getWsUrl();
      if (!url) {
        cancelled = true;
        return;
      }

      try {
        ws = new WebSocket(url);

        ws.onopen = () => {
          retryDelay = INITIAL_DELAY_MS;
          if (onReconnected) onReconnected();
        };

        ws.onmessage = (event: MessageEvent) => {
          try {
            const parsed = JSON.parse(event.data) as ChatEventData;
            onEvent(parsed);

            // On session_snapshot, the conversation is restored (reconnect)
            if (parsed.event === "session_snapshot" && onReconnected) {
              onReconnected();
            }
          } catch {
            // Malformed payload — skip
          }
        };

        ws.onclose = () => {
          ws = null;
          if (cancelled) return;
          // Exponential backoff reconnect
          setTimeout(() => void connect(), retryDelay);
          retryDelay = Math.min(retryDelay * BACKOFF_FACTOR, MAX_DELAY_MS);
        };

        ws.onerror = () => {
          // onclose will fire after onerror, triggering reconnect
        };

        // Wait until disconnected
        await new Promise<void>((resolve) => {
          const check = setInterval(() => {
            if (cancelled || ws === null || ws.readyState === WebSocket.CLOSED || ws.readyState === WebSocket.CLOSING) {
              clearInterval(check);
              resolve();
            }
          }, 200);
        });
      } catch (error: unknown) {
        if (cancelled) return;
        if (onError) onError(error);
        // Wait before retry
        await new Promise((resolve) => setTimeout(resolve, retryDelay));
        retryDelay = Math.min(retryDelay * BACKOFF_FACTOR, MAX_DELAY_MS);
      }
    }
  }

  // Start connection
  void connect();

  return {
    sendMessage(text: string) {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({
          event: "user_message",
          data: { text },
        }));
      }
    },
    sendInterrupt(newInput: string) {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({
          event: "interrupt_requested",
          data: { new_input: newInput },
        }));
      }
    },
    disconnect() {
      cancelled = true;
      if (ws) {
        ws.close();
        ws = null;
      }
    },
  };
}