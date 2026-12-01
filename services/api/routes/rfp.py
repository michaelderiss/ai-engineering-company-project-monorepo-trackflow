"""RFP intake & response routes (Milestone 9 Parts 1–2) on the existing TrackFlow API.

Routers only trigger and query: the agent graphs live in
``data/pipelines/rfp_intake`` (Part 1) and ``data/pipelines/rfp_response``
(Part 2). Upload stores the PDF under ``data/raw/``, creates an ``analyzing``
ticket, returns 202 immediately and runs intake — then, through the Part 1
routing handoff, drafting/evaluation — as a background task; the UI polls
``GET /api/rfp/tickets/{id}``.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel

from data.pipelines.rfp_response.runner import process_drafting, process_ticket_and_draft
from services.api import rfp_store
from services.api.auth import get_current_user
from services.api.models import Role, User

router = APIRouter(prefix="/api/rfp", tags=["rfp-intake"])

ROOT = Path(__file__).resolve().parents[3]
MAX_PDF_BYTES = 15 * 1024 * 1024


def rfp_raw_dir() -> Path:
    return Path(os.getenv("RFP_RAW_DIR", str(ROOT / "data" / "raw" / "rfp_intake")))


def _stored_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path.resolve())


class ReprocessRequest(BaseModel):
    override_classification: bool = False


@router.post("/tickets", status_code=202)
async def upload_rfp(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
) -> dict:
    filename = file.filename or "rfp.pdf"
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are accepted.")
    content = await file.read(MAX_PDF_BYTES + 1)
    if len(content) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail="The PDF is larger than 15 MB.")
    if not content.startswith(b"%PDF-"):
        raise HTTPException(status_code=400, detail="The file is not a valid PDF.")

    ticket_id = uuid4().hex
    rfp_id = f"RFP-{datetime.now(timezone.utc):%Y%m%d}-{ticket_id[:6].upper()}"
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(filename).name)[:80]
    raw_dir = rfp_raw_dir()
    raw_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = raw_dir / f"{ticket_id}__{safe_name}"
    pdf_path.write_bytes(content)

    rfp_store.create_ticket(
        ticket_id=ticket_id,
        rfp_id=rfp_id,
        original_filename=filename[:255],
        raw_pdf_path=_stored_path(pdf_path),
        created_by=str(current_user.id),
    )
    rfp_store.start_attempt(ticket_id)
    background_tasks.add_task(process_ticket_and_draft, ticket_id)
    return {
        "ticket_id": ticket_id,
        "rfp_id": rfp_id,
        "status": "analyzing",
        "poll_url": f"/api/rfp/tickets/{ticket_id}",
    }


@router.get("/tickets")
def list_rfp_tickets(current_user: User = Depends(get_current_user)) -> list[dict]:
    return rfp_store.list_tickets()


@router.get("/tickets/{ticket_id}")
def get_rfp_ticket(ticket_id: str, current_user: User = Depends(get_current_user)) -> dict:
    detail = rfp_store.get_ticket_detail(ticket_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="RFP ticket not found.")
    return detail


@router.get("/tickets/{ticket_id}/handoff")
def get_rfp_handoff(ticket_id: str, current_user: User = Depends(get_current_user)) -> dict:
    ticket = rfp_store.get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="RFP ticket not found.")
    if ticket.status in {"analyzing", "discarded"} or not ticket.handoff:
        raise HTTPException(status_code=409, detail=f"Handoff not available while the ticket is {ticket.status}.")
    return ticket.handoff


@router.post("/tickets/{ticket_id}/reprocess", status_code=202)
def reprocess_rfp_ticket(
    ticket_id: str,
    background_tasks: BackgroundTasks,
    payload: ReprocessRequest | None = None,
    current_user: User = Depends(get_current_user),
) -> dict:
    override = bool(payload and payload.override_classification)
    if override and current_user.role not in {Role.ADMIN, Role.MANAGER}:
        raise HTTPException(status_code=403, detail="Only managers can override the RFP classifier.")
    ticket = rfp_store.get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="RFP ticket not found.")
    if rfp_store.is_running(ticket):
        raise HTTPException(status_code=409, detail="This ticket is already being processed.")
    if ticket.status not in {"analyzing", "discarded", "intake_complete", *rfp_store.PART2_STATUSES}:
        raise HTTPException(status_code=409, detail="Only Part 1/Part 2 tickets can be reprocessed.")
    rfp_store.start_attempt(ticket_id)
    background_tasks.add_task(process_ticket_and_draft, ticket_id, override_classification=override)
    return {"ticket_id": ticket_id, "status": "analyzing", "override_classification": override}


@router.post("/tickets/{ticket_id}/draft", status_code=202)
def draft_rfp_ticket(
    ticket_id: str,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
) -> dict:
    """Start Part 2 from the Part 1 routing handoff (or redraft a resting Part 2 ticket)."""
    ticket = rfp_store.get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="RFP ticket not found.")
    queued = ticket.status == "intake_complete" and ticket.ready_for_drafting
    redraft = ticket.status in rfp_store.PART2_STATUSES | {"intake_complete"} and not rfp_store.is_running(ticket)
    if not ticket.handoff or not (queued or redraft):
        raise HTTPException(
            status_code=409, detail=f"Drafting needs a completed intake handoff (ticket is {ticket.status})."
        )
    background_tasks.add_task(process_drafting, ticket_id, redraft=not queued)
    return {"ticket_id": ticket_id, "status": "drafting", "redraft": not queued}


@router.get("/tickets/{ticket_id}/approval-handoff")
def get_rfp_approval_handoff(ticket_id: str, current_user: User = Depends(get_current_user)) -> dict:
    ticket = rfp_store.get_ticket(ticket_id)
    if ticket is None:
        raise HTTPException(status_code=404, detail="RFP ticket not found.")
    if not ticket.ready_for_approval or not ticket.approval_handoff:
        raise HTTPException(status_code=409, detail=f"Approval handoff not available while the ticket is {ticket.status}.")
    return ticket.approval_handoff
