"""Background job: run the intake graph for one ticket and persist the outcome.

Called by the API (FastAPI BackgroundTasks) and by ``scripts/rfp_intake.py``.
Each ticket runs in isolation, so one failure or rejection never affects
other tickets. On a crash the ticket stays ``analyzing`` with
``stage="failed"`` and the error, so the UI never shows a false completion.
"""

from __future__ import annotations

import logging
from pathlib import Path

from data.pipelines.rfp_intake.graph import run_intake
from services.api import rfp_store

logger = logging.getLogger("trackflow.rfp_intake")
ROOT = Path(__file__).resolve().parents[3]


def resolve_pdf_path(raw_pdf_path: str) -> Path:
    path = Path(raw_pdf_path)
    return path if path.is_absolute() else ROOT / path


def process_ticket(ticket_id: str, *, override_classification: bool = False) -> str | None:
    ticket = rfp_store.get_ticket(ticket_id)
    if ticket is None:
        logger.warning("RFP ticket %s not found", ticket_id)
        return None

    current = {"stage": "queued"}

    def on_stage(stage: str) -> None:
        current["stage"] = stage
        rfp_store.mark_stage(ticket_id, stage)

    try:
        state = run_intake(
            pdf_path=str(resolve_pdf_path(ticket.raw_pdf_path)),
            markdown=ticket.markdown_content,
            ticket_id=ticket.ticket_id,
            rfp_id=ticket.rfp_id,
            override_classification=override_classification,
            on_stage=on_stage,
        )
        if not ticket.markdown_content:
            rfp_store.save_markdown(ticket_id, state["markdown"])
        if state.get("status") == "discarded":
            rfp_store.save_discarded(
                ticket_id, classification=state["classification"], readability=state.get("readability") or {}
            )
        else:
            rfp_store.save_intake_complete(
                ticket_id,
                classification=state["classification"],
                metadata=state["metadata"],
                readability=state.get("readability") or {},
                department_results=state.get("department_results") or [],
                sales_summary=state["sales_summary"],
                handoff=state["handoff"],
            )
        logger.info("RFP ticket %s finished status=%s trace=%s", ticket_id, state.get("status"), state.get("trace"))
        return state.get("status")
    except Exception as exc:
        logger.exception("RFP ticket %s failed during %s", ticket_id, current["stage"])
        rfp_store.mark_failed(ticket_id, current["stage"], f"{type(exc).__name__}: {exc}")
        return None
