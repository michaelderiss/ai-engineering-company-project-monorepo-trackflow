"""SQLModel tables for the RFP intake workflow (Milestone 9).

Stored on the same engine/database as inventory (``DATABASE_URL`` — Supabase
PostgreSQL in deployed environments). Part 1 fills Ticket, RFP metadata and
``DepartmentSection.key_aspects``; Part 2 fills drafts, EvaluationResults
(latest on the section, every iteration in ``rfp_section_evaluations``) and
the approval handoff. Approval columns are for Part 3.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, CheckConstraint, Column, Text, UniqueConstraint
from sqlmodel import Field, SQLModel

TICKET_STATUSES = (
    "analyzing",
    "discarded",
    "intake_complete",
    "drafting",
    "under_evaluation",
    "needs_human_review",
    "waiting_for_approval",
    "done",
)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class RfpTicket(SQLModel, table=True):
    __tablename__ = "rfp_tickets"
    __table_args__ = (
        CheckConstraint(
            "status IN (" + ", ".join(f"'{status}'" for status in TICKET_STATUSES) + ")",
            name="ck_rfp_tickets_status",
        ),
    )

    ticket_id: str = Field(primary_key=True, max_length=32)
    rfp_id: str = Field(max_length=40, index=True)
    status: str = Field(default="analyzing", max_length=32, index=True)
    # Pipeline step currently running, or "failed" when the job crashed.
    stage: str = Field(default="queued", max_length=40)
    error: str | None = Field(default=None, max_length=500)
    attempts: int = Field(default=0, ge=0)
    original_filename: str = Field(max_length=255)
    raw_pdf_path: str = Field(max_length=500)
    markdown_content: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    classification: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    sales_summary: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # Routing handoff to Part 2 (queue flag + contract payload).
    ready_for_drafting: bool = Field(default=False, index=True)
    handoff: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # Part 2 → Part 3 handoff (drafts + EvaluationResults) and its queue flag.
    ready_for_approval: bool = Field(default=False, index=True)
    approval_handoff: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    created_by: str | None = Field(default=None, max_length=100)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class RfpMetadata(SQLModel, table=True):
    __tablename__ = "rfp_metadata"

    ticket_id: str = Field(primary_key=True, foreign_key="rfp_tickets.ticket_id", max_length=32)
    client_name: str | None = Field(default=None, max_length=200)
    client_country: str | None = Field(default=None, max_length=2)
    currency: str | None = Field(default=None, max_length=3)
    services_requested: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    monthly_volume: int | None = Field(default=None, ge=0)
    deadline: str | None = Field(default=None, max_length=120)
    budget_range: str | None = Field(default=None, max_length=120)
    departments_needed: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    readability: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    # Contact, client reference, industry, deadline kind, unassigned requirements.
    extra: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_at: datetime = Field(default_factory=utc_now)


class RfpDepartmentSection(SQLModel, table=True):
    __tablename__ = "rfp_department_sections"
    __table_args__ = (
        UniqueConstraint("ticket_id", "department_id", name="uq_rfp_section_department"),
        CheckConstraint(
            "department_id IN ('warehouse', 'lastmile', 'reverse')",
            name="ck_rfp_section_department",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    ticket_id: str = Field(foreign_key="rfp_tickets.ticket_id", max_length=32, index=True)
    department_id: str = Field(max_length=16)
    department_name: str = Field(max_length=80)
    owner: str = Field(max_length=80)
    key_aspects: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    open_questions: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    facts: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    source_extracts: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    worker_method: str = Field(default="rules", max_length=16)
    # Part 2: pending → drafting → under_evaluation → (revising →) passed | needs_human_review.
    section_status: str = Field(default="pending", max_length=24)
    iterations: int = Field(default=0, ge=0)
    # Parts 2 and 3.
    draft_content: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    evaluation_results: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    approval_status: str = Field(default="pending", max_length=24)
    approver: str | None = Field(default=None, max_length=80)
    approved_at: datetime | None = None


class RfpSectionEvaluation(SQLModel, table=True):
    """One row per generator-evaluator iteration: the draft and its EvaluationResult."""

    __tablename__ = "rfp_section_evaluations"

    id: int | None = Field(default=None, primary_key=True)
    ticket_id: str = Field(foreign_key="rfp_tickets.ticket_id", max_length=32, index=True)
    department_id: str = Field(max_length=16)
    iteration: int = Field(ge=1)
    generator_method: str = Field(default="template", max_length=16)
    draft_content: str = Field(sa_column=Column(Text, nullable=False))
    evaluation_result: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    overall_pass: bool = False
    created_at: datetime = Field(default_factory=utc_now)
