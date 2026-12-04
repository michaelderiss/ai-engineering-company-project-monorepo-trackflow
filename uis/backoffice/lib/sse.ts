/**
 * SSE (Server-Sent Events) consumer for the backoffice dashboard.
 *
 * Uses `fetch` + `ReadableStream` so we can send the JWT via the
 * ``Authorization: Bearer`` header (bare ``EventSource`` cannot set custom
 * headers). Implements reconnection with exponential backoff and a
 * refetch‑then‑SSE recovery strategy: on reconnect the caller is expected to
 * refetch the ticket list via ``listRfpTickets()``; thereafter events flow
 * in real time for any new tickets that arrive. Deduplication is handled by
 * the caller (which keeps a ``Set<string>`` of known ticket_ids).
 */

import { API_BASE, getToken } from "./auth";

export type RfpTicketCreatedEvent = {
  ticket_id: string;
  rfp_id: string;
  client_name: string | null;
  client_country: string | null;
  services_requested: string[];
  status: string;
  created_at: string;
};

/** Small wrapper so callers get typed events. */

export type SseEvent =
  | { event: "rfp_ticket_created"; data: RfpTicketCreatedEvent }
  | { event: string; data: Record<string, unknown> };

export type SseHandler = (event: SseEvent) => void;

const INITIAL_DELAY_MS = 1000;
const MAX_DELAY_MS = 30_000;
const BACKOFF_FACTOR = 2;

/**
 * Connect to the SSE stream and dispatch events to ``onEvent``.
 *
 * Automatically reconnects with exponential backoff when the connection drops.
 * The caller is responsible for:
 * 1. Refetching the current ticket list on each reconnect (the
 *    ``reconnected`` callback is invoked before resubscribing).
 * 2. Keeping a ``Set<string>`` of already‑seen ticket IDs to guard against
 *    duplicates.
 *
 * Returns an ``unsubscribe`` function that permanently tears down the
 * subscription and stops reconnection.
 *
 * Usage:
 * ```ts
 * const seen = new Set<string>();
 * const unsubscribe = subscribeToSse(
 *   async () => {
 *     // Refetch ticket list on reconnect
 *     const tickets = await listRfpTickets();
 *     tickets.forEach((t) => seen.add(t.ticket_id));
 *     renderTickets(tickets);
 *   },
 *   (event) => {
 *     if (event.event === "rfp_ticket_created" && !seen.has(event.data.ticket_id)) {
 *       seen.add(event.data.ticket_id);
 *       showNotification(event.data);
 *     }
 *   },
 * );
 * ```
 */
export function subscribeToSse(
  reconnected: () => Promise<void>,
  onEvent: SseHandler,
  onError?: (error: unknown) => void,
): { unsubscribe: () => void } {
  let cancelled = false;
  let retryDelay = INITIAL_DELAY_MS;

  async function connect(): Promise<void> {
    while (!cancelled) {
      try {
        const token = getToken();
        if (!token) {
          cancelled = true;
          return;
        }

        const response = await fetch(`${API_BASE}/api/events/stream`, {
          method: "GET",
          headers: {
            Authorization: `Bearer ${token}`,
            Accept: "text/event-stream",
            "Cache-Control": "no-cache",
          },
        });

        if (!response.ok) {
          throw new Error(`SSE subscription failed: HTTP ${response.status}`);
        }

        // Connection is alive — reset backoff.
        retryDelay = INITIAL_DELAY_MS;

        // Invoke the recovery callback so the caller can refetch state.
        await reconnected();

         // Read the stream using the raw response body reader.
         // We use response.body.getReader() (ReadableStream) rather than
         // response.text() because the connection stays open indefinitely.
         if (!response.body || typeof response.body.getReader !== "function") {
           throw new Error("ReadableStream not available — the browser must support the Fetch ReadableStream API.");
         }
         const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";
        let currentEvent = "";
        let currentData: string[] = [];

        while (!cancelled) {
          const { done, value } = await reader.read();
          if (done) break;

           if (value) {
             buffer += decoder.decode(value, { stream: true });
           }

          const lines = buffer.split("\n");
          buffer = lines.pop() ?? "";

          for (const line of lines) {
            if (line.startsWith("event:")) {
              currentEvent = line.slice(6).trim();
            } else if (line.startsWith("data:")) {
              currentData.push(line.slice(5).trim());
            } else if (line === "" && currentEvent !== "") {
              // Empty line signals end of a frame.
              const jsonStr = currentData.join("\n");
              try {
                const parsed = JSON.parse(jsonStr) as Record<string, unknown>;
                if (currentEvent === "rfp_ticket_created") {
                  onEvent({ event: "rfp_ticket_created", data: parsed as RfpTicketCreatedEvent });
                } else {
                  onEvent({ event: currentEvent, data: parsed });
                }
              } catch {
                // Malformed JSON from the server — skip silently.
              }
              currentEvent = "";
              currentData = [];
            }
          }
        }
      } catch (error: unknown) {
        if (cancelled) return;
        if (onError) onError(error);
      }

      if (cancelled) return;

      // Exponential backoff before reconnect.
      await new Promise((resolve) => setTimeout(resolve, retryDelay));
      retryDelay = Math.min(retryDelay * BACKOFF_FACTOR, MAX_DELAY_MS);
    }
  }

  void connect();

  return {
    unsubscribe: () => {
      cancelled = true;
    },
  };
}