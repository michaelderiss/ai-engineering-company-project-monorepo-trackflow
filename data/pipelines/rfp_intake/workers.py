"""Department worker agents: warehouse, lastmile, reverse.

Each worker sees only its orchestrator subtask (shared metadata + relevant
extracts) and returns ``key_aspects`` (what Sales must ask the owner),
``open_questions`` (figures the RFP does not give) and structured ``facts``.
Workers never invent volumes, SKU/pallet counts or prices: any LLM-proposed
aspect citing a number absent from the subtask is dropped.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from data.pipelines.rfp_intake.departments import (
    COUNTRY_NAMES,
    COUNTRY_WAREHOUSE,
    DEPARTMENTS,
    MIN_RETURNS_TURNAROUND_HOURS,
)
from data.pipelines.rfp_intake.llm import complete_json
from data.pipelines.rfp_intake.text import NUMBER, normalize, numbers_in, parse_number


def _context(task: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
    shared = task.get("shared_metadata") or {}
    joined = " ".join(task.get("extracts") or [])
    currency = shared.get("currency") or "the client's currency (country not identified)"
    return shared, normalize(joined), currency


def _site(norm: str, country: str | None) -> tuple[str | None, str | None]:
    if "zaragoza" in norm:
        return "Zaragoza (ZGZ)", "rfp"
    if "los angeles" in norm:
        return "Los Angeles (LA)", "rfp"
    if country in COUNTRY_WAREHOUSE:
        return COUNTRY_WAREHOUSE[country], "client_country"
    return None, None


def _deadline_clause(shared: dict[str, Any]) -> str:
    deadline = shared.get("deadline")
    if not deadline:
        return ""
    if shared.get("deadline_kind") == "go_live_target":
        return f" — client wants to be operating by {deadline}"
    return f" — proposal due {deadline}"


def _volume(shared: dict[str, Any]) -> int | None:
    value = shared.get("monthly_volume")
    return value if isinstance(value, int) else None


def warehouse_rules(task: dict[str, Any]) -> dict[str, Any]:
    shared, norm, currency = _context(task)
    volume = _volume(shared)
    site, site_source = _site(norm, shared.get("client_country"))
    site_text = site or "the TrackFlow site closest to the client (location not stated)"
    sku = re.search(rf"({NUMBER})\s*skus?\b", norm)
    pallets = re.search(rf"({NUMBER})\s*(?:pallets?|palets?)\b", norm)
    integration = re.search(r"\berp\b|\bapi\b|integra|shopify|woocommerce", norm)

    facts: dict[str, Any] = {"site": site, "site_source": site_source}
    if sku:
        facts["sku_count"] = parse_number(sku.group(1))
    if pallets:
        facts["pallet_count"] = parse_number(pallets.group(1))
    if volume:
        facts["monthly_volume"] = volume
    if integration:
        facts["integration_required"] = True

    if sku:
        capacity = f"Storage capacity: confirm space at {site_text} for ~{facts['sku_count']:,} SKUs"
        if volume:
            capacity += f" and ~{volume:,} orders/month"
    elif volume:
        capacity = f"Storage capacity: confirm space and pick/pack capacity at {site_text} for ~{volume:,} orders/month"
    else:
        capacity = f"Storage capacity: confirm available space at {site_text} (the RFP gives no SKU, pallet or order volume)"
    onboarding = "Onboarding time: estimate time to go live"
    if integration:
        onboarding += " including the ERP/API integration the client requires"
    key_aspects = [
        capacity,
        f"Cost per pallet/SKU: quote storage and handling in {currency}",
        onboarding + _deadline_clause(shared),
    ]

    open_questions = []
    if not volume:
        open_questions.append(
            "Monthly order volume is not stated — ask the client before sizing pick/pack capacity (do not assume)."
        )
    if not sku and not pallets:
        open_questions.append("SKU and pallet counts are not stated — ask the client for catalogue size and stock on hand.")
    elif not pallets:
        open_questions.append("Pallet count is not stated — needed to quote cost per pallet.")
    return {"key_aspects": key_aspects, "open_questions": open_questions, "facts": facts}


def lastmile_rules(task: dict[str, Any]) -> dict[str, Any]:
    shared, norm, currency = _context(task)
    volume = _volume(shared)
    if re.search(r"across the us|nationwide|throughout the us", norm):
        coverage = "US-wide destinations"
    elif re.search(r"espana y portugal|spain and portugal", norm):
        coverage = "Spain and Portugal"
    elif shared.get("client_country") in COUNTRY_NAMES:
        coverage = f"destinations in {COUNTRY_NAMES[shared['client_country']]}"
    else:
        coverage = "the client's destinations (not specified)"
    carrier_selection = bool(
        re.search(r"carrier selection|(don't|do not) have relationships with any carriers|sin transportista", norm)
    )

    facts: dict[str, Any] = {"coverage": coverage, "carrier_selection_by_trackflow": carrier_selection}
    if volume:
        facts["monthly_volume"] = volume
    cost = f"Cost per shipment: quote in {currency}"
    if volume:
        cost += f" for ~{volume:,} orders/month"
    carriers = f"Carriers by destination: list available carriers for {coverage}"
    if carrier_selection:
        carriers += " — client has no carrier relationships, TrackFlow selects carriers"
    key_aspects = [
        cost,
        carriers,
        "Delivery SLA: state the on-time delivery SLA (%) TrackFlow commits to (mandatory in every proposal)",
        "Pricing rule: quote only the final cost to the client — never disclose negotiated carrier rates",
    ]

    open_questions = []
    if not volume:
        open_questions.append("Monthly shipment volume is not stated — ask the client before pricing (do not assume).")
    open_questions.append("Average parcel weight/dimensions and destination mix are not stated — needed to price shipments.")
    return {"key_aspects": key_aspects, "open_questions": open_questions, "facts": facts}


def reverse_rules(task: dict[str, Any]) -> dict[str, Any]:
    shared, norm, currency = _context(task)
    flows = [
        label
        for label, pattern in (
            ("inspection", r"inspeccion|inspection"),
            ("refurbishment", r"reacondicion|refurbish"),
            ("restock", r"restock|reposicion"),
        )
        if re.search(pattern, norm)
    ]
    rate = re.search(r"(\d{1,2})\s*%\s*(?:of orders )?(?:return|de devoluc)", norm)
    site, _ = _site(norm, shared.get("client_country"))

    facts: dict[str, Any] = {"return_flows": flows, "min_turnaround_hours": MIN_RETURNS_TURNAROUND_HOURS}
    if rate:
        facts["return_rate_pct"] = int(rate.group(1))
    cost = f"Returns processing cost: quote per return in {currency}"
    if flows:
        cost += f" covering {', '.join(flows)}"
    key_aspects = [
        cost,
        f"Returns turnaround: commit a processing time of at least {MIN_RETURNS_TURNAROUND_HOURS} hours "
        f"(policy: never promise under {MIN_RETURNS_TURNAROUND_HOURS}h)",
    ]
    if "restock" in flows:
        key_aspects.append(
            f"Restock flow: returned units go back into stock at {site or 'the client warehouse'} — "
            f"coordinate with {DEPARTMENTS['warehouse'].name} ({DEPARTMENTS['warehouse'].owner})"
        )
    open_questions = []
    if not rate:
        open_questions.append("Expected return rate / monthly returns volume is not stated — ask the client (do not assume).")
    return {"key_aspects": key_aspects, "open_questions": open_questions, "facts": facts}


RULE_WORKERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "warehouse": warehouse_rules,
    "lastmile": lastmile_rules,
    "reverse": reverse_rules,
}


def grounded(aspects: list[str], task: dict[str, Any]) -> list[str]:
    """Keep only aspects whose numbers appear in the subtask (or are policy figures)."""
    source = " ".join(task.get("extracts") or []) + " " + json.dumps(task.get("shared_metadata") or {})
    allowed = numbers_in(source) | {MIN_RETURNS_TURNAROUND_HOURS}
    return [aspect for aspect in aspects if numbers_in(aspect) <= allowed]


def _llm_aspects(task: dict[str, Any]) -> tuple[list[str], list[str]] | None:
    department = DEPARTMENTS[task["department_id"]]
    currency = (task.get("shared_metadata") or {}).get("currency") or "unknown"
    system = (
        f"You are the {department.name} intake worker at TrackFlow (owner: {department.owner}). "
        f"Your department contributes: {', '.join(department.contributes)}. From the shared metadata "
        f"and RFP extracts, list what Sales must ask {department.owner} to prepare this part of the "
        f"proposal. Use only figures present in the input; never invent volumes, SKU/pallet counts "
        f"or prices — if a needed figure is missing, add an open question. Pricing currency: {currency}. "
        "Never promise returns turnaround under 48 hours. Never disclose negotiated carrier rates."
    )
    answer = complete_json(
        system,
        json.dumps({"shared_metadata": task.get("shared_metadata"), "extracts": task.get("extracts")}, ensure_ascii=False),
        'Reply with JSON: {"key_aspects": ["3-6 short items"], "open_questions": ["..."]}',
    )
    if not answer:
        return None
    aspects = [str(item).strip() for item in answer.get("key_aspects") or [] if str(item).strip()]
    questions = [str(item).strip() for item in answer.get("open_questions") or [] if str(item).strip()]
    aspects = grounded(aspects, task)
    return (aspects, questions) if aspects else None


def run_worker(task: dict[str, Any]) -> dict[str, Any]:
    department_id = task["department_id"]
    if department_id not in RULE_WORKERS:
        raise ValueError(f"Unknown department '{department_id}'")
    result = RULE_WORKERS[department_id](task)
    method = "rules"
    llm = _llm_aspects(task)
    if llm:
        aspects, questions = llm
        result["key_aspects"] = aspects
        result["open_questions"] = list(dict.fromkeys(result["open_questions"] + questions))
        method = "llm"
    return {
        "department_id": department_id,
        "department_name": task["department_name"],
        "owner": task["owner"],
        "key_aspects": result["key_aspects"],
        "open_questions": result["open_questions"],
        "facts": result["facts"],
        "source_extracts": list(task.get("extracts") or []),
        "method": method,
    }
