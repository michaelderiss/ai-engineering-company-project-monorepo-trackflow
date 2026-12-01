"""Reverse Logistics generator agent (owner: Sofía Ramos)."""

from __future__ import annotations

from typing import Any

from data.pipelines.rfp_intake.departments import COUNTRY_WAREHOUSE, DEPARTMENTS, MIN_RETURNS_TURNAROUND_HOURS
from data.pipelines.rfp_response import knowledge
from data.pipelines.rfp_response.generators import common

DEPARTMENT_ID = "reverse"


def template(ctx: dict[str, Any]) -> str:
    facts = ctx.get("facts") or {}
    country = ctx.get("country")
    client = common.client_label(ctx)
    flows = facts.get("return_flows") or []
    site = COUNTRY_WAREHOUSE.get(country or "", "the client's warehouse")
    terms = knowledge.returns_terms()
    lines = common.header(ctx, "Reverse Logistics")

    flow_text = ", ".join(flows) if flows else "receipt and inspection"
    lines += [
        "### Scope",
        "",
        f"TrackFlow will handle {common.possessive(client)} returns end to end: {flow_text}.",
        f"Returns follow our {terms['window']} return window from the delivery date.",
        "",
        "### Returns processing cost",
        "",
    ]
    if country:
        lines += [
            f"The returns processing cost is quoted per return in {ctx['currency']}.",
            f"It covers {flow_text}.",
            "Sofía Ramos will set the price per return once the return volume is known.",
            "",
            f"| Returns service | Price per return ({ctx['currency']}) |",
            "|---|---|",
        ]
        lines += [f"| {flow.capitalize()} | Final price after return volume |" for flow in flows or ["Inspection"]]
        lines.append("")
    else:
        lines += [
            "The price per return will be quoted once the client country, and so the currency, is confirmed.",
            "",
        ]
    lines += [
        f"A restocking fee of {terms['restocking_fee']} may apply to end customers. The client may waive it.",
        "",
        "### Returns turnaround",
        "",
        f"Domestic returns are processed within {terms['domestic_processing']} of warehouse receipt.",
        f"We never promise a processing time of less than {MIN_RETURNS_TURNAROUND_HOURS} hours.",
        f"International returns are handled manually and take {terms['international_processing']}.",
        "",
    ]
    if "restock" in flows:
        warehouse = DEPARTMENTS["warehouse"]
        lines += [
            "### Restock flow",
            "",
            f"Returned units that pass inspection go back into stock at {site}.",
            f"Sofía Ramos will coordinate this with {warehouse.name} ({warehouse.owner}).",
            "",
        ]

    if ctx.get("owns_discount_table"):
        lines += common.discount_tier_table()
    if ctx.get("owns_sla"):
        lines += ["### Service levels", ""]
        lines += common.ontime_commitment(ctx, "completion of returns processing within the committed window")
        lines.append("")

    lines += common.pending_block(ctx)
    return "\n".join(lines).strip() + "\n"


def generate(ctx: dict[str, Any], feedback: str | None = None, previous_draft: str | None = None) -> dict[str, Any]:
    return common.generate_with(template, ctx, feedback, previous_draft)
