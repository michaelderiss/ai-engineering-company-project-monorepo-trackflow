"""Persistence for RFP intake tickets (PostgreSQL/Supabase via SQLModel).

Uses the shared ``services.api.inventory_database.engine`` (``DATABASE_URL``)
looked up at call time so tests can swap the engine.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Boolean, Integer, String, delete, inspect, text
from sqlmodel import Session, SQLModel, select

from services.api import inventory_database
from services.api.rfp_models import (
    RfpDepartmentSection,
    RfpMetadata,
    RfpSectionEvaluation,
    RfpTicket,
    utc_now,
)

RFP_TABLES = [
    RfpTicket.__table__,
    RfpMetadata.__table__,
    RfpDepartmentSection.__table__,
    RfpSectionEvaluation.__table__,
]
FAILED_STAGE = "failed"
# Stages where no background job is running for the ticket.
RESTING_STAGES = {FAILED_STAGE, "classified", "handoff_ready", "approval_handoff_ready"}
PART2_STATUSES = {"drafting", "under_evaluation", "needs_human_review"}
ACTIVE_SECTION_STATUSES = {"pending", "drafting", "revising"}

# Columns added after Part 1 shipped; create_all() does not alter existing tables.
_ADDED_COLUMNS = {
    "rfp_tickets": {
        "ready_for_approval": Boolean(),
        "approval_handoff": RfpTicket.__table__.c.approval_handoff.type,
    },
    "rfp_department_sections": {"section_status": String(24), "iterations": Integer()},
}
_COLUMN_DEFAULTS = {"ready_for_approval": "false", "section_status": "'pending'", "iterations": "0"}


def _engine():
    return inventory_database.engine


def _add_missing_columns() -> None:
    engine = _engine()
    inspector = inspect(engine)
    with engine.begin() as connection:
        for table, columns in _ADDED_COLUMNS.items():
            existing = {column["name"] for column in inspector.get_columns(table)}
            for name, column_type in columns.items():
                if name in existing:
                    continue
                ddl_type = column_type.compile(dialect=engine.dialect)
                default = f" DEFAULT {_COLUMN_DEFAULTS[name]}" if name in _COLUMN_DEFAULTS else ""
                connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl_type}{default}"))


def initialize_rfp_database() -> None:
    SQLModel.metadata.create_all(_engine(), tables=RFP_TABLES)
    _add_missing_columns()


def is_running(ticket: RfpTicket) -> bool:
    return ticket.stage not in RESTING_STAGES


def _fit(value: str, model: type, column: str) -> str:
    """Clamp text to the column length (PostgreSQL enforces VARCHAR(n); SQLite does not)."""
    length = model.__table__.c[column].type.length
    return value[:length] if length else value


def create_ticket(
    *, ticket_id: str, rfp_id: str, original_filename: str, raw_pdf_path: str, created_by: str | None
) -> RfpTicket:
    ticket = RfpTicket(
        ticket_id=ticket_id,
        rfp_id=rfp_id,
        status="analyzing",
        stage="queued",
        original_filename=original_filename,
        raw_pdf_path=raw_pdf_path,
        created_by=created_by,
    )
    with Session(_engine()) as session:
        session.add(ticket)
        session.commit()
        session.refresh(ticket)
        return ticket


def get_ticket(ticket_id: str) -> RfpTicket | None:
    with Session(_engine()) as session:
        return session.get(RfpTicket, ticket_id)


def list_tickets(limit: int = 50) -> list[dict[str, Any]]:
    with Session(_engine()) as session:
        tickets = session.exec(
            select(RfpTicket).order_by(RfpTicket.created_at.desc()).limit(limit)
        ).all()
        metadata = {
            row.ticket_id: row
            for row in session.exec(
                select(RfpMetadata).where(RfpMetadata.ticket_id.in_([t.ticket_id for t in tickets]))
            ).all()
        } if tickets else {}
        return [_ticket_summary(ticket, metadata.get(ticket.ticket_id)) for ticket in tickets]


def get_ticket_detail(ticket_id: str) -> dict[str, Any] | None:
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return None
        metadata = session.get(RfpMetadata, ticket_id)
        sections = session.exec(
            select(RfpDepartmentSection)
            .where(RfpDepartmentSection.ticket_id == ticket_id)
            .order_by(RfpDepartmentSection.id)
        ).all()
        detail = _ticket_summary(ticket, metadata)
        detail.update(
            {
                "classification": ticket.classification,
                "metadata": _metadata_dict(metadata),
                "sections": [_section_dict(section) for section in sections],
                "sales_summary": ticket.sales_summary,
                "handoff": ticket.handoff,
                "approval_handoff": ticket.approval_handoff,
                "section_history": section_history(ticket_id),
            }
        )
        return detail


def mark_stage(ticket_id: str, stage: str) -> None:
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return
        ticket.stage = _fit(stage, RfpTicket, "stage")
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.commit()


def start_attempt(ticket_id: str) -> RfpTicket | None:
    """Reset outputs and move the ticket back to ``analyzing`` for a (re)run."""
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return None
        _clear_outputs(session, ticket_id)
        ticket.status = "analyzing"
        ticket.stage = "queued"
        ticket.error = None
        ticket.attempts += 1
        ticket.classification = None
        ticket.sales_summary = None
        ticket.handoff = None
        ticket.ready_for_drafting = False
        ticket.ready_for_approval = False
        ticket.approval_handoff = None
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.commit()
        session.refresh(ticket)
        return ticket


def mark_failed(ticket_id: str, stage: str, error: str) -> None:
    """Keep the ticket truthful when the job crashes: still not complete, with the reason."""
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return
        ticket.stage = FAILED_STAGE
        ticket.error = f"Failed during {stage}: {error}"[:500]
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.commit()


def save_markdown(ticket_id: str, markdown: str) -> None:
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return
        ticket.markdown_content = markdown
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.commit()


def save_discarded(ticket_id: str, *, classification: dict[str, Any], readability: dict[str, Any]) -> None:
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return
        _clear_outputs(session, ticket_id)
        ticket.classification = classification
        ticket.status = "discarded"
        ticket.stage = "classified"
        ticket.ready_for_drafting = False
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.add(RfpMetadata(ticket_id=ticket_id, readability=readability))
        session.commit()


def save_intake_complete(
    ticket_id: str,
    *,
    classification: dict[str, Any],
    metadata: dict[str, Any],
    readability: dict[str, Any],
    department_results: list[dict[str, Any]],
    sales_summary: dict[str, Any],
    handoff: dict[str, Any],
) -> None:
    """Write all Part 1 outputs atomically, then flip status and the routing flag."""
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return
        _clear_outputs(session, ticket_id)
        session.add(
            RfpMetadata(
                ticket_id=ticket_id,
                client_name=metadata.get("client_name"),
                client_country=metadata.get("client_country"),
                currency=metadata.get("currency"),
                services_requested=list(metadata.get("services_requested") or []),
                monthly_volume=metadata.get("monthly_volume"),
                deadline=metadata.get("deadline"),
                budget_range=metadata.get("budget_range"),
                departments_needed=list(metadata.get("departments_needed") or []),
                readability=readability,
                extra=dict(metadata.get("extra") or {}),
            )
        )
        for result in department_results:
            session.add(
                RfpDepartmentSection(
                    ticket_id=ticket_id,
                    department_id=result["department_id"],
                    department_name=result["department_name"],
                    owner=result["owner"],
                    key_aspects=list(result.get("key_aspects") or []),
                    open_questions=list(result.get("open_questions") or []),
                    facts=dict(result.get("facts") or {}),
                    source_extracts=list(result.get("source_extracts") or []),
                    worker_method=result.get("method", "rules"),
                )
            )
        ticket.classification = classification
        ticket.sales_summary = sales_summary
        ticket.handoff = handoff
        ticket.ready_for_drafting = True
        ticket.status = "intake_complete"
        ticket.stage = "handoff_ready"
        ticket.error = None
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.commit()


def tickets_ready_for_drafting() -> list[str]:
    """Part 2 queue: intake-complete tickets whose handoff has not been picked up."""
    with Session(_engine()) as session:
        return list(
            session.exec(
                select(RfpTicket.ticket_id).where(
                    RfpTicket.status == "intake_complete", RfpTicket.ready_for_drafting.is_(True)
                )
            ).all()
        )


def claim_for_drafting(ticket_id: str, *, redraft: bool = False) -> dict[str, Any] | None:
    """Atomically take a ticket off the Part 1 queue and return its handoff payload.

    Normal entry: ``intake_complete`` + ``ready_for_drafting``. ``redraft`` also
    allows re-running Part 2 on a resting Part 2 ticket (failed job, or a new
    attempt after needs_human_review). Returns ``None`` when not claimable.
    """
    with Session(_engine()) as session:
        ticket = session.exec(
            select(RfpTicket).where(RfpTicket.ticket_id == ticket_id).with_for_update()
        ).first()
        if ticket is None or not ticket.handoff:
            return None
        queued = ticket.status == "intake_complete" and ticket.ready_for_drafting
        rerun = redraft and not is_running(ticket) and ticket.status in PART2_STATUSES | {"intake_complete"}
        if not (queued or rerun):
            return None
        session.exec(delete(RfpSectionEvaluation).where(RfpSectionEvaluation.ticket_id == ticket_id))
        for section in session.exec(
            select(RfpDepartmentSection).where(RfpDepartmentSection.ticket_id == ticket_id)
        ).all():
            section.section_status = "pending"
            section.iterations = 0
            section.draft_content = None
            section.evaluation_results = None
            session.add(section)
        ticket.status = "drafting"
        ticket.stage = "drafting"
        ticket.error = None
        ticket.ready_for_drafting = False
        ticket.ready_for_approval = False
        ticket.approval_handoff = None
        ticket.updated_at = utc_now()
        session.add(ticket)
        handoff = dict(ticket.handoff)
        session.commit()
        return handoff


def record_section_event(ticket_id: str, department_id: str, event: str, data: dict[str, Any]) -> None:
    """Persist one generator/evaluator step and derive the ticket's live status."""
    with Session(_engine()) as session:
        section = session.exec(
            select(RfpDepartmentSection).where(
                RfpDepartmentSection.ticket_id == ticket_id,
                RfpDepartmentSection.department_id == department_id,
            )
        ).first()
        ticket = session.get(RfpTicket, ticket_id)
        if section is None or ticket is None:
            return
        iteration = data.get("iteration", section.iterations)
        if event == "drafting":
            section.section_status = "drafting"
            section.iterations = iteration
        elif event == "under_evaluation":
            section.section_status = "under_evaluation"
            section.draft_content = data["draft"]
        elif event == "evaluated":
            section.section_status = data["section_status"]
            section.draft_content = data["draft"]
            section.evaluation_results = data["evaluation"]
            session.add(
                RfpSectionEvaluation(
                    ticket_id=ticket_id,
                    department_id=department_id,
                    iteration=iteration,
                    generator_method=_fit(data.get("generator_method", "template"), RfpSectionEvaluation, "generator_method"),
                    draft_content=data["draft"],
                    evaluation_result=data["evaluation"],
                    overall_pass=bool(data["evaluation"].get("overall_pass")),
                )
            )
        session.add(section)
        session.flush()
        statuses = [
            row.section_status
            for row in session.exec(
                select(RfpDepartmentSection).where(RfpDepartmentSection.ticket_id == ticket_id)
            ).all()
        ]
        ticket.status = "drafting" if any(s in ACTIVE_SECTION_STATUSES for s in statuses) else "under_evaluation"
        ticket.stage = _fit(f"{department_id}: {section.section_status} #{iteration}", RfpTicket, "stage")
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.commit()


