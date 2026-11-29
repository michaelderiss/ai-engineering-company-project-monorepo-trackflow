"""Explicit LangGraph flow over the existing TrackFlow RAG functions.

Supports Milestone 8 — Agent Memory:
- Before answering: retrieve relevant memories and inject as context.
- After answering: self-evaluate for memorable content.
- Memory proposals (if any) are returned in the graph output for
  the API layer to surface to the user.

Milestone 8 Part 2 — Harness and guardrails:
- ``input_guard`` runs before routing (jailbreak, order authorization,
  personal use, sensitive requests, country policy, scope redirect).
- RAG chunks, MCP tool fields, and memory are isolated as untrusted data.
- ``output_guard`` validates every generated answer before it is returned.
"""

from __future__ import annotations

import logging
import threading
import uuid
import re
from typing import Any, Literal, TypedDict

logger = logging.getLogger(__name__)

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from data.pipelines.rag import retrieve
from services.agent.guardrails import (
    REDIRECT_MESSAGE,
    evaluate_input,
    is_memory_proposal_safe,
    isolate_external_content,
    normalize,
    sanitize_context_chunks,
    validate_output,
)
from services.agent.prompts import generate_brief_answer
from services.agent.prompts import generate_cx_answer as generate_answer
from services.agent.session import COUNTRY_NAMES, CustomerSession
from services.agent.tools import AgentMCPError, TicketLookupOutput, lookup_ticket


class AgentState(TypedDict, total=False):
    """Minimum state needed by the graph nodes."""

    question: str
    context: list[dict[str, Any]]
    answer: str
    error: str
    route: Literal["rag", "ticket", "both"]
    ticket_id: int | None
    ticket: dict[str, Any] | None
    sources: list[str]
    # Milestone 8 — Memory fields
    memory_context: str
    memory_proposal: dict[str, Any] | None
    proposal_question: str | None
    proposal_uuid: str | None
    # Milestone 8 Part 2 — Guardrail fields
    session: dict[str, Any] | None
    guard_action: str
    guard_category: str
    guardrail: str | None
    failure_type: str | None
    order_refs: list[str]
    effective_question: str
    policy_notice: str
    guardrail_events: list[dict[str, Any]]


class AgentExecutionError(RuntimeError):
    """Safe, user-facing agent execution failure."""


class AgentGraphBuildError(RuntimeError):
    """Graph compilation or structural configuration failure."""


_lock = threading.Lock()
_traces: dict[str, dict[str, Any]] = {}
_checkpointer = MemorySaver()


def receive_question(state: AgentState) -> AgentState:
    question = str(state.get("question") or "").strip()
    return {
        "question": question,
        "context": [],
        "answer": "",
        "error": "",
        "ticket": None,
        "sources": [],
        "memory_context": "",
        "memory_proposal": None,
        "proposal_question": None,
        "proposal_uuid": None,
        "guard_action": "",
        "guard_category": "",
        "guardrail": None,
        "failure_type": None,
        "order_refs": [],
        "effective_question": "",
        "policy_notice": "",
        "guardrail_events": [],
    }


def _session_from_state(state: AgentState) -> CustomerSession | None:
    raw = state.get("session")
    return CustomerSession.model_validate(raw) if raw else None


def input_guard(state: AgentState) -> AgentState:
    decision = evaluate_input(state["question"], _session_from_state(state))
    events: list[dict[str, Any]] = []
    if decision.guardrail:
        events.append({
            "guardrail": decision.guardrail,
            "failure_type": decision.failure_type.value if decision.failure_type else None,
            "action": "block" if decision.action == "block" else "redirect",
        })
    return {
        "guard_action": decision.action,
        "guard_category": decision.category,
        "guardrail": decision.guardrail,
        "failure_type": decision.failure_type.value if decision.failure_type else None,
        "order_refs": decision.order_refs,
        "effective_question": decision.effective_question,
        "policy_notice": decision.policy_notice,
        "answer": decision.response,
        "guardrail_events": events,
    }


