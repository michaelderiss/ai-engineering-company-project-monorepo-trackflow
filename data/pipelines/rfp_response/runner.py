"""Background job for Part 2: draft and evaluate every section of a ticket.

Starts only from Part 1's routing handoff (``claim_for_drafting``). Progress
events are persisted as they happen so the UI shows live status. A crash
leaves the ticket in its Part 2 status with ``stage="failed"`` and the error.
"""

from __future__ import annotations

import logging
import os

from data.pipelines.rfp_intake.runner import process_ticket
from data.pipelines.rfp_response.graph import run_response
from services.api import rfp_store

logger = logging.getLogger("trackflow.rfp_response")


def auto_draft_enabled() -> bool:
    return os.getenv("RFP_AUTO_DRAFT", "on").strip().lower() != "off"


def process_drafting(ticket_id: str, *, redraft: bool = False) -> str | None:
    handoff = rfp_store.claim_for_drafting(ticket_id, redraft=redraft)
    if handoff is None:
        logger.info("RFP ticket %s is not ready for drafting", ticket_id)
        return None

    last = {"stage": "drafting"}

    def on_event(department_id: str, event: str, data: dict) -> None:
        last["stage"] = f"{department_id}: {event} #{data.get('iteration')}"
        rfp_store.record_section_event(ticket_id, department_id, event, data)

    try:
        state = run_response(handoff, on_event=on_event)
        rfp_store.save_response_complete(
            ticket_id, status=state["status"], approval_handoff=state["approval_handoff"]
        )
        logger.info(
            "RFP ticket %s drafting finished status=%s provisional=%s",
            ticket_id, state["status"], state["approval_handoff"]["provisional_sections"],
        )
        return state["status"]
    except Exception as exc:
        logger.exception("RFP ticket %s failed during %s", ticket_id, last["stage"])
        rfp_store.mark_failed(ticket_id, last["stage"], f"{type(exc).__name__}: {exc}")
        return None


def process_ticket_and_draft(ticket_id: str, *, override_classification: bool = False) -> str | None:
    """Part 1 intake, then Part 2 via the routing handoff when auto-drafting is on."""
    status = process_ticket(ticket_id, override_classification=override_classification)
    if status == "intake_complete" and auto_draft_enabled():
        return process_drafting(ticket_id)
    return status
