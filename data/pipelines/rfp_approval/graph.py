"""LangGraph for RFP approval workflow (Milestone 9 Part 3).

Consumes Part 2's approval handoff (``trackflow.rfp_response.approval_handoff/v1``).

Flow::
  route_to_approval -> arbitration -> check_approvals
                    -> [interrupt if pending, resume -> check_approvals]
                    -> final_document when all approved -> END

Each department section runs in parallel conceptually — the graph processes
all sections in a single pass and uses ``interrupt()`` to pause for human
approval when any section is still pending. When resumed with an approval,
the graph re-enters, applies the decision, and checks if all are done.
"""
from __future__ import annotations

import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Literal, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, Send, interrupt

from data.pipelines.rfp_intake.departments import (
    COMMERCIAL_DIRECTOR,
    COUNTRY_CURRENCY,
    DEPARTMENTS,
    MIN_RETURNS_TURNAROUND_HOURS,
)

logger = logging.getLogger(__name__)

HANDOFF_CONTRACT = "trackflow.rfp_response.approval_handoff/v1"
ARBITRATION_LIMIT_ENV = "RFP_ARBITRATION_MAX_ITERATIONS"
ARBITRATION_LIMIT_DEFAULT = 2


def _checkpoint_db_path() -> str:
    default = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "data", "approval_checkpoints.sqlite"
    )
    return os.getenv("RFP_APPROVAL_CHECKPOINT_DB", default)


class _CloseableSqliteSaver:
    """Wrapper around SqliteSaver that adds ``close()`` and suppresses ResourceWarning.

    SqliteSaver does not expose a ``close()`` method on its public API, but its
    underlying connection is a raw ``sqlite3.Connection``.  Closing it eagerly
    avoids ``ResourceWarning: unclosed database`` at GC time.
    """

    def __init__(self, db_path: str) -> None:
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._saver = SqliteSaver(self._conn)
        self._path = db_path
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._conn.close()
            except Exception:
                pass

    def __del__(self) -> None:
        self.close()

    def __getattr__(self, name: str):
        return getattr(self._saver, name)

    def __enter__(self) -> _CloseableSqliteSaver:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


def _create_sqlite_saver(db_path: str | None = None) -> SqliteSaver:
    """Create a SqliteSaver from a file path (returns the raw saver for compat).

    Prefer calling ``_create_closeable_saver`` to get a wrapper with ``close()``.
    """
    path = db_path or _checkpoint_db_path()
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    return SqliteSaver(conn)


def _create_closeable_saver(db_path: str | None = None) -> _CloseableSqliteSaver:
    """Create a closeable SqliteSaver wrapper (preferred over raw ``_create_sqlite_saver``)."""
    return _CloseableSqliteSaver(db_path or _checkpoint_db_path())


def _max_arbitrations() -> int:
    return max(1, int(os.getenv(ARBITRATION_LIMIT_ENV, str(ARBITRATION_LIMIT_DEFAULT))))


# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

class ApprovalSectionInfo(TypedDict, total=False):
    department_id: str
    department_name: str
    owner: str
    approver: str | None
    draft_content: str
    evaluation_result: dict[str, Any]
    section_status: str
    provisional: bool
    approval_status: str
    approved_at: str | None
    disapproval_reason: str | None


class ArbitrationResult(TypedDict, total=False):
    conflict_type: str
    arbiter: str
    resolution: str | None
    affected_sections: list[str]
    actions: str
    timestamp: str


class ApprovalState(TypedDict, total=False):
    ticket_id: str
    approval_handoff: dict[str, Any]
    client: dict[str, Any]
    currency: str | None
    ontime_sla_pct: int | None
    sections: list[ApprovalSectionInfo]
    approval_events: list[dict[str, Any]]
    arbitrations: list[ArbitrationResult]
    arbitration_iteration: int
    doc_content: str | None
    status: str
    trace: list[dict[str, Any]]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _find_section(state: ApprovalState, department_id: str) -> dict[str, Any] | None:
    for s in state.get("sections") or []:
        if s["department_id"] == department_id:
            return s
    return None


