"""Orchestrator agent: decompose a valid RFP into per-department subtasks.

Each subtask carries the shared metadata plus only the document passages
relevant to that department. Departments outside the BRIEFING registry are
never created; unowned requirements are escalated to the Commercial Director.
"""

from __future__ import annotations

import re
from typing import Any

from data.pipelines.rfp_intake.departments import COMMERCIAL_DIRECTOR, DEPARTMENTS
from data.pipelines.rfp_intake.scope import SERVICE_PATTERNS
from data.pipelines.rfp_intake.text import normalize

SHARED_FIELDS = (
    "client_name", "client_country", "currency", "services_requested",
    "monthly_volume", "deadline", "budget_range",
)
MAX_EXTRACTS = 8

# Extra cues beyond the service keywords that matter to each department.
DEPARTMENT_CUES: dict[str, tuple[str, ...]] = {
    "warehouse": (
        r"\berp\b", r"\bapi\b", r"integra", r"onboarding", r"up and running", r"go[- ]live",
        r"\bcapacity\b", r"capacidad", r"ubicacion", r"zaragoza", r"los angeles",
    ),
    "lastmile": (
        r"across the us", r"nationwide", r"\bdestinations?\b", r"\bespana y portugal\b", r"\bsla\b",
        r"on[- ]time", r"plazo de entrega", r"orders a month|orders per month|orders/month",
    ),
    "reverse": (r"inspeccion", r"inspection", r"\bresale\b", r"return rate", r"tasa de devolucion"),
}


def segments(markdown: str) -> list[str]:
    """Paragraph-joined sentences (PDF text wraps lines mid-sentence)."""
    result: list[str] = []
    for paragraph in re.split(r"\n\s*\n", markdown):
        joined = " ".join(line.strip() for line in paragraph.splitlines() if line.strip())
        result.extend(part.strip() for part in re.split(r"(?<=[.!?])\s+(?=[A-Z¿¡-])", joined) if part.strip())
    return result


def department_extracts(markdown: str, department_id: str) -> list[str]:
    department = DEPARTMENTS[department_id]
    patterns = SERVICE_PATTERNS[department.service] + DEPARTMENT_CUES[department_id]
    picked: list[str] = []
    for segment in segments(markdown):
        if any(re.search(pattern, normalize(segment)) for pattern in patterns) and segment not in picked:
            picked.append(segment)
    return picked[:MAX_EXTRACTS]


def orchestrate(markdown: str, metadata: dict[str, Any]) -> dict[str, Any]:
    needed = [d for d in metadata.get("departments_needed") or [] if d in DEPARTMENTS]
    extra = metadata.get("extra") or {}
    shared = {field: metadata.get(field) for field in SHARED_FIELDS}
    shared.update({"deadline_kind": extra.get("deadline_kind"), "industry": extra.get("industry")})

    tasks = [
        {
            "department_id": department_id,
            "department_name": DEPARTMENTS[department_id].name,
            "owner": DEPARTMENTS[department_id].owner,
            "contributes": list(DEPARTMENTS[department_id].contributes),
            "shared_metadata": shared,
            "extracts": department_extracts(markdown, department_id),
        }
        for department_id in needed
    ]

    excluded = set(extra.get("services_excluded") or [])
    exclusion_evidence = extra.get("exclusion_evidence") or {}
    skipped = []
    for department in DEPARTMENTS.values():
        if department.department_id in needed:
            continue
        if department.service in excluded:
            evidence = (exclusion_evidence.get(department.service) or [""])[0]
            reason = f"Client explicitly excludes this service ('{evidence}')." if evidence else "Client excludes this service."
        else:
            reason = "Not requested in the RFP scope."
        skipped.append(
            {
                "department_id": department.department_id,
                "department_name": department.name,
                "owner": department.owner,
                "reason": reason,
            }
        )

    unassigned = [
        {
            "requirement": item["requirement"],
            "evidence": item.get("evidence", []),
            "escalate_to": COMMERCIAL_DIRECTOR["name"],
            "reason": "No TrackFlow department in the BRIEFING owns this; do not invent one.",
        }
        for item in extra.get("unsupported_requests") or []
    ]
    return {"tasks": tasks, "skipped_departments": skipped, "unassigned_requirements": unassigned}
