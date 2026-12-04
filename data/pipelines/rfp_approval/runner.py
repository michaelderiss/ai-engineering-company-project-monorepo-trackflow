"""Background job for Part 3: RFP approval workflow.

Starts from Part 2's approval handoff (ready_for_approval flag). Manages the
checkpointer lifecycle, interrupt handling, and state persistence for the
approval graph.

The runner itself does *not* block on human approval — it starts the graph,
which raises an Interrupt, and returns. Later, ``submit_approval`` API calls
resume the graph from the checkpoint.
"""

from __future__ import annotations

import logging

from data.pipelines.rfp_approval.graph import (
    get_approval_state,
    run_approval,
    submit_approval,
)
from services.api import rfp_store

logger = logging.getLogger("trackflow.rfp_approval")


def start_approval(ticket_id: str) -> str | None:
    """Start the approval workflow for a ticket that is ready.

    Returns the status after the initial run (will usually be ``waiting_for_approval``).
    """
    ticket = rfp_store.get_ticket(ticket_id)
    if ticket is None:
        logger.warning("Ticket %s not found", ticket_id)
        return None

    if not ticket.ready_for_approval or not ticket.approval_handoff:
        logger.info("Ticket %s is not ready for approval", ticket_id)
        return None

    try:
        rfp_store.mark_stage(ticket_id, "approval:starting")
        state = run_approval(ticket_id, ticket.approval_handoff)
        # Persist the initial state info
        rfp_store.save_approval_state(
            ticket_id,
            status=state.get("status", "waiting_for_approval"),
            sections=state.get("sections", []),
            section_approvals={},
            arbitrations=state.get("arbitrations", []),
        )
        logger.info(
            "Approval started for ticket %s — status=%s",
            ticket_id, state.get("status"),
        )
        return state.get("status")
    except Exception as exc:
        logger.exception("Approval workflow failed to start for ticket %s", ticket_id)
        rfp_store.mark_failed(ticket_id, "approval:start", f"{type(exc).__name__}: {exc}")
        return None


def process_approval_submission(
    ticket_id: str,
    department_id: str,
    approval_status: str,
) -> dict[str, object] | None:
    """Process a human approval/rejection submission and resume the graph.

    Returns the updated ticket detail or None if the ticket can't be found
    or isn't in the approval state.
    """
    ticket = rfp_store.get_ticket(ticket_id)
    if ticket is None:
        logger.warning("Ticket %s not found for approval submission", ticket_id)
        return None

    if ticket.status != "waiting_for_approval":
        logger.info(
            "Ticket %s is not waiting_for_approval (status=%s) — cannot submit approval",
            ticket_id, ticket.status,
        )
        return None

    try:
        rfp_store.mark_stage(ticket_id, f"approval:{department_id}:{approval_status}")
        state = submit_approval(ticket_id, department_id, approval_status)
        status = state.get("status", "waiting_for_approval")

        # Save the approval in the store
        sections = state.get("sections", [])
        section_approvals = {}
        for s in sections:
            if s.get("approval_status"):
                section_approvals[s["department_id"]] = s["approval_status"]

        rfp_store.save_approval_state(
            ticket_id,
            status=status,
            sections=sections,
            section_approvals=section_approvals,
            arbitrations=state.get("arbitrations", []),
        )

        if status == "done":
            doc_content = state.get("doc_content")
            rfp_store.save_final_document(ticket_id, doc_content or "")
            rfp_store.mark_done(ticket_id)
            logger.info("Ticket %s completed — all sections approved, final document generated.", ticket_id)
        else:
            # Update the ticket status to reflect current state
            rfp_store.mark_approval_stage(ticket_id, status, section_approvals)
            logger.info(
                "Approval submitted for ticket %s dept=%s decision=%s → status=%s",
                ticket_id, department_id, approval_status, status,
            )

        return rfp_store.get_ticket_detail(ticket_id)
    except Exception as exc:
        logger.exception("Approval submission failed for ticket %s", ticket_id)
        rfp_store.mark_failed(ticket_id, "approval:submit", f"{type(exc).__name__}: {exc}")
        return None


def recover_approval_states(max_age_minutes: int = 10) -> int:
    """Mark approval-state tickets that had their background job die as failed.

    Returns the count of tickets recovered.
    """
    from datetime import datetime, timedelta, timezone

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
    recovered = 0
    ticket_ids = rfp_store.tickets_ready_for_approval()

    for tid in ticket_ids:
        state = get_approval_state(tid)
        if state is None:
            continue
        # Check if the graph has interrupts that are stale (no progress)
        status = state.get("status")
        if status in ("waiting_for_approval", "arbitration_loop"):
            ticket = rfp_store.get_ticket(tid)
            if ticket and ticket.updated_at:
                updated = ticket.updated_at
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if updated < cutoff:
                    rfp_store.mark_failed(tid, "approval:stale", "Approval process timed out — no human response.")
                    recovered += 1
    return recovered