def _update_section(
    sections: list[ApprovalSectionInfo], department_id: str, **kwargs
) -> list[ApprovalSectionInfo]:
    out = list(sections)
    for i, s in enumerate(out):
        if s["department_id"] == department_id:
            d = dict(s)
            d.update(kwargs)
            out[i] = d
            break
    return out


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------

def _trace_event(node_name: str, state: ApprovalState, output: dict[str, Any]) -> dict[str, Any]:
    """Log a trace event for node execution (agent, input, output, timestamp)."""
    event = {
        "node": node_name,
        "timestamp": _now_iso(),
        "input_status": state.get("status"),
        "output_status": output.get("status"),
    }
    trace = list(state.get("trace") or [])
    trace.append(event)
    return {"trace": trace}


def route_to_approval_node(state: ApprovalState) -> dict[str, Any]:
    """Validate the handoff contract and initialise sections."""
    handoff = state["approval_handoff"]
    ticket_id = handoff.get("ticket_id")
    client = handoff.get("client") or {}
    currency = handoff.get("currency") or COUNTRY_CURRENCY.get(client.get("country") or "")

    sections: list[ApprovalSectionInfo] = []
    for s in handoff.get("sections") or []:
        sections.append({
            "department_id": s["department_id"],
            "department_name": s["department_name"],
            "owner": s["owner"],
            "approver": s.get("approver", s["owner"]),
            "draft_content": s.get("draft_content") or "",
            "evaluation_result": s.get("evaluation_result") or {},
            "section_status": s["section_status"],
            "provisional": s.get("provisional", False),
            "approval_status": s.get("approval_status", "pending"),
            "approved_at": s.get("approved_at"),
            "disapproval_reason": s.get("disapproval_reason"),
        })

    result = {
        "ticket_id": ticket_id,
        "approval_handoff": handoff,
        "client": client,
        "currency": currency,
        "ontime_sla_pct": handoff.get("ontime_sla_pct"),
        "sections": sections,
        "approval_events": [],
        "arbitrations": [],
        "arbitration_iteration": 0,
        "doc_content": None,
        "status": "waiting_for_approval",
    }
    result.update(_trace_event("route_to_approval", state, result))
    return result


# ---------------------------------------------------------------------------
# Arbitration checks (structured, no LLM)
# ---------------------------------------------------------------------------

def _check_volume_vs_capacity(sections: list[ApprovalSectionInfo]) -> dict[str, Any] | None:
    """Conflict trigger: warehouse capacity can't support lastmile's assumed volume."""
    warehouse = None
    lastmile = None
    for s in sections:
        if s["department_id"] == "warehouse":
            warehouse = s
        if s["department_id"] == "lastmile":
            lastmile = s

    if not warehouse or not lastmile:
        return None

    w_facts = (warehouse.get("evaluation_result") or {}).get("facts") or {}
    if not w_facts:
        return None

    wh_capacity = w_facts.get("warehouse_capacity") or w_facts.get("capacity")
    if wh_capacity is None:
        return None

    lm_eval = lastmile.get("evaluation_result") or {}
    lm_facts = lm_eval.get("facts") or {}
    lm_volume = lm_facts.get("assumed_monthly_volume") or lm_facts.get("monthly_volume")
    if lm_volume is None:
        return None

    try:
        capacity = int(wh_capacity)
        volume = int(lm_volume)
    except (ValueError, TypeError):
        return None

    if volume > capacity:
        capped_volume = capacity
        return {
            "conflict_type": "volume-vs-capacity",
            "arbiter": COMMERCIAL_DIRECTOR["name"],
            "resolution": (
                f"Warehouse capacity ({capacity}) cannot support lastmile's assumed volume ({volume}). "
                f"Volume capped to {capped_volume}. {COMMERCIAL_DIRECTOR['name']} has overridden the "
                f"lastmile volume projection."
            ),
            "affected_sections": ["lastmile"],
            "actions": "cap_volume",
        }
    return None


