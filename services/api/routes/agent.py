"""FastAPI boundary for the compiled LangGraph agent.

Extended for Milestone 8 — Agent Memory:
- POST /agent/query returns memory_proposal field when the agent
  self-evaluates content worth remembering.
- POST /agent/feedback processes user response to a pending proposal
  (approve/reject/edit), writes to memory if approved, and logs the audit.
- GET /agent/memory returns stored memories and proposal audit log.
- POST /agent/consolidate triggers cleanup.

Milestone 8 Part 2 — Guardrails:
- POST /agent/query accepts an optional ``session_id`` and returns the
  ``guardrail_events`` triggered by the request.
- GET /agent/guardrails/summary counts guardrail triggers by guardrail,
  failure type, and action; POST /agent/guardrails/reset clears them.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from services.agent import (
    AgentExecutionError,
    get_trace,
    run_agent,
)
from services.agent.guardrails import get_summary, record_event, reset_events
from services.agent.memory import MemoryStore
from services.agent.memory_proposal import handle_user_response
from services.agent.session import get_session
from services.api.auth import get_current_user
from services.api.models import User
from services.api.rate_limiter import rate_limit

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["agent"], dependencies=[Depends(get_current_user)])


class AgentQueryRequest(BaseModel):
    question: str = Field(..., min_length=1, description="Question to answer from the TrackFlow knowledge base.")
    session_id: str | None = Field(
        None,
        description="Authenticated customer session; required for order-specific questions.",
    )


class AgentQueryResponse(BaseModel):
    run_id: str
    answer: str
    memory_proposal: dict[str, Any] | None = None
    proposal_question: str | None = None
    proposal_uuid: str | None = None
    guardrail_events: list[dict[str, Any]] = Field(default_factory=list)


class AgentFeedbackRequest(BaseModel):
    message: str = Field(..., min_length=1, description="User's response message.")


class AgentFeedbackResponse(BaseModel):
    had_pending: bool
    proposal_resolved: bool
    outcome: str | None = None
    memory_key: str | None = None
    edited_content: str | None = None
    message: str


class MemoryListResponse(BaseModel):
    entries: list[dict[str, Any]]
    stats: dict[str, Any]
    proposals: list[dict[str, Any]]


class ConsolidateResponse(BaseModel):
    dry_run: bool
    summary: dict[str, int]
    total: int
    details: list[str]


class TraceResponse(BaseModel):
    run_id: str
    thread_id: str
    status: str
    nodes: list[dict]
    answer: str
    error: str
    checkpoints: list[dict]


@router.post("/query", response_model=AgentQueryResponse)
def agent_query(
    payload: AgentQueryRequest,
    _rate_limited: None = Depends(rate_limit(route="/agent/query")),
) -> AgentQueryResponse:
    session = get_session(payload.session_id)
    if payload.session_id and session is None:
        raise HTTPException(status_code=401, detail="Customer session is not valid.")
    try:
        result = run_agent(payload.question, session=session)
    except AgentExecutionError as exc:
        logger.warning("Agent execution failed: %s", exc)
        raise HTTPException(status_code=500, detail="Agent query could not be completed.") from exc

    if result["error"]:
        raise HTTPException(status_code=400, detail=result["error"])

    logger.info("Agent query completed run_id=%s", result["run_id"])

    # Extract memory proposal from agent trace if present
    trace = get_trace(result["run_id"])
    memory_proposal = None
    proposal_question = None
    proposal_uuid = None
    if trace:
        for node in trace.get("nodes", []):
            output = node.get("output", {})
            if output.get("proposal_question"):
                memory_proposal = output.get("memory_proposal")
                proposal_question = output.get("proposal_question")
                proposal_uuid = output.get("proposal_uuid")
                break

    return AgentQueryResponse(
        run_id=result["run_id"],
        answer=result["answer"],
        memory_proposal=memory_proposal,
        proposal_question=proposal_question,
        proposal_uuid=proposal_uuid,
        guardrail_events=result.get("guardrail_events", []),
    )


class GuardrailSummaryResponse(BaseModel):
    total: int
    by_guardrail: dict[str, int]
    by_failure_type: dict[str, int]
    by_action: dict[str, int]
    recent: list[dict[str, Any]]


@router.get("/guardrails/summary", response_model=GuardrailSummaryResponse)
def guardrail_summary() -> GuardrailSummaryResponse:
    """How many times each guardrail fired in this process (test session)."""
    return GuardrailSummaryResponse(**get_summary())


@router.post("/guardrails/reset", response_model=GuardrailSummaryResponse)
def guardrail_reset() -> GuardrailSummaryResponse:
    reset_events()
    return GuardrailSummaryResponse(**get_summary())


@router.post("/feedback", response_model=AgentFeedbackResponse)
def agent_feedback(payload: AgentFeedbackRequest) -> AgentFeedbackResponse:
    """Process user feedback about a pending memory proposal.

    The user's message is classified against the pending proposal. If approved
    or edited, the memory is written to persistent storage. All decisions are
    audited in the proposal log.
    """
    try:
        result = handle_user_response(payload.message)
    except Exception as exc:
        logger.exception("Feedback processing failed")
        raise HTTPException(status_code=500, detail="Could not process feedback.") from exc

    return AgentFeedbackResponse(**result)


@router.get("/memory", response_model=MemoryListResponse)
def list_memories() -> MemoryListResponse:
    """List all stored memories, proposals, and stats."""
    try:
        entries = MemoryStore.list_all()
        stats = MemoryStore.stats()
        proposals = MemoryStore.get_proposal_log(limit=50)
    except Exception as exc:
        logger.exception("Failed to list memories")
        raise HTTPException(status_code=500, detail="Could not retrieve memory data.") from exc

    return MemoryListResponse(
        entries=entries,
        stats=stats,
        proposals=proposals,
    )


@router.post("/consolidate", response_model=ConsolidateResponse)
def consolidate_memories(dry_run: bool = True) -> ConsolidateResponse:
    """Run the memory consolidation cycle.

    By default this is a dry run (no data modified). Set dry_run=false
    to apply changes.
    """
    try:
        result = MemoryStore.consolidate(dry_run=dry_run)
    except Exception as exc:
        logger.exception("Consolidation failed")
        raise HTTPException(status_code=500, detail="Consolidation could not be completed.") from exc

    return ConsolidateResponse(**result)


@router.get("/traces/{run_id}", response_model=TraceResponse)
def agent_trace(run_id: str) -> TraceResponse:
    trace = get_trace(run_id)
    if trace is None:
        raise HTTPException(status_code=404, detail="Trace not found.")
    return TraceResponse(**trace)
