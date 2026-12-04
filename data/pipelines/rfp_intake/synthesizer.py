"""Synthesizer agent: consolidate worker outputs into a Sales-facing summary.

Also builds the Part 2 handoff contract. Contradictory facts between workers
are surfaced as conflicts for the Commercial Director — never silently resolved.
"""

from __future__ import annotations

from typing import Any

from data.pipelines.rfp_intake.departments import COMMERCIAL_DIRECTOR, COUNTRY_NAMES, DEPARTMENTS

HANDOFF_CONTRACT = "trackflow.rfp_intake.handoff/v1"
SERVICE_LABELS = {
    "warehousing": "warehousing",
    "last_mile": "last mile",
    "reverse_logistics": "returns (reverse logistics)",
}


def detect_conflicts(metadata: dict[str, Any], results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Same fact reported with different values by two workers (or vs. shared metadata)."""
    observed: dict[str, dict[str, Any]] = {}
    if metadata.get("monthly_volume") is not None:
        observed.setdefault("monthly_volume", {})["metadata"] = metadata["monthly_volume"]
    for result in results:
        for key, value in (result.get("facts") or {}).items():
            if key in {"site_source"} or value is None:
                continue
            observed.setdefault(key, {})[result["department_id"]] = value
    conflicts = []
    for key, by_source in observed.items():
        values = {repr(value) for value in by_source.values()}
        if len(by_source) > 1 and len(values) > 1:
            conflicts.append(
                {
                    "fact": key,
                    "values": by_source,
                    "resolution": f"Unresolved — escalate to {COMMERCIAL_DIRECTOR['name']} "
                    f"({COMMERCIAL_DIRECTOR['role']}); confirm with the client.",
                }
            )
    return conflicts


def synthesize(
    *,
    ticket_id: str,
    rfp_id: str,
    metadata: dict[str, Any],
    readability: dict[str, Any],
    results: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    unassigned: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    order = list(DEPARTMENTS)
    results = sorted(results, key=lambda item: order.index(item["department_id"]))
    extra = metadata.get("extra") or {}
    country = metadata.get("client_country")
    services = ", ".join(SERVICE_LABELS.get(s, s) for s in metadata.get("services_requested") or []) or "no detectable services"
    involved = ", ".join(f"{r['department_name']} ({r['owner']})" for r in results) or "none"
    headline = (
        f"{metadata.get('client_name') or 'Unknown client'} "
        f"({COUNTRY_NAMES.get(country, 'country not identified')}, {metadata.get('currency') or 'currency TBD'}) "
        f"requests {services}. Ask: {involved}."
    )
    conflicts = detect_conflicts(metadata, results)
    client_questions: list[str] = []
    for result in results:
        for question in result["open_questions"]:
            if question not in client_questions:
                client_questions.append(question)
    if not country:
        client_questions.insert(0, "Client country (US or Spain) not identified — required to fix the pricing currency.")

    summary = {
        "headline": headline,
        "client": {
            "name": metadata.get("client_name"),
            "country": country,
            "currency": metadata.get("currency"),
            "industry": extra.get("industry"),
            "contact": extra.get("contact"),
            "client_reference": extra.get("client_reference"),
        },
        "deadline": {"value": metadata.get("deadline"), "kind": extra.get("deadline_kind")},
        "who_to_ask": [
            {
                "department_id": r["department_id"],
                "department_name": r["department_name"],
                "owner": r["owner"],
                "ask": r["key_aspects"],
                "open_questions": r["open_questions"],
            }
            for r in results
        ],
        "not_involved": skipped,
        "unassigned_requirements": unassigned,
        "conflicts": conflicts,
        "open_questions_for_client": client_questions,
        "processing_cost": {
            "estimated_tokens": readability.get("estimated_tokens"),
            "tier": readability.get("processing_cost_tier"),
        },
        "accountable": COMMERCIAL_DIRECTOR,
    }
    handoff = {
        "contract": HANDOFF_CONTRACT,
        "ticket_id": ticket_id,
        "rfp_id": rfp_id,
        "status": "intake_complete",
        "next_stage": "drafting",
        "client": summary["client"],
        "currency": metadata.get("currency"),
        "deadline": summary["deadline"],
        "monthly_volume": metadata.get("monthly_volume"),
        "departments": [
            {
                "department_id": r["department_id"],
                "owner": r["owner"],
                "key_aspects": r["key_aspects"],
                "open_questions": r["open_questions"],
                "facts": r["facts"],
                "source_extracts": r["source_extracts"],
            }
            for r in results
        ],
        "skipped_departments": [s["department_id"] for s in skipped],
        "unassigned_requirements": unassigned,
        "conflicts": conflicts,
    }
    return summary, handoff