def _check_returns_sla_breach(sections: list[ApprovalSectionInfo]) -> dict[str, Any] | None:
    """Conflict trigger: any section promises under-48h returns processing."""
    low_hours_pattern = re.compile(
        r'(?:under|less than|within|below|in)\s*(?:(\d+)\s*(?:\-hour|hours?|h))',
        re.IGNORECASE,
    )

    for s in sections:
        content = s.get("draft_content") or ""
        if not content:
            continue
        matches = low_hours_pattern.findall(content)
        for hours_str in matches:
            try:
                hours = int(hours_str)
            except ValueError:
                continue
            if 0 < hours < MIN_RETURNS_TURNAROUND_HOURS:
                if s["department_id"] == "reverse":
                    return {
                        "conflict_type": "returns-sla-breach",
                        "arbiter": s["owner"],
                        "resolution": (
                            f"The reverse logistics section promises returns processing in {hours}h, "
                            f"which is below the minimum {MIN_RETURNS_TURNAROUND_HOURS}h. "
                            f"Section rejected by {s['owner']}. The draft must be revised to state "
                            f"at least {MIN_RETURNS_TURNAROUND_HOURS}h or honor the KB commitment."
                        ),
                        "affected_sections": ["reverse"],
                        "actions": "reject_section",
                    }
                else:
                    return {
                        "conflict_type": "returns-sla-breach",
                        "arbiter": COMMERCIAL_DIRECTOR["name"],
                        "resolution": (
                            f"The {s['department_name']} section promises returns processing in {hours}h, "
                            f"which is below the minimum {MIN_RETURNS_TURNAROUND_HOURS}h. "
                            f"{COMMERCIAL_DIRECTOR['name']} requires the promise to be removed."
                        ),
                        "affected_sections": [s["department_id"]],
                        "actions": "request_changes",
                    }
    return None


def _check_currency_mismatch(sections: list[ApprovalSectionInfo], expected_currency: str | None) -> dict[str, Any] | None:
    """Conflict trigger: any section quotes a different currency from the client's country."""
    if not expected_currency:
        return None

    other = "USD" if expected_currency == "EUR" else "EUR"
    other_markers = [
        re.compile(rf'\b{re.escape(other)}\b'),
        re.compile(r'\$\s*(?!0\.\d+)' if other == 'USD' else r'\u20ac\s*(?!0\.\d+)'),
    ]

    affected = []
    for s in sections:
        content = s.get("draft_content") or ""
        if any(m.search(content) for m in other_markers):
            affected.append(s["department_id"])

    if affected:
        return {
            "conflict_type": "currency-mismatch",
            "arbiter": COMMERCIAL_DIRECTOR["name"],
            "resolution": (
                f"The following sections quote in {other} instead of the expected {expected_currency}: "
                f"{', '.join(affected)}. {COMMERCIAL_DIRECTOR['name']} rewrites the offending sections."
            ),
            "affected_sections": affected,
            "actions": "rewrite_currency",
        }
    return None


def arbitration_node(state: ApprovalState) -> dict[str, Any]:
    """Detect structured conflicts and resolve them.

    Three triggers checked in order:
      1. volume-vs-capacity
      2. returns-sla-breach
      3. currency-mismatch
    """
    sections = state.get("sections") or []
    arbitrations = list(state.get("arbitrations") or [])
    iteration = state.get("arbitration_iteration", 0)
    max_iter = _max_arbitrations()

    if iteration >= max_iter:
        logger.info("Arbitration iteration limit (%d) reached \u2014 passing through", max_iter)
        result = {"status": "waiting_for_approval", "arbitrations": arbitrations}
        result.update(_trace_event("arbitration", state, result))
        return result

    currency = state.get("currency")

    for check in [_check_volume_vs_capacity, _check_returns_sla_breach]:
        conflict = check(sections)
        if conflict is not None:
            conflict["timestamp"] = _now_iso()
            arbitrations.append(conflict)
            result = {
                "arbitrations": arbitrations,
                "arbitration_iteration": iteration + 1,
                "status": "arbitration_loop",
            }
            result.update(_trace_event("arbitration", state, result))
            return result

    conflict = _check_currency_mismatch(sections, currency)
    if conflict is not None:
        conflict["timestamp"] = _now_iso()
        arbitrations.append(conflict)
        result = {
            "arbitrations": arbitrations,
            "arbitration_iteration": iteration + 1,
            "status": "arbitration_loop",
        }
        result.update(_trace_event("arbitration", state, result))
        return result

    result = {"status": "waiting_for_approval", "arbitrations": arbitrations}
    result.update(_trace_event("arbitration", state, result))
    return result


