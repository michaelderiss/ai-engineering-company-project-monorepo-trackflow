"""Reverse Logistics generator agent (owner: Sofía Ramos)."""

from __future__ import annotations

import sys
from typing import Any

from data.pipelines.rfp_intake.departments import COUNTRY_WAREHOUSE, DEPARTMENTS, MIN_RETURNS_TURNAROUND_HOURS
from data.pipelines.rfp_response import knowledge
from data.pipelines.rfp_response.generators import common

DEPARTMENT_ID = "reverse"
SLA_SCOPE = "completion of returns processing within the committed window"


def _flow_text(ctx: dict[str, Any]) -> str:
    flows = (ctx.get("facts") or {}).get("return_flows") or []
    return ", ".join(flows) if flows else "receipt and inspection"


def pricing_block(ctx: dict[str, Any]) -> list[str]:
    country = ctx.get("country")
    lines = ["### Returns processing cost", ""]
    if not country:
        return lines + [
            "The price per return will be quoted once the client country, and so the currency, is confirmed.",
            "",
        ]
    lines += [
        f"The returns processing cost is quoted per return in {ctx['currency']}.",
        f"It covers {_flow_text(ctx)}.",
        "",
        f"| Returns service | Price per return ({ctx['currency']}) | Notes |",
        "|---|---|---|",
    ]
    for row in knowledge.return_prices(country):
        lines.append(f"| {row['Returns Service']} | {row['Price per Return']} | {row['Notes']} |")
    return lines + [""]


def tier_table(ctx: dict[str, Any]) -> list[str]:
    return common.discount_tier_table(knowledge.return_discount_tiers(), "Monthly Returns", "returns")


def turnaround_lines() -> list[str]:
    terms = knowledge.returns_terms()
    return [
        f"Domestic returns are processed within {terms['domestic_processing']} of warehouse receipt.",
        f"We never promise a processing time of less than {MIN_RETURNS_TURNAROUND_HOURS} hours.",
        f"International returns are handled manually and take {terms['international_processing']}.",
    ]


def template(ctx: dict[str, Any]) -> str:
    facts = ctx.get("facts") or {}
    country = ctx.get("country")
    client = common.client_label(ctx)
    site = COUNTRY_WAREHOUSE.get(country or "", "the client's warehouse")
    terms = knowledge.returns_terms()
    lines = common.header(ctx, "Reverse Logistics")
    lines += [
        "### Scope",
        "",
        f"TrackFlow will handle {common.possessive(client)} returns end to end: {_flow_text(ctx)}.",
        f"Returns follow our {terms['window']} return window from the delivery date.",
        "",
    ]
    lines += pricing_block(ctx)
    lines += [f"A restocking fee of {terms['restocking_fee']} may apply to end customers. The client may waive it.", ""]
    lines += tier_table(ctx)
    lines += ["### Returns turnaround", ""] + turnaround_lines() + [""]
    if "restock" in (facts.get("return_flows") or []):
        warehouse = DEPARTMENTS["warehouse"]
        lines += [
            "### Restock flow",
            "",
            f"Returned units that pass inspection go back into stock at {site}.",
            f"Sofía Ramos will coordinate this with {warehouse.name} ({warehouse.owner}).",
            "",
        ]
    if ctx.get("owns_sla"):
        lines += ["### Service levels", ""] + common.ontime_commitment(ctx, SLA_SCOPE) + [""]
    lines += common.pending_block(ctx)
    return "\n".join(lines).strip() + "\n"


def generate(ctx, feedback=None, previous_draft=None, evaluation=None) -> dict[str, Any]:
    return common.generate_with(sys.modules[__name__], ctx, feedback, previous_draft, evaluation)
