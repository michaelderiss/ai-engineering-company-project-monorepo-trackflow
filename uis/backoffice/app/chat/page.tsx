"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  type ChatEventData,
  type ChatMessage,
  connectChat,
} from "../../lib/chat";

// ── Session ID generation ───────────────────────────────────────────────

function getSessionId(): string {
  const stored = sessionStorage.getItem("cx_session_id");
  if (stored) return stored;
  const id = crypto.randomUUID();
  sessionStorage.setItem("cx_session_id", id);
  return id;
}

// ── UI ──────────────────────────────────────────────────────────────────

export default function ChatPage() {
  const [sessionId] = useState(getSessionId);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [input, setInput] = useState("");
  const [connected, setConnected] = useState(false);
  const [streaming, setStreaming] = useState(false);
  const [interruptInput, setInterruptInput] = useState("");
  const clientRef = useRef<ReturnType<typeof connectChat> | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  // Accumulator for in-flight streaming message
  const streamingAccRef = useRef<string>("");

  // Scroll on new content
  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  const handleEvent = useCallback((event: ChatEventData) => {
    switch (event.event) {
      case "token_chunk": {
        streamingAccRef.current += event.data.token;
        break;
      }
      case "generation_completed": {
        const content = streamingAccRef.current;
        if (content) {
          setMessages((prev) => [
            ...prev,
            {
              role: "assistant",
              content,
              message_id: event.data.message_id,
            },
          ]);
        }
        streamingAccRef.current = "";
        setStreaming(false);
        break;
      }
      case "generation_interrupted": {
        const content = streamingAccRef.current;
        if (content) {
          setMessages((prev) => [
            ...prev,
            {
              role: "assistant",
              content,
              message_id: event.data.message_id,
              interrupted: true,
            },
          ]);
        }
        streamingAccRef.current = "";
        setStreaming(false);
        break;
      }
      case "user_message": {
        setMessages((prev) => [
          ...prev,
          {
            role: "user",
            content: event.data.text,
            message_id: event.data.message_id,
          },
        ]);
        setStreaming(true);
        break;
      }
      case "session_snapshot": {
        setMessages(event.data.messages);
        streamingAccRef.current = "";
        setStreaming(false);
        break;
      }
      case "interrupt_requested":
      case ":keepalive":
        break;
    }
  }, []);

  const handleConnected = useCallback(() => {
    setConnected(true);
  }, []);

  useEffect(() => {
    const client = connectChat(sessionId, handleEvent, handleConnected);
    clientRef.current = client;
    return () => {
      client.disconnect();
    };
  }, [sessionId, handleEvent, handleConnected]);

  const sendMessage = useCallback(() => {
    const text = input.trim();
    if (!text || !clientRef.current) return;
    clientRef.current.sendMessage(text);
    setInput("");
  }, [input]);

  const handleInterrupt = useCallback(() => {
    const newInput = interruptInput.trim();
    if (!clientRef.current) return;
    clientRef.current.sendInterrupt(newInput);
    if (newInput) {
      setInterruptInput("");
    }
  }, [interruptInput]);

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
      }
    },
    [sendMessage],
  );

  return (
    <div className="flex flex-col h-screen max-w-3xl mx-auto">
      {/* Header */}
      <header className="border-b px-4 py-3 flex items-center gap-2">
        <h1 className="text-lg font-semibold">CX Agent Chat</h1>
        <span
          className={`w-2 h-2 rounded-full ${
            connected ? "bg-green-500" : "bg-red-500"
          }`}
          title={connected ? "Connected" : "Disconnected"}
        />
        <span className="text-xs text-gray-500 ml-auto">
          Session: {sessionId.slice(0, 8)}&hellip;
        </span>
      </header>

      {/* Messages */}
      <div className="flex-1 overflow-y-auto px-4 py-4 space-y-4">
        {messages.length === 0 && !streaming && (
          <p className="text-gray-400 text-center mt-8">
            Send a message to start chatting with the CX agent.
          </p>
        )}

        {messages.map((msg) => (
          <div
            key={msg.message_id}
            className={`flex ${
              msg.role === "user" ? "justify-end" : "justify-start"
            }`}
          >
            <div
              className={`max-w-[80%] rounded-lg px-4 py-2 whitespace-pre-wrap ${
                msg.role === "user"
                  ? "bg-blue-600 text-white"
                  : "bg-gray-100 text-gray-900"
              }`}
            >
              {msg.content}
              {msg.interrupted && (
                <span className="block text-xs text-amber-600 mt-1 italic">
                  (generation interrupted)
                </span>
              )}
            </div>
          </div>
        ))}

        {/* Streaming placeholder */}
        {streaming && streamingAccRef.current === "" && (
          <div className="flex justify-start">
            <div className="max-w-[80%] rounded-lg px-4 py-2 bg-gray-100 text-gray-900">
              <span className="animate-pulse">&hellip;</span>
            </div>
          </div>
        )}

        <div ref={bottomRef} />
      </div>

      {/* Interrupt bar (shown while streaming) */}
      {streaming && (
        <div className="border-t bg-amber-50 px-4 py-2">
          <div className="flex items-center gap-2">
            <span className="text-sm text-amber-700">
              Agent is generating&hellip;
            </span>
            <button
              onClick={() => {
                clientRef.current?.sendInterrupt("");
              }}
              className="ml-auto px-3 py-1 text-sm bg-amber-200 hover:bg-amber-300 rounded"
            >
              Stop
            </button>
          </div>
          <div className="flex items-center gap-2 mt-1">
            <input
              type="text"
              value={interruptInput}
              onChange={(e) => setInterruptInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && e.shiftKey) return;
                if (e.key === "Enter") {
                  e.preventDefault();
                  handleInterrupt();
                }
              }}
              placeholder="Or redirect with new input&hellip;"
              className="flex-1 px-2 py-1 text-sm border rounded"
            />
            <button
              onClick={handleInterrupt}
              disabled={!interruptInput.trim()}
              className="px-3 py-1 text-sm bg-amber-600 text-white rounded disabled:opacity-50"
            >
              Redirect
            </button>
          </div>
        </div>
      )}

      {/* Input area */}
      <div className="border-t px-4 py-3">
        <div className="flex gap-2">
          <input
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder="Type a message&hellip;"
            disabled={!connected}
            className="flex-1 px-3 py-2 border rounded-lg disabled:opacity-50"
          />
          <button
            onClick={sendMessage}
            disabled={!connected || !input.trim()}
            className="px-4 py-2 bg-blue-600 text-white rounded-lg disabled:opacity-50"
          >
            Send
          </button>
        </div>
      </div>
    </div>
  );
}