# ---------------------------------------------------------------------------
# State routing
# ---------------------------------------------------------------------------

def _route_arbitration(state: ApprovalState) -> Literal["check_approvals"]:
    """After arbitration, go check approval status."""
    return "check_approvals"


def _route_after_check(state: ApprovalState) -> Literal["check_approvals", "final_document", "__end__"]:
    """Route after check_approvals node runs.

    - If status is "done" -> final_document
    - Otherwise loop back to check_approvals (the interrupt will be raised by
      check_approvals_node, or we keep going)
    """
    status = state.get("status", "")
    if status == "done":
        return "final_document"
    if status == "failed":
        return END
    # Loop back: if an interrupt fires inside check_approvals_node,
    # the graph pauses; on resume the node runs again with the new approval.
    return "check_approvals"


# ---------------------------------------------------------------------------
# Approval check and interrupt node
# ---------------------------------------------------------------------------

def check_approvals_node(state: ApprovalState) -> dict[str, Any]:
    """Check if all sections are approved.

    - All approved: generate final doc
    - Some pending: interrupt for human input
    - Only rejected/failed: mark as failed
    """
    sections = state.get("sections") or []
    all_approved = True
    has_pending = False
    for s in sections:
        status = s.get("approval_status", "pending")
        if status == "pending":
            has_pending = True
            all_approved = False
        elif status == "rejected":
            all_approved = False

    if all_approved:
        # Don't generate doc here — the final_document_node will do it.
        # Just signal done so the router routes to final_document_node.
        result = {"status": "done"}
        result.update(_trace_event("check_approvals", state, result))
        return result

    if has_pending:
        pending_depts = [s["department_id"] for s in sections if s.get("approval_status", "pending") == "pending"]
        interrupt_value = {
            "type": "approval_required",
            "ticket_id": state.get("ticket_id"),
            "pending_sections": pending_depts,
            "sections": [
                {
                    "department_id": s["department_id"],
                    "department_name": s["department_name"],
                    "approver": s.get("approver", s.get("owner")),
                    "status": s.get("approval_status", "pending"),
                }
                for s in sections
            ],
        }
        result = interrupt(interrupt_value)
        # When resumed, result is the approval decision dict
        dept_id = result.get("department_id", "")
        decision = result.get("approval_status", "")
        logger.info("Approval received: %s -> %s", dept_id, decision)

        new_sections = _update_section(sections, dept_id, approval_status=decision)
        if decision == "approved":
            new_sections = _update_section(new_sections, dept_id, approved_at=_now_iso())

        events = list(state.get("approval_events") or [])
        events.append({
            "department_id": dept_id,
            "approval_status": decision,
            "timestamp": _now_iso(),
        })

        result = {
            "sections": new_sections,
            "approval_events": events,
        }
        result.update(_trace_event("check_approvals", state, result))
        return result

    # All remaining are rejected or failed
    result = {"status": "failed", "doc_content": None}
    result.update(_trace_event("check_approvals", state, result))
    return result


# ---------------------------------------------------------------------------
# Final document generation
# ---------------------------------------------------------------------------