def save_response_complete(ticket_id: str, *, status: str, approval_handoff: dict[str, Any]) -> None:
    """Final Part 2 state: needs_human_review if any section exhausted the limit, else under_evaluation."""
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return
        ticket.status = status
        ticket.stage = "approval_handoff_ready"
        ticket.approval_handoff = approval_handoff
        ticket.ready_for_approval = True
        ticket.error = None
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.commit()


def tickets_ready_for_approval() -> list[str]:
    """Part 3 queue: every section has a final draft + EvaluationResult (passed or provisional)."""
    with Session(_engine()) as session:
        return list(
            session.exec(select(RfpTicket.ticket_id).where(RfpTicket.ready_for_approval.is_(True))).all()
        )


def section_history(ticket_id: str) -> dict[str, list[dict[str, Any]]]:
    with Session(_engine()) as session:
        rows = session.exec(
            select(RfpSectionEvaluation)
            .where(RfpSectionEvaluation.ticket_id == ticket_id)
            .order_by(RfpSectionEvaluation.department_id, RfpSectionEvaluation.iteration)
        ).all()
        history: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            history.setdefault(row.department_id, []).append(
                {
                    "iteration": row.iteration,
                    "generator_method": row.generator_method,
                    "overall_pass": row.overall_pass,
                    "feedback_for_generator": row.evaluation_result.get("feedback_for_generator", ""),
                    "draft_content": row.draft_content,
                    "created_at": _iso(row.created_at),
                }
            )
        return history