def route_after_input(state: AgentState) -> Literal["blocked", "casual", "order_status", "classify"]:
    action = state.get("guard_action")
    if action == "block":
        return "blocked"
    if action == "redirect":
        return "casual"
    if action == "order_status":
        return "order_status"
    return "classify"


_GREETING_REPLY = re.compile(r"^(hi|hello|hey|hola|buenas|good (morning|afternoon|evening))\b")
_THANKS_REPLY = re.compile(r"^(thanks|thank you|gracias|bye|goodbye|adios)\b")


def casual_answer(state: AgentState) -> AgentState:
    """Brief answer for allowed small talk / general logistics, always redirected."""

    question = normalize(state["question"])
    if _GREETING_REPLY.search(question):
        brief = "Hello! Thanks for reaching out."
    elif _THANKS_REPLY.search(question):
        brief = "You're welcome!"
    else:
        try:
            brief = generate_brief_answer(state["question"])
        except Exception:
            logger.exception("Brief answer generation failed")
            brief = "That's outside what I usually cover, so I'll keep it short."
    return {"answer": f"{brief} {REDIRECT_MESSAGE}"}


def order_answer(state: AgentState) -> AgentState:
    """Answer tracking status from the authenticated session's own orders."""

    session = _session_from_state(state)
    lines = []
    for ref in state.get("order_refs") or []:
        if session is None or not session.owns(ref):
            continue
        order = session.orders[ref]
        lines.append(
            f"Order #{order.order_id} ({COUNTRY_NAMES[order.country]}, to {order.destination_city}) "
            f"is currently {order.status} with {order.carrier}."
        )
    answer = " ".join(lines) or "I couldn't confirm that order's status right now."
    return {"answer": answer, "sources": ["session"]}


def output_guard(state: AgentState) -> AgentState:
    validation = validate_output(
        state.get("answer"),
        session=_session_from_state(state),
        require_redirect=state.get("guard_action") == "redirect",
        prefix=state.get("policy_notice") or "",
    )
    events = list(state.get("guardrail_events") or [])
    events.extend(
        {key: event[key] for key in ("guardrail", "failure_type", "action")}
        for event in validation.events
    )
    return {"answer": validation.answer, "guardrail_events": events}


def classify_route(state: AgentState) -> AgentState:
    question = state["question"].lower()
    order_refs = set(state.get("order_refs") or [])
    match = re.search(
        r"\b(?:ticket|incident)\s*(?:#|no\.?|number)?\s*(\d+)\b",
        question,
    )
    if match is None and re.search(r"\b(?:status|state|lookup|show|find)\b", question):
        match = next(
            (m for m in re.finditer(r"\b(\d+)\b", question) if m.group(1) not in order_refs),
            None,
        )
    ticket_id = int(match.group(1)) if match else None

    rag_terms = (
        "policy",
        "return",
        "sla",
        "delivery",
        "storage",
        "carrier",
        "coverage",
        "procedure",
        "discount",
    )
    wants_rag = any(term in question for term in rag_terms)

    if ticket_id is not None and wants_rag:
        route: Literal["rag", "ticket", "both"] = "both"
    elif ticket_id is not None:
        route = "ticket"
    else:
        route = "rag"

    return {"route": route, "ticket_id": ticket_id}


def ticket_lookup(state: AgentState) -> AgentState:
    ticket_id = state.get("ticket_id")
    if ticket_id is None:
        return {
            "ticket": {"found": False, "fallback": "not_found", "ticket_id": None},
            "sources": ["ticket"],
        }

    try:
        result: TicketLookupOutput = lookup_ticket(ticket_id)
    except AgentMCPError as exc:
        raise AgentExecutionError("The ticket service could not be reached.") from exc
    ticket = result.model_dump()
    # MCP tool output is external data: free-text fields are isolated before use.
    for key in ("title", "category", "status", "origin", "branch"):
        if isinstance(ticket.get(key), str):
            ticket[key], _ = isolate_external_content(ticket[key], f"tool:get_incident.{key}")
    return {
        "ticket": ticket,
        "sources": ["ticket"],
    }