def _generate_final_document(state: ApprovalState) -> dict[str, Any]:
    """Assemble the final proposal document from all approved sections."""
    sections = state.get("sections") or []
    client = state.get("client") or {}
    arbitrations = state.get("arbitrations") or []

    parts = [
        "# Final Proposal",
        "",
        f"**Client:** {client.get('name', 'Unknown')}",
        f"**Status:** Approved",
        f"**Generated:** {_now_iso()}",
        "",
        "---",
        "",
    ]

    for s in sections:
        dept_name = s.get("department_name", s["department_id"])
        content = s.get("draft_content") or ""
        status = s.get("approval_status", "unknown")
        approver = s.get("approver", s.get("owner", "Unknown"))

        parts.append(f"## {dept_name}")
        parts.append(f"*Status:* {'\u2713 Approved' if status == 'approved' else '\u2717 Rejected'} by {approver}")
        parts.append("")
        parts.append(content)
        parts.append("")
        parts.append("---")
        parts.append("")

    if arbitrations:
        parts.append("## Arbitration Summary")
        for a in arbitrations:
            parts.append(f"- **{a.get('conflict_type', 'conflict')}** resolved by {a.get('arbiter', 'Unknown')}")
            parts.append(f"  {a.get('resolution', '')}")
        parts.append("")
        parts.append("---")

    doc_content = "\n".join(parts)
    return {"doc_content": doc_content, "status": "done"}


def final_document_node(state: ApprovalState) -> dict[str, Any]:
    """Generate the final document when all sections are approved.

    Returns ``waiting_for_approval`` if any section is still pending — this
    makes the node self-contained for direct testing.
    """
    sections = state.get("sections") or []
    all_approved = True
    for s in sections:
        status = s.get("approval_status", "pending")
        if status != "approved":
            all_approved = False
            break

    if not all_approved:
        result = {"status": "waiting_for_approval"}
        result.update(_trace_event("final_document", state, result))
        return result

    result = _generate_final_document(state)
    result.update(_trace_event("final_document", state, result))
    return result


# ---------------------------------------------------------------------------
# Graph builder
# ---------------------------------------------------------------------------

def build_approval_graph(*, checkpointer: SqliteSaver | None = None) -> Any:
    """Build and compile the approval graph.

    Returns a compiled ``CompiledStateGraph`` ready to invoke.
    """
    builder = StateGraph(ApprovalState)

    # Nodes
    builder.add_node("route_to_approval", route_to_approval_node)
    builder.add_node("arbitration", arbitration_node)
    builder.add_node("check_approvals", check_approvals_node)
    builder.add_node("final_document", final_document_node)

    # Entry point
    builder.set_entry_point("route_to_approval")
    builder.add_edge("route_to_approval", "arbitration")
    builder.add_edge("arbitration", "check_approvals")
    # All routing from check_approvals is handled by the conditional router —
    # no unconditional edges, so only ONE node fires per tick.
    builder.add_conditional_edges("check_approvals", _route_after_check)
    builder.add_edge("final_document", END)

    return builder.compile(checkpointer=checkpointer)


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def _infer_state_from_exc(graph: Any, config: dict[str, Any], fallback: dict[str, Any]) -> ApprovalState:
    """Try to get partial state after a GraphInterrupt."""
    try:
        partial = graph.get_state(config)
        if partial:
            return dict(partial.values)
    except Exception:
        pass
    return _ensure_status(fallback)


def _ensure_status(d: dict[str, Any]) -> ApprovalState:
    d = dict(d)
    d.setdefault("status", "waiting_for_approval")
    return d  # type: ignore[return-value]


def run_approval(
    ticket_id: str,
    handoff: dict[str, Any],
    *,
    resume: bool = False,
    checkpointer: SqliteSaver | None = None,
    approval_inputs: dict[str, Any] | None = None,
) -> ApprovalState:
    """Run the approval graph for a ticket, handling interrupts and resumption."""
    cp = checkpointer or _create_sqlite_saver()
    graph = build_approval_graph(checkpointer=cp)
    thread_id = f"rfp-{ticket_id}"
    config = {"configurable": {"thread_id": thread_id}}

    if resume:
        return _resume_approval(graph, ticket_id, approval_inputs, config)

    # Fresh run
    initial: ApprovalState = {
        "approval_handoff": handoff,
        "ticket_id": ticket_id,
    }
    try:
        result = graph.invoke(initial, config=config)
        return dict(result)
    except GraphInterrupt:
        return _infer_state_from_exc(graph, config, {"status": "waiting_for_approval", "ticket_id": ticket_id})


