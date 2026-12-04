"""Company guidelines the compliance evaluator checks (M9 BRIEFING §5 + KB policy).

Each rule is deterministic and returns concrete violations with a fix, so the
generator gets actionable feedback rather than a style opinion. Proposal-level
rules (SLA %, discount tier table) are owned by one active section, chosen in
``proposal_obligations``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Callable

from data.pipelines.rfp_intake.departments import COUNTRY_CURRENCY, MIN_RETURNS_TURNAROUND_HOURS
from data.pipelines.rfp_intake.text import normalize
from data.pipelines.rfp_response import knowledge

CURRENCY_MARKERS = {"USD": (r"\$", r"\busd\b"), "EUR": (r"€", r"\beur\b", r"\beuros?\b")}
SECTION_ORDER = ("warehouse", "lastmile", "reverse")


def ontime_sla_pct() -> float:
    """Committed on-time delivery SLA (%). Not in the KB: a commercial decision, set per env."""
    return float(os.getenv("RFP_ONTIME_SLA_PCT", "95"))


@dataclass(frozen=True)
class Rule:
    rule_id: str
    source: str
    description: str
    check: Callable[[str, dict[str, Any]], list[dict[str, str]]]


def _violation(rule_id: str, message: str, fix: str, evidence: str = "") -> dict[str, str]:
    return {"rule_id": rule_id, "message": message, "fix": fix, "evidence": evidence[:160]}


def _clauses(content: str) -> list[str]:
    return [c.strip() for c in re.split(r"(?<=[.!?])\s+|\n", content) if c.strip()]


def check_currency(content: str, ctx: dict[str, Any]) -> list[dict[str, str]]:
    rid = "brief-currency-by-country"
    expected = ctx.get("currency")
    if not expected:
        return [_violation(
            rid,
            "Client country (US or Spain) is not identified, so the pricing currency cannot be fixed.",
            "Sales must confirm the client country with the client; then price in USD (US) or EUR (Spain).",
        )]
    text = normalize(content)
    violations = []
    if not any(re.search(marker, text) for marker in CURRENCY_MARKERS[expected]):
        violations.append(_violation(rid, f"No price is expressed in {expected}.", f"State every price in {expected}."))
    other = "EUR" if expected == "USD" else "USD"
    for clause in _clauses(content):
        if any(re.search(marker, normalize(clause)) for marker in CURRENCY_MARKERS[other]):
            violations.append(_violation(
                rid,
                f"Section quotes {other} but the client country requires {expected}.",
                f"Rewrite this amount in {expected}.",
                clause,
            ))
            break
    return violations


def check_ontime_sla(content: str, ctx: dict[str, Any]) -> list[dict[str, str]]:
    if not ctx.get("owns_sla"):
        return []
    if re.search(r"on[- ]time[^.\n]{0,120}?\d{1,3}(?:\.\d+)?\s*%|\d{1,3}(?:\.\d+)?\s*%[^.\n]{0,80}on[- ]time", content, re.I):
        return []
    return [_violation(
        "brief-ontime-sla-pct",
        "The proposal does not state the on-time delivery SLA (%) TrackFlow commits to.",
        f"Add a line such as 'On-time delivery SLA: {ontime_sla_pct():g}% ...' in the service levels.",
    )]


_SHORT_DURATION = re.compile(
    r"\b(?:same[- ]day|next[- ]day|overnight|(?:within|in|under|less than|below)\s+(?:a|one|1)\s+(?:business\s+)?day)\b"
    r"|\b(\d{1,2})\s*(?:-\s*)?(?:h|hrs?|hours?|horas?)\b",
)


def check_returns_48h(content: str, ctx: dict[str, Any]) -> list[dict[str, str]]:
    for clause in _clauses(content):
        text = normalize(clause)
        if not re.search(r"return|devoluc|rma", text):
            continue
        if not re.search(r"process|turnaround|inspect|refund|restock|handl|complet|resolv|plazo", text):
            continue
        for match in _SHORT_DURATION.finditer(text):
            hours = match.group(1)
            if hours is None or int(hours) < MIN_RETURNS_TURNAROUND_HOURS:
                if re.search(r"\b(never|not|no)\b[^.]{0,30}(less|under|below)", text):
                    continue
                return [_violation(
                    "brief-returns-min-48h",
                    f"Promises returns processing in under {MIN_RETURNS_TURNAROUND_HOURS} hours.",
                    f"Commit a returns processing time of at least {MIN_RETURNS_TURNAROUND_HOURS} hours "
                    "(KB: domestic returns are processed within 3-5 business days of receipt).",
                    clause,
                )]
    return []


def check_discount_table(content: str, ctx: dict[str, Any]) -> list[dict[str, str]]:
    if not ctx.get("owns_discount_table"):
        return []
    lines = content.splitlines()
    for index, line in enumerate(lines):
        if line.strip().startswith("|") and re.search(r"discount", line, re.I):
            rows = [l for l in lines[index + 1:index + 12] if l.strip().startswith("|") and not re.search(r"^\|[\s:|-]+\|$", l.strip())]
            if len([row for row in rows if re.search(r"\d+\s*%|negotiable", row, re.I)]) >= 2:
                return []
    return [_violation(
        "brief-volume-discount-table",
        "The proposal has no volume-based discount tier table.",
        "Add a markdown table with columns 'Monthly volume' and 'Discount' listing at least two tiers.",
    )]


def check_carrier_rates(content: str, ctx: dict[str, Any]) -> list[dict[str, str]]:
    names = ctx.get("carrier_names") or knowledge.carrier_names()
    money = re.compile(r"[$€]\s?\d|\d[\d.,]*\s?(?:€|usd|eur)\b", re.I)
    for line in content.splitlines():
        if money.search(line):
            hit = next((n for n in names if re.search(rf"\b{re.escape(n)}\b", line, re.I)), None)
            if hit:
                return [_violation(
                    "brief-no-carrier-rates",
                    f"Discloses a price next to carrier '{hit}' (negotiated carrier rates are confidential).",
                    "Remove carrier-specific prices; quote only TrackFlow's final cost to the client.",
                    line,
                )]
        if re.search(r"\bnegotiated (carrier )?rates?\b[^.\n]*[$€]\s?\d", line, re.I):
            return [_violation(
                "brief-no-carrier-rates", "Discloses negotiated carrier rates.",
                "Quote only the final cost offered to the client.", line,
            )]
    return []


def check_discount_approval(content: str, ctx: dict[str, Any]) -> list[dict[str, str]]:
    for clause in _clauses(content):
        for pct in re.findall(r"(\d{1,2})\s*%\s*(?:off|discount|descuento)|discount of (\d{1,2})\s*%", clause, re.I):
            value = int(next(p for p in pct if p))
            if value > 10 and "miguel torres" not in normalize(content):
                return [_violation(
                    "kb-discount-approval",
                    f"Offers a {value}% discount without stating it requires Miguel Torres's approval.",
                    "State that discounts above 10% require approval from Miguel Torres (Commercial Director).",
                    clause,
                )]
    return []


def check_seasonal_sla(content: str, ctx: dict[str, Any]) -> list[dict[str, str]]:
    states_sla = re.search(r"on[- ]time[^.\n]{0,80}%|business days", content, re.I)
    if states_sla and ctx.get("department_id") == "lastmile" and not re.search(
        r"high[- ]demand|november 15|black friday", content, re.I
    ):
        return [_violation(
            "kb-seasonal-sla-exception",
            "States delivery SLAs without the high-demand period exception.",
            f"Add that SLAs do not apply during high-demand periods ({knowledge.high_demand_period()}).",
        )]
    return []


def check_international_returns(content: str, ctx: dict[str, Any]) -> list[dict[str, str]]:
    for clause in _clauses(content):
        text = normalize(clause)
        if "international return" in text and "automatic" in text and not re.search(r"\b(not|never|no)\b", text):
            return [_violation(
                "kb-international-returns-manual",
                "Describes international returns as automatic.",
                "Describe international returns as a manual handling procedure.",
                clause,
            )]
    return []


RULES: tuple[Rule, ...] = (
    Rule("brief-currency-by-country", "BRIEFING §5.1", "USD for US, EUR for Spain (from client_country).", check_currency),
    Rule("brief-ontime-sla-pct", "BRIEFING §5.2", "Proposal states the on-time delivery SLA (%).", check_ontime_sla),
    Rule("brief-returns-min-48h", "BRIEFING §5.3", "Never promise returns processing under 48 hours.", check_returns_48h),
    Rule("brief-volume-discount-table", "BRIEFING §5.4", "Proposal includes a volume-based discount tier table.", check_discount_table),
    Rule("brief-no-carrier-rates", "BRIEFING §5.5", "Never disclose negotiated carrier rates.", check_carrier_rates),
    Rule("kb-discount-approval", "KB storage pricing", "Discounts >10% mention Miguel Torres's approval.", check_discount_approval),
    Rule("kb-seasonal-sla-exception", "KB delivery SLA", "Delivery SLAs cite the high-demand exception.", check_seasonal_sla),
    Rule("kb-international-returns-manual", "KB returns policy", "International returns are never 'automatic'.", check_international_returns),
)


def proposal_obligations(active: list[str]) -> dict[str, Any]:
    """§5.2 SLA % is stated once (lastmile, else first active section); §5.4 tiers are in every section."""
    ordered = [d for d in SECTION_ORDER if d in active]
    sla_owner = "lastmile" if "lastmile" in ordered else (ordered[0] if ordered else None)
    return {"sla_owner": sla_owner, "discount_table_sections": ordered}


def compliance_context(context: dict[str, Any]) -> dict[str, Any]:
    country = context.get("country")
    return {
        "department_id": context["department_id"],
        "currency": COUNTRY_CURRENCY.get(country) if country else None,
        "owns_sla": context.get("owns_sla", False),
        "owns_discount_table": context.get("owns_discount_table", True),
        "carrier_names": knowledge.carrier_names(),
    }