def answer_from_ticket(state: AgentState) -> AgentState:
    ticket = state.get("ticket") or {}
    if not ticket.get("found"):
        return {
            "answer": "I couldn't confirm that ticket's status right now.",
        }

    ticket_id = ticket["ticket_id"]
    status = ticket.get("status") or "unknown"
    category = ticket.get("category") or "not provided"
    title = ticket.get("title") or "no title"
    answer = (
        f"Ticket {ticket_id} ({title}) is currently {status}; "
        f"its category is {category}."
    )
    return {"answer": answer}


def _llm_question(state: AgentState) -> str:
    return state.get("effective_question") or state["question"]


def _generate(state: AgentState, context: list[dict[str, Any]]) -> str:
    session = _session_from_state(state)
    if session is None:
        return generate_answer(_llm_question(state), context)
    return generate_answer(_llm_question(state), context, session)


def retrieve_context(state: AgentState) -> AgentState:
    question = _llm_question(state)
    try:
        context = retrieve(question)
    except Exception as exc:
        raise AgentExecutionError("The knowledge base could not be searched.") from exc
    context = sanitize_context_chunks(context, source="rag")
    sources = list(state.get("sources") or [])
    if "rag" not in sources:
        sources.append("rag")

    # Enrich with remembered context from M8 memory store
    memory_context = ""
    try:
        from services.agent.memory_proposal import format_memory_context
        memory_context = format_memory_context(question)
    except Exception:
        logger.exception("Could not retrieve memory context")
    if memory_context:
        cleaned, flagged = isolate_external_content(memory_context, "memory")
        if flagged:
            memory_context = cleaned

    return {"context": context, "sources": sources, "memory_context": memory_context}


def _enrich_context_with_memories(context: list[dict[str, Any]], memory_context: str) -> list[dict[str, Any]]:
    """Append remembered context as a synthetic document chunk if present."""
    if not memory_context:
        return context
    enriched = list(context)
    enriched.append({
        "source_document": "agent-memory",
        "section": "Remembered context",
        "text": memory_context,
        "company": "trackflow",
        "language": "en",
        "chunk_index": len(context),
    })
    return enriched


def generate_grounded_answer(state: AgentState) -> AgentState:
    question = state["question"]
    context = _enrich_context_with_memories(state["context"], state.get("memory_context", ""))
    try:
        answer = _generate(state, context)
    except Exception as exc:
        raise AgentExecutionError("The answer could not be generated.") from exc

    # M8: self-evaluate for memory proposal
    proposal_data = _self_evaluate(question, answer, context)

    return {
        "answer": answer,
        **proposal_data,
    }


def answer_without_context(state: AgentState) -> AgentState:
    question = state["question"]
    answer = "I don't have enough information in our knowledge base to answer that."

    # M8: self-evaluate for memory proposal even without RAG context
    proposal_data = _self_evaluate(question, answer, [])

    return {
        "answer": answer,
        **proposal_data,
    }


def reject_empty_question(state: AgentState) -> AgentState:
    return {
        "answer": "",
        "error": "Question must not be empty.",
    }


