"""Classifier agent: is this document a client RFP addressed to TrackFlow?

A TrackFlow RFP is a prospective client (e-commerce brand) asking TrackFlow
for a proposal/quote covering at least one service we sell — warehousing,
last mile, or reverse logistics. Vendor pitches to TrackFlow (e.g. a carrier
offering rates), invoices and newsletters are not RFPs and are discarded.
"""

from __future__ import annotations

from typing import Any

from data.pipelines.rfp_intake.llm import complete_json
from data.pipelines.rfp_intake.scope import detect_scope
from data.pipelines.rfp_intake.text import matches_any, normalize

REQUEST_SIGNALS: tuple[str, ...] = (
    r"request for proposal", r"\brfp\b", r"solicitud de propuesta", r"proposal due",
    r"\bsend (us |over )?(a |your )?(proposal|quote|quotation)", r"\b(propuesta|cotizacion)\b",
    r"looking for (a )?(3pl|logistics|fulfil+ment)? ?partner", r"buscamos (un )?(partner|proveedor)",
    r"scope of work", r"services requested", r"we need (someone|a partner|a provider)",
    r"request(ing)? (a )?(quote|pricing proposal)", r"could you (send|provide|share)",
    r"proposals must be submitted",
)

# Inbound sales pitches *to* TrackFlow and other non-RFP mail.
NON_RFP_SIGNALS: tuple[str, ...] = (
    r"(become|be) one of trackflow'?s", r"preferred (carrier )?partners?", r"introductory rates",
    r"we(?:'re| are) (currently )?offering", r"exclusive [\w ]{0,20}rates for trackflow",
    r"\bour (rates|pricing|services) (for|to) (you|trackflow)", r"go over (our )?pricing",
    r"\bpartnerships?,", r"\bunsubscribe\b", r"\binvoice (no|number|#)", r"\bnewsletter\b",
)

LLM_SYSTEM = (
    "You are the RFP intake classifier for TrackFlow, a logistics company operating "
    "warehouses in Los Angeles (US) and Zaragoza (Spain). A valid RFP is a prospective "
    "CLIENT (usually an e-commerce brand) asking TrackFlow for a proposal or quote for "
    "warehousing, last-mile delivery/carrier management, and/or reverse logistics "
    "(returns). Formal RFP documents and informal emails both count. Documents where a "
    "vendor or carrier pitches its own services or rates TO TrackFlow, invoices, "
    "newsletters and unrelated mail are NOT RFPs."
)
LLM_INSTRUCTIONS = (
    'Reply with JSON: {"is_rfp": true|false, "confidence": 0..1, "reason": "one sentence"}.'
)


def classify_rules(markdown: str) -> dict[str, Any]:
    text = normalize(markdown)
    request_hits = matches_any(REQUEST_SIGNALS, text)
    pitch_hits = matches_any(NON_RFP_SIGNALS, text)
    scope = detect_scope(markdown)
    services = scope["services_requested"]

    is_rfp = bool(request_hits) and bool(services) and len(pitch_hits) < len(request_hits)
    if is_rfp:
        confidence = 0.55 + 0.1 * len(request_hits) + 0.05 * len(services) - 0.1 * len(pitch_hits)
        reason = (
            f"Client asks TrackFlow for a proposal ({len(request_hits)} request signal(s)) "
            f"covering {', '.join(services)}."
        )
    else:
        confidence = 0.55 + 0.1 * len(pitch_hits) + (0.15 if not request_hits else 0) + (0.1 if not services else 0)
        problems = []
        if pitch_hits:
            problems.append("reads as a vendor/carrier pitch to TrackFlow")
        if not request_hits:
            problems.append("contains no request for a proposal or quote")
        if not services:
            problems.append("requests none of TrackFlow's services (warehousing, last mile, returns)")
        reason = "Not a client RFP: document " + "; ".join(problems) + "."
    return {
        "is_rfp": is_rfp,
        "confidence": round(max(0.05, min(confidence, 0.99)), 2),
        "reason": reason,
        "method": "rules",
        "signals": {"request": request_hits, "non_rfp": pitch_hits, "services": services},
    }


def classify_document(markdown: str) -> dict[str, Any]:
    rules = classify_rules(markdown)
    answer = complete_json(LLM_SYSTEM, markdown, LLM_INSTRUCTIONS)
    if not answer or not isinstance(answer.get("is_rfp"), bool):
        return rules
    try:
        confidence = float(answer.get("confidence", 0.5))
    except (TypeError, ValueError):
        confidence = 0.5
    reason = str(answer.get("reason") or "").strip()[:300] or rules["reason"]
    return {
        "is_rfp": answer["is_rfp"],
        "confidence": round(max(0.0, min(confidence, 1.0)), 2),
        "reason": reason,
        "method": "llm",
        "signals": rules["signals"],
        "rules_verdict": rules["is_rfp"],
    }