def _resume_approval(
    graph: Any,
    ticket_id: str,
    approval_inputs: dict[str, Any] | None,
    config: dict[str, Any],
) -> ApprovalState:
    """Resume graph with optional approval inputs."""
    saved_state = graph.get_state(config)
    if saved_state is None:
        raise ValueError(f"No checkpoint state found for ticket {ticket_id}.")

    if not approval_inputs:
        # Plain resume
        try:
            result = graph.invoke(None, config=config)
            return dict(result)
        except GraphInterrupt:
            return _infer_state_from_exc(graph, config, {"ticket_id": ticket_id})

    # Apply approval decision and resume interrupt
    current = dict(saved_state.values)
    dept_id = approval_inputs.get("department_id", "")
    decision = approval_inputs.get("approval_status", "")

    sections = list(current.get("sections") or [])
    sections = _update_section(sections, dept_id, approval_status=decision)
    if decision == "approved":
        sections = _update_section(sections, dept_id, approved_at=_now_iso())

    events = list(current.get("approval_events") or [])
    events.append({
        "department_id": dept_id,
        "approval_status": decision,
        "timestamp": _now_iso(),
    })

    current["sections"] = sections
    current["approval_events"] = events

    try:
        result = graph.invoke(
            Command(resume={
                "department_id": dept_id,
                "approval_status": decision,
            }),
            config=config,
        )
        return dict(result)
    except GraphInterrupt:
        return _infer_state_from_exc(graph, config, current)


def submit_approval(
    ticket_id: str,
    department_id: str,
    approval_status: str,
    *,
    checkpointer: SqliteSaver | None = None,
) -> ApprovalState:
    """Submit a human approval or rejection and resume the graph."""
    cp = checkpointer or _create_sqlite_saver()
    graph = build_approval_graph(checkpointer=cp)
    thread_id = f"rfp-{ticket_id}"
    config = {"configurable": {"thread_id": thread_id}}

    saved_state = graph.get_state(config)
    if saved_state is None:
        raise ValueError(f"No checkpoint found for ticket {ticket_id}.")

    current = dict(saved_state.values)
    approval_inputs = {
        "department_id": department_id,
        "approval_status": approval_status,
    }
    return _resume_approval(graph, ticket_id, approval_inputs, config)


def get_approval_state(
    ticket_id: str,
    *,
    checkpointer: SqliteSaver | None = None,
) -> ApprovalState | None:
    """Get the current approval state for a ticket without running the graph."""
    cp = checkpointer or _create_sqlite_saver()
    graph = build_approval_graph(checkpointer=cp)
    thread_id = f"rfp-{ticket_id}"
    config = {"configurable": {"thread_id": thread_id}}
    saved = graph.get_state(config)
    if saved is None:
        # Try raw checkpointer lookup — maybe the compiled graph didn't find it
        from_data = _load_state_from_db(cp, ticket_id)
        if from_data:
            return from_data
        return None
    vals = dict(saved.values)
    if not vals:
        from_data = _load_state_from_db(cp, ticket_id)
        if from_data:
            return from_data
        return None
    return vals


def _load_state_from_db(
    checkpointer: SqliteSaver,
    ticket_id: str,
) -> ApprovalState | None:
    """Fallback: read checkpoint state directly via the saver's low-level API."""
    try:
        thread_id = f"rfp-{ticket_id}"
        config: dict[str, Any] = {"configurable": {"thread_id": thread_id}}
        saved = checkpointer.get_tuple(config)
        if saved is None:
            return None
        return dict(saved.pending_writes) if saved.pending_writes else None
    except Exception:
        return None