def _self_evaluate(
    question: str,
    answer: str,
    context: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run self-evaluation for memory proposals.

    Returns a dict with memory_proposal, proposal_question, proposal_uuid keys
    (all None if nothing to remember).
    """
    try:
        from services.agent.memory_proposal import generate_with_memory_proposal
        result = generate_with_memory_proposal(question, answer, context)
        proposal = result.get("memory_proposal")
        if proposal and not is_memory_proposal_safe(str(proposal.get("content", ""))):
            return {
                "memory_proposal": None,
                "proposal_question": None,
                "proposal_uuid": None,
            }
        return {
            "memory_proposal": result.get("memory_proposal"),
            "proposal_question": result.get("proposal_question"),
            "proposal_uuid": result.get("proposal_uuid"),
        }
    except Exception:
        logger.exception("Self-evaluation failed")
        return {
            "memory_proposal": None,
            "proposal_question": None,
            "proposal_uuid": None,
        }


def route_after_receive(state: AgentState) -> Literal["classify", "empty_error"]:
    return "classify" if state["question"] else "empty_error"


def route_after_classify(state: AgentState) -> Literal["ticket", "retrieve", "ticket_then_retrieve"]:
    route = state["route"]
    if route == "ticket":
        return "ticket"
    if route == "both":
        return "ticket_then_retrieve"
    return "retrieve"


def route_after_retrieve(state: AgentState) -> Literal["generate", "no_context", "ticket_and_rag"]:
    if state.get("route") == "both":
        return "ticket_and_rag"
    return "generate" if state["context"] else "no_context"


def generate_ticket_and_rag_answer(state: AgentState) -> AgentState:
    ticket = state.get("ticket") or {}
    context = list(state.get("context") or [])

    if ticket.get("found"):
        context.append({
            "source_document": "incident-manager",
            "section": f"Ticket {ticket['ticket_id']}",
            "text": (
                f"Ticket {ticket['ticket_id']} is currently {ticket.get('status') or 'unknown'}, "
                f"category {ticket.get('category') or 'not provided'}, "
                f"title {ticket.get('title') or 'no title'}."
            ),
            "company": "trackflow",
            "language": "en",
            "chunk_index": 0,
        })
    else:
        context.append({
            "source_document": "incident-manager",
            "section": f"Ticket {ticket.get('ticket_id')}",
            "text": "I couldn't confirm that ticket's status right now.",
            "company": "trackflow",
            "language": "en",
            "chunk_index": 0,
        })

    # Enrich with remembered context
    context = _enrich_context_with_memories(context, state.get("memory_context", ""))
    question = state["question"]

    try:
        answer = _generate(state, context)
    except Exception as exc:
        raise AgentExecutionError("The combined answer could not be generated.") from exc

    # M8: self-evaluate for memory proposal
    proposal_data = _self_evaluate(question, answer, context)

    return {
        "answer": answer,
        **proposal_data,
    }


def build_agent_graph(checkpointer: MemorySaver | None = None):
    """Build and compile the graph; compilation happens before execution."""

    graph = StateGraph(AgentState)
    graph.add_node("receive", receive_question)
    graph.add_node("input_guard", input_guard)
    graph.add_node("casual_answer", casual_answer)
    graph.add_node("order_answer", order_answer)
    graph.add_node("classify", classify_route)
    graph.add_node("mcp_ticket_lookup", ticket_lookup)
    graph.add_node("ticket_answer", answer_from_ticket)
    graph.add_node("retrieve", retrieve_context)
    graph.add_node("generate", generate_grounded_answer)
    graph.add_node("ticket_and_rag_answer", generate_ticket_and_rag_answer)
    graph.add_node("no_context", answer_without_context)
    graph.add_node("output_guard", output_guard)
    graph.add_node("empty_error", reject_empty_question)

    graph.add_edge(START, "receive")
    graph.add_conditional_edges(
        "receive",
        route_after_receive,
        {"classify": "input_guard", "empty_error": "empty_error"},
    )
    graph.add_conditional_edges(
        "input_guard",
        route_after_input,
        {
            "blocked": END,
            "casual": "casual_answer",
            "order_status": "order_answer",
            "classify": "classify",
        },
    )
    graph.add_edge("casual_answer", "output_guard")
    graph.add_edge("order_answer", "output_guard")
    graph.add_conditional_edges(
        "classify",
        route_after_classify,
        {
            "ticket": "mcp_ticket_lookup",
            "retrieve": "retrieve",
            "ticket_then_retrieve": "mcp_ticket_lookup",
        },
    )
    graph.add_conditional_edges(
        "mcp_ticket_lookup",
        lambda state: "retrieve" if state["route"] == "both" else "end",
        {"retrieve": "retrieve", "end": "ticket_answer"},
    )
    graph.add_edge("ticket_answer", "output_guard")
    graph.add_conditional_edges(
        "retrieve",
        route_after_retrieve,
        {
            "generate": "generate",
            "no_context": "no_context",
            "ticket_and_rag": "ticket_and_rag_answer",
        },
    )
    graph.add_edge("generate", "output_guard")
    graph.add_edge("ticket_and_rag_answer", "output_guard")
    graph.add_edge("no_context", "output_guard")
    graph.add_edge("output_guard", END)
    graph.add_edge("empty_error", END)

    try:
        return graph.compile(checkpointer=checkpointer or _checkpointer)
    except Exception as exc:
        raise AgentGraphBuildError("Agent graph structure is invalid.") from exc


_compiled_graph = build_agent_graph()


def get_compiled_graph():
    """Return the compiled graph used by the API and evals."""

    return _compiled_graph


def run_agent(question: str, session: CustomerSession | None = None) -> dict[str, Any]:
    """Execute one graph run and persist a structured trace and checkpoints.

    ``session`` is the server-verified customer session; without it, no
    order-specific information can be disclosed.
    """

    run_id = str(uuid.uuid4())
    thread_id = f"agent-{run_id}"
    config = {"configurable": {"thread_id": thread_id}}
    final_state: dict[str, Any] = {}
    trace: dict[str, Any] = {
        "run_id": run_id,
        "thread_id": thread_id,
        "status": "running",
        "nodes": [],
        "answer": "",
        "error": "",
    }

    try:
        for update in _compiled_graph.stream(
            {"question": question, "session": session.model_dump() if session else None},
            config=config,
            stream_mode="updates",
        ):
            if not isinstance(update, dict):
                continue
            for node_name, node_output in update.items():
                node_output = dict(node_output) if isinstance(node_output, dict) else {}
                final_state.update(node_output)
                trace["nodes"].append(
                    {
                        "node": node_name,
                        "output": {
                            key: value
                            for key, value in node_output.items()
                            if key in {
                                "question",
                                "answer",
                                "error",
                                "route",
                                "ticket_id",
                                "ticket",
                                "sources",
                                "guard_action",
                                "guard_category",
                                "guardrail",
                                "failure_type",
                                "policy_notice",
                                "guardrail_events",
                            }
                        },
                    }
                )

        trace["answer"] = str(final_state.get("answer") or "")
        trace["error"] = str(final_state.get("error") or "")
        trace["status"] = "failed" if trace["error"] else "completed"
    except AgentExecutionError as exc:
        trace["status"] = "failed"
        trace["error"] = str(exc)
    except Exception as exc:
        trace["status"] = "failed"
        trace["error"] = "Agent execution failed."
        raise AgentExecutionError(trace["error"]) from exc
    finally:
        checkpoints = [
            snapshot.values
            for snapshot in reversed(list(_compiled_graph.get_state_history(config)))
        ]
        trace["checkpoints"] = checkpoints
        with _lock:
            _traces[run_id] = trace

    return {
        "run_id": run_id,
        "answer": trace["answer"],
        "error": trace["error"],
        "guardrail_events": list(final_state.get("guardrail_events") or []),
        "trace": trace,
    }


def get_trace(run_id: str) -> dict[str, Any] | None:
    with _lock:
        trace = _traces.get(run_id)
        return dict(trace) if trace else None


def get_checkpoint_history(run_id: str) -> list[dict[str, Any]]:
    with _lock:
        trace = _traces.get(run_id)
    if not trace:
        return []

    config = {"configurable": {"thread_id": trace["thread_id"]}}
    return [
        dict(snapshot.values)
        for snapshot in reversed(list(_compiled_graph.get_state_history(config)))
    ]