def recover_interrupted(max_age_minutes: int = 10) -> int:
    """Mark ``analyzing`` tickets whose background job died with the process as failed."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=max_age_minutes)
    recovered = 0
    with Session(_engine()) as session:
        for ticket in session.exec(
            select(RfpTicket).where(
                RfpTicket.status.in_(["analyzing", *PART2_STATUSES]), RfpTicket.stage.notin_(RESTING_STAGES)
            )
        ).all():
            updated = ticket.updated_at
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if updated < cutoff:
                ticket.error = f"Background job stopped during {ticket.stage} (API restarted). Retry the ticket."
                ticket.stage = FAILED_STAGE
                ticket.updated_at = utc_now()
                session.add(ticket)
                recovered += 1
        session.commit()
    return recovered


def _clear_outputs(session: Session, ticket_id: str) -> None:
    session.exec(delete(RfpSectionEvaluation).where(RfpSectionEvaluation.ticket_id == ticket_id))
    session.exec(delete(RfpDepartmentSection).where(RfpDepartmentSection.ticket_id == ticket_id))
    session.exec(delete(RfpMetadata).where(RfpMetadata.ticket_id == ticket_id))


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _ticket_summary(ticket: RfpTicket, metadata: RfpMetadata | None) -> dict[str, Any]:
    return {
        "ticket_id": ticket.ticket_id,
        "rfp_id": ticket.rfp_id,
        "status": ticket.status,
        "stage": ticket.stage,
        "error": ticket.error,
        "attempts": ticket.attempts,
        "original_filename": ticket.original_filename,
        "raw_pdf_path": ticket.raw_pdf_path,
        "ready_for_drafting": ticket.ready_for_drafting,
        "ready_for_approval": ticket.ready_for_approval,
        "running": is_running(ticket),
        "client_name": metadata.client_name if metadata else None,
        "client_country": metadata.client_country if metadata else None,
        "departments_needed": list(metadata.departments_needed) if metadata else [],
        "created_at": _iso(ticket.created_at),
        "updated_at": _iso(ticket.updated_at),
    }


def _metadata_dict(metadata: RfpMetadata | None) -> dict[str, Any] | None:
    if metadata is None:
        return None
    return {
        "client_name": metadata.client_name,
        "client_country": metadata.client_country,
        "currency": metadata.currency,
        "services_requested": metadata.services_requested,
        "monthly_volume": metadata.monthly_volume,
        "deadline": metadata.deadline,
        "budget_range": metadata.budget_range,
        "departments_needed": metadata.departments_needed,
        "readability": metadata.readability,
        "extra": metadata.extra,
    }


def _section_dict(section: RfpDepartmentSection) -> dict[str, Any]:
    return {
        "department_id": section.department_id,
        "department_name": section.department_name,
        "owner": section.owner,
        "key_aspects": section.key_aspects,
        "open_questions": section.open_questions,
        "facts": section.facts,
        "source_extracts": section.source_extracts,
        "worker_method": section.worker_method,
        "section_status": section.section_status,
        "iterations": section.iterations,
        "draft_content": section.draft_content,
        "evaluation_results": section.evaluation_results,
        "approval_status": section.approval_status,
        "approver": section.approver,
        "approved_at": _iso(section.approved_at),
    }


# ---- Part 3: Approval store methods --------------------------------------------

def save_approval_state(
    ticket_id: str,
    *,
    status: str,
    sections: list[dict[str, Any]],
    section_approvals: dict[str, str],
    arbitrations: list[dict[str, Any]],
) -> None:
    """Persist the current approval state for a ticket."""
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return
        ticket.status = _fit(status, RfpTicket, "status")
        ticket.approval_handoff = dict(ticket.approval_handoff or {})
        ticket.approval_handoff["arbitrations"] = arbitrations
        ticket.updated_at = utc_now()
        session.add(ticket)

        # Update each department section's approval fields
        for sec in sections:
            dept_id = sec["department_id"]
            approval = section_approvals.get(dept_id, sec.get("approval_status"))
            if not approval:
                continue
            section_row = session.exec(
                select(RfpDepartmentSection).where(
                    RfpDepartmentSection.ticket_id == ticket_id,
                    RfpDepartmentSection.department_id == dept_id,
                )
            ).first()
            if section_row is None:
                continue
            if approval in ("approved", "rejected") and section_row.approval_status != approval:
                section_row.approval_status = approval
                section_row.approver = sec.get("approver") or sec.get("owner")
                if approval == "approved":
                    section_row.approved_at = utc_now()
                session.add(section_row)

        session.commit()


def save_final_document(ticket_id: str, doc_content: str) -> None:
    """Store the final consolidated RFP response document on the ticket."""
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return
        ticket.approval_handoff = dict(ticket.approval_handoff or {})
        ticket.approval_handoff["final_document"] = doc_content
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.commit()


def get_final_document(ticket_id: str) -> str | None:
    """Retrieve the final document text, or None if not yet generated."""
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return None
        if not ticket.approval_handoff:
            return None
        return (ticket.approval_handoff or {}).get("final_document")


def mark_done(ticket_id: str) -> None:
    """Set the ticket status to ``done``."""
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return
        ticket.status = "done"
        ticket.stage = "done"
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.commit()


def mark_approval_stage(ticket_id: str, status: str, section_approvals: dict[str, str]) -> None:
    """Update the ticket's stage based on the current approval status."""
    with Session(_engine()) as session:
        ticket = session.get(RfpTicket, ticket_id)
        if ticket is None:
            return
        ticket.status = _fit(status, RfpTicket, "status")
        if status == "waiting_for_approval":
            pending = [d for d, a in section_approvals.items() if a != "approved"]
            ticket.stage = _fit(f"approval:waiting:{','.join(pending)}" if pending else "approval:waiting", RfpTicket, "stage")
        elif status == "arbitration_loop":
            ticket.stage = "approval:arbitration"
        elif status == "done":
            ticket.stage = "done"
        ticket.updated_at = utc_now()
        session.add(ticket)
        session.commit()
