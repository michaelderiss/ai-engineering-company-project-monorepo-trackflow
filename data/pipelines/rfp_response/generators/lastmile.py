"""Last Mile and Carrier Management generator agent (owner: Carlos Vega)."""

from __future__ import annotations

from typing import Any

from data.pipelines.rfp_response import knowledge
from data.pipelines.rfp_response.generators import common

DEPARTMENT_ID = "lastmile"


def template(ctx: dict[str, Any]) -> str:
    facts = ctx.get("facts") or {}
    country = ctx.get("country")
    client = common.client_label(ctx)
    coverage = facts.get("coverage") or "the client's destinations"
    volume = common.volume_phrase(ctx)
    lines = common.header(ctx, "Last Mile and Carrier Management")

    scope = [f"TrackFlow will deliver {common.possessive(client)} orders to {coverage}."]
    if facts.get("carrier_selection_by_trackflow"):
        scope.append("The client has no carrier contracts, so TrackFlow selects the carrier for each destination.")
    lines += ["### Scope", "", " ".join(scope), ""]

    lines += ["### Cost per shipment", ""]
    basis = f" for about {volume}" if volume else ""
    if country:
        lines += [
            f"Prices are the final cost per shipment to {client}, quoted in {ctx['currency']}{basis}.",
            "They include carrier selection, label creation and tracking.",
            "TrackFlow never discloses the rates it negotiates with carriers.",
            "Carlos Vega will set the price per shipment once the parcel profile is known.",
            "",
            f"| Service level | Delivery window | Coverage | Price per shipment ({ctx['currency']}) |",
            "|---|---|---|---|",
        ]
        for row in knowledge.delivery_windows(country):
            lines.append(
                f"| {row['Service Level']} | {row['Delivery Window']} | {row['Coverage Area']} | "
                "Final price after parcel profile |"
            )
        lines.append("")
    else:
        lines += [
            f"The final cost per shipment{basis} will be quoted once the client country is confirmed.",
            "TrackFlow never discloses the rates it negotiates with carriers.",
            "",
        ]

    lines += ["### Carriers by destination", ""]
    carriers = [c for c in knowledge.carriers(country) if "last-mile" in c["service"].lower()] if country else []
    if carriers:
        lines += [f"- {c['zone']}: {c['name']}" for c in carriers]
    else:
        lines.append("- Carlos Vega will confirm the available carriers once the destinations are known.")
    lines.append("")

    if ctx.get("owns_discount_table"):
        lines += common.discount_tier_table()

    if ctx.get("owns_sla"):
        lines += ["### Delivery SLA", ""]
        lines += common.ontime_commitment(ctx, "delivery of shipments within the committed delivery window")
        lines += [
            "- Delivery time runs from carrier pickup to confirmed delivery, in business days.",
            "- If we miss the SLA outside those periods, the client may claim a shipping credit within 7 days.",
            "",
        ]

    lines += common.pending_block(ctx)
    return "\n".join(lines).strip() + "\n"


def generate(ctx: dict[str, Any], feedback: str | None = None, previous_draft: str | None = None) -> dict[str, Any]:
    return common.generate_with(template, ctx, feedback, previous_draft)
