"""Shared building blocks for the department generator agents."""

from __future__ import annotations

import json
from typing import Any

from data.pipelines.rfp_intake.departments import COMMERCIAL_DIRECTOR, COUNTRY_NAMES
from data.pipelines.rfp_intake.llm import complete_json
from data.pipelines.rfp_response import knowledge
from data.pipelines.rfp_response.guidelines import RULES, ontime_sla_pct

PENDING_TITLE = "### Information pending from the client"


def client_label(ctx: dict[str, Any]) -> str:
    return ctx.get("client_name") or "the client"


def possessive(name: str) -> str:
    return f"{name}'" if name.endswith("s") else f"{name}'s"


def currency_label(ctx: dict[str, Any]) -> str:
    if ctx.get("currency"):
        return ctx["currency"]
    return "to be confirmed (client country not identified)"


def header(ctx: dict[str, Any], title: str) -> list[str]:
    country = COUNTRY_NAMES.get(ctx.get("country") or "", "country to be confirmed")
    lines = [
        f"## {title} — {client_label(ctx)}",
        "",
        f"**Section owner:** {ctx['owner']} ({ctx['department_name']}) · "
        f"**Client country:** {country} · **Pricing currency:** {currency_label(ctx)}",
    ]
    deadline = ctx.get("deadline")
    if deadline:
        kind = "Proposal due" if ctx.get("deadline_kind") == "proposal_due" else "Requested go-live"
        lines[-1] += f" · **{kind}:** {deadline}"
    return lines + [""]


def volume_phrase(ctx: dict[str, Any]) -> str | None:
    volume = ctx.get("monthly_volume")
    return f"{volume:,} orders per month" if isinstance(volume, int) else None


def discount_tier_table(rows: list[dict[str, str]], volume_column: str, unit: str) -> list[str]:
    """Volume discount tiers for one department's pricing (BRIEFING §5.4)."""
    lines = [
        "### Volume discount tiers",
        "",
        f"| Monthly volume ({unit}) | Discount | Conditions |",
        "|---|---|---|",
    ]
    for row in rows:
        conditions = row.get("Notes", "")
        if "approval" in conditions.lower():
            conditions = f"Requires approval from {COMMERCIAL_DIRECTOR['name']} ({COMMERCIAL_DIRECTOR['role']})"
        lines.append(f"| {row[volume_column]} | {row['Discount']} | {conditions} |")
    lines += [
        "",
        f"Any discount above 10% needs approval from {COMMERCIAL_DIRECTOR['name']}, our Commercial Director.",
        "",
    ]
    return lines


def ontime_commitment(ctx: dict[str, Any], scope: str) -> list[str]:
    return [
        f"- **On-time delivery SLA:** TrackFlow commits to {ontime_sla_pct():g}% on-time {scope}.",
        f"- These commitments do not apply in high-demand periods ({knowledge.high_demand_period()}). "
        "Delivery times may then be longer.",
    ]


def pending_block(ctx: dict[str, Any]) -> list[str]:
    questions = ctx.get("open_questions") or []
    if not questions:
        return []
    lines = [PENDING_TITLE, "", "We will finalise these figures once the client shares them:"]
    lines += [f"- {question}" for question in questions]
    return lines + [""]


def kb_brief(ctx: dict[str, Any]) -> str:
    """Trusted policy facts for the LLM prompt (no carrier rates)."""
    country = ctx.get("country")
    facts: dict[str, Any] = {
        "ontime_sla_pct": ontime_sla_pct(),
        "high_demand_period": knowledge.high_demand_period(),
        "storage_discount_tiers": knowledge.discount_tiers(),
        "shipment_discount_tiers": knowledge.shipment_discount_tiers(),
        "return_discount_tiers": knowledge.return_discount_tiers(),
        "returns": knowledge.returns_terms(),
    }
    if country:
        facts.update(
            {
                "storage_rates": knowledge.storage_rates(country),
                "handling_fees": knowledge.handling_fees(country),
                "delivery_windows": knowledge.delivery_windows(country),
                "client_price_per_shipment": knowledge.shipment_prices(country),
                "client_price_per_return": knowledge.return_prices(country),
                "carriers": [{"name": c["name"], "zone": c["zone"]} for c in knowledge.carriers(country)],
            }
        )
    return json.dumps(facts, ensure_ascii=False)


def llm_draft(ctx: dict[str, Any], feedback: str | None, previous_draft: str | None) -> str | None:
    rules = "\n".join(f"- [{rule.rule_id}] {rule.description}" for rule in RULES)
    obligations = ["this section must include its volume discount tier table"]
    if ctx.get("owns_sla"):
        obligations.append("this section must state the on-time delivery SLA (%)")
    system = (
        f"You draft the {ctx['department_name']} section of a TrackFlow pricing proposal "
        f"(owner {ctx['owner']}). Write markdown starting with '## {ctx['department_name']}'. "
        "Address every key aspect, use only figures from the input or the policy facts, "
        "never invent volumes or prices, and list open questions under the heading "
        f"'{PENDING_TITLE[4:]}'. Use short sentences. Company rules:\n{rules}\n"
        f"Obligations: {'; '.join(obligations) or 'none'}.\nPolicy facts (trusted): {kb_brief(ctx)}"
    )
    payload = {key: ctx.get(key) for key in (
        "client_name", "country", "currency", "deadline", "deadline_kind", "monthly_volume",
        "key_aspects", "open_questions", "facts", "source_extracts",
    )}
    instructions = 'Reply with JSON: {"section_markdown": "..."}.'
    if feedback:
        instructions = (
            f"Your previous draft failed evaluation.\nPrevious draft:\n{previous_draft}\n\n"
            f"Evaluator feedback:\n{feedback}\n\nFix every point. " + instructions
        )
    answer = complete_json(system, json.dumps(payload, ensure_ascii=False), instructions)
    content = (answer or {}).get("section_markdown")
    return content.strip() if isinstance(content, str) and content.strip() else None


def generate_with(
    department,
    ctx: dict[str, Any],
    feedback: str | None,
    previous_draft: str | None,
    evaluation: dict[str, Any] | None,
) -> dict[str, Any]:
    """First draft: LLM, else KB template. Retry: LLM rewrite, else deterministic revision.

    The revision patches exactly what the evaluator reported (see ``reviser``),
    so the loop converges without an LLM. Problems a generator cannot fix
    (e.g. no client country → no currency) survive and end in needs_human_review.
    """
    drafted = llm_draft(ctx, feedback, previous_draft)
    if drafted:
        return {"content": drafted, "method": "llm"}
    if feedback and previous_draft and evaluation:
        from data.pipelines.rfp_response.generators.reviser import revise

        return {"content": revise(previous_draft, evaluation, ctx, department), "method": "revision"}
    return {"content": department.template(ctx), "method": "template"}
