"""Warehouse Operations generator agent (owner: Ana Whitfield)."""

from __future__ import annotations

import sys
from typing import Any

from data.pipelines.rfp_intake.departments import COUNTRY_WAREHOUSE
from data.pipelines.rfp_response import knowledge
from data.pipelines.rfp_response.generators import common

DEPARTMENT_ID = "warehouse"
SLA_SCOPE = "handover of orders to the client's carrier on the agreed dispatch day"
RECOMMENDED_STORAGE = {
    "cosmetics": "Climate-controlled",
    "electronics": "High-value / secure storage",
    "fashion": "Standard pallet racking",
}


def pricing_block(ctx: dict[str, Any]) -> list[str]:
    country = ctx.get("country")
    lines = ["### Storage and handling pricing", ""]
    if not country:
        return lines + [
            "Storage and handling rates depend on the warehouse site and its currency.",
            "They will be added once the client country is confirmed.",
            "",
        ]
    recommended = RECOMMENDED_STORAGE.get(ctx.get("industry") or "", "Standard pallet racking")
    lines += [
        f"Prices are quoted in {ctx['currency']}, per pallet position per month (cost per pallet).",
        f"We recommend {recommended.lower()} for this catalogue.",
        "",
        f"| Storage type | Rate per pallet per month ({ctx['currency']}) | Notes |",
        "|---|---|---|",
    ]
    for row in knowledge.storage_rates(country):
        marker = " (recommended)" if row["Storage Type"] == recommended else ""
        lines.append(f"| {row['Storage Type']}{marker} | {row['Rate per Pallet/Month']} | {row['Notes']} |")
    lines += ["", f"| Handling service | Fee ({ctx['currency']}) |", "|---|---|"]
    lines += [f"| {service} | {fee} |" for service, fee in knowledge.handling_fees(country)]
    terms = knowledge.storage_terms()
    return lines + [
        "",
        f"Each pallet position has a minimum term of {terms['minimum_commitment']}.",
        "The monthly storage fee is pallet positions × monthly rate × (1 − discount).",
        "",
    ]


def tier_table(ctx: dict[str, Any]) -> list[str]:
    return common.discount_tier_table(knowledge.discount_tiers(), "Monthly Pallet Volume", "pallets")


def template(ctx: dict[str, Any]) -> str:
    facts = ctx.get("facts") or {}
    country = ctx.get("country")
    site = facts.get("site") or COUNTRY_WAREHOUSE.get(country or "") or "the TrackFlow site to be confirmed"
    client = common.client_label(ctx)
    lines = common.header(ctx, "Warehouse Operations")

    scope = [f"TrackFlow will store {common.possessive(client)} inventory at our {site} warehouse."]
    sku_count = facts.get("sku_count")
    volume = common.volume_phrase(ctx)
    if sku_count:
        scope.append(f"Ana Whitfield's team has reserved storage capacity for about {sku_count:,} SKUs.")
    if volume:
        scope.append(f"Pick and pack capacity is sized for about {volume}.")
    if not sku_count and not volume:
        scope.append("Storage capacity will be sized once the client shares its catalogue and stock figures.")
    lines += ["### Scope and storage capacity", "", " ".join(scope), ""]
    lines += pricing_block(ctx)
    lines += tier_table(ctx)

    integration = " including the ERP/API integration the client requires" if facts.get("integration_required") else ""
    onboarding = [f"Ana Whitfield will confirm the onboarding time to go live{integration}."]
    if ctx.get("deadline"):
        if ctx.get("deadline_kind") == "go_live_target":
            onboarding.append(f"The client wants to be operating by {ctx['deadline']}.")
        else:
            onboarding.append(f"The timeline will be confirmed before the proposal due date of {ctx['deadline']}.")
    lines += ["### Onboarding", "", " ".join(onboarding), ""]

    if ctx.get("owns_sla"):
        lines += ["### Service levels", ""] + common.ontime_commitment(ctx, SLA_SCOPE) + [""]
    lines += common.pending_block(ctx)
    return "\n".join(lines).strip() + "\n"


def generate(ctx, feedback=None, previous_draft=None, evaluation=None) -> dict[str, Any]:
    return common.generate_with(sys.modules[__name__], ctx, feedback, previous_draft, evaluation)
