"""Metadata extraction from the converted RFP Markdown (BRIEFING §2.2/§2.3).

Only values present in the document are returned; anything missing stays
``None`` and becomes an open question instead of a guess.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from data.pipelines.rfp_intake.departments import COUNTRY_CURRENCY, SERVICE_TO_DEPARTMENT
from data.pipelines.rfp_intake.scope import detect_scope
from data.pipelines.rfp_intake.text import NUMBER, lines, normalize, parse_number

NAME = r"[A-Z][\w&'.]*(?:,? (?:[A-Z][\w&'.]*|S\.L\.|S\.A\.|Inc\.?|LLC))*"

COUNTRY_CUES: dict[str, tuple[str, ...]] = {
    "ES": (
        r"\bespana\b", r"\bspain\b", r"\bzaragoza\b", r"\bmadrid\b", r"\bbarcelona\b", r"\bvalencia\b",
        r"\bs\.l\.", r"\bs\.a\.", r"@[\w.-]+\.es\b", r"\bespanol(a)?\b", r"€", r"\beur(os)?\b",
    ),
    "US": (
        r"\busa\b", r"united states", r"\bu\.s\.", r"\b(across|in|throughout) the us\b", r"los angeles",
        r", ca\b", r"new york", r"\bchicago\b", r"\btexas\b", r"\bflorida\b", r"\busd\b", r"\$",
    ),
}

INDUSTRY_CUES: dict[str, tuple[str, ...]] = {
    "fashion": (r"\bmoda\b", r"\bfashion\b", r"apparel", r"\bropa\b", r"footwear"),
    "cosmetics": (r"cosmetic", r"skincare", r"\bbeauty\b", r"cosmetica"),
    "electronics": (r"electronic", r"electronica", r"gadgets?"),
}

VOLUME = re.compile(
    rf"({NUMBER})\s*(?:k\s+)?(?:orders|pedidos|envios|shipments|packages|parcels|paquetes)\s*"
    r"(?:a|per|/|al|por|each|cada)\s*(?:month|mes)"
)
BUDGET = re.compile(
    r"(?:budget|presupuesto)[^.\n]{0,60}?"
    r"((?:[$€]\s?\d[\d.,]*\s*[km]?|\d[\d.,]*\s*[km]?\s*(?:€|eur|usd|\$))"
    r"(?:\s*(?:-|to|a|–)\s*(?:[$€]\s?)?\d[\d.,]*\s*[km]?\s*(?:€|eur|usd)?)?)",
    re.IGNORECASE,
)
DATE_FORMATS = ("%B %d, %Y", "%B %d %Y", "%d %B %Y", "%Y-%m-%d", "%d/%m/%Y")


def _first(patterns: tuple[str, ...], text: str, flags: int = re.IGNORECASE | re.MULTILINE) -> str | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags)
        if match:
            value = match.group(1).strip()
            # Keep abbreviations such as "S.L." intact; drop sentence-ending periods.
            return value if re.search(r"\b(?:[A-Z]\.){2,}$", value) else value.rstrip(".")
    return None


def _iso_date(raw: str) -> str | None:
    cleaned = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", raw.strip())
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def extract_client_name(markdown: str) -> str | None:
    labelled = _first(
        (
            r"^\s*issuing organi[sz]ation\s*:\s*(.+)$",
            r"^\s*(?:client|company|cliente|empresa|organi[sz]ation)\s*:\s*(.+)$",
        ),
        markdown,
    )
    if labelled:
        return labelled
    first_line = lines(markdown)[0] if lines(markdown) else ""
    match = re.match(rf"^({NAME})\s*[—–-]\s+\S", first_line)
    if match:
        return match.group(1)
    return _first(
        (
            rf"\bwe(?:'|’)re ({NAME})",
            rf"\bwe are ({NAME})",
            rf"(?:founder|ceo|coo|director[a]?|manager|head of [\w ]+)[^,\n]*,\s*({NAME})\s*$",
        ),
        markdown,
        re.MULTILINE,
    )


def extract_country(markdown: str) -> tuple[str | None, dict[str, int]]:
    text = normalize(markdown)
    scores = {
        country: sum(len(re.findall(cue, text)) for cue in cues) for country, cues in COUNTRY_CUES.items()
    }
    best = max(scores, key=scores.get)
    if scores[best] == 0 or list(scores.values()).count(scores[best]) > 1:
        return None, scores
    return best, scores


def extract_deadline(markdown: str) -> tuple[str | None, str | None]:
    due = _first(
        (
            r"proposal due date\s*:\s*(.+)$",
            r"(?:fecha limite|fecha l[ií]mite)[^:\n]*:\s*(.+)$",
            r"(?:submission )?deadline\s*:\s*(.+)$",
        ),
        markdown,
    )
    if due:
        return _iso_date(due) or due, "proposal_due"
    go_live = _first(
        (
            r"(?:up and running|go[- ]live|start operations|launch)[^.]*?\(?\s*(?:around|by|on|before)\s+"
            r"([A-Z][a-z]+ \d{1,2}(?:st|nd|rd|th)?(?:,? \d{4})?)",
        ),
        markdown,
        re.IGNORECASE | re.DOTALL,
    )
    if go_live:
        return _iso_date(go_live) or re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", go_live), "go_live_target"
    return None, None


def extract_contact(markdown: str) -> dict[str, str | None]:
    name = role = None
    block = re.search(
        r"^\s*(?:\d+\.\s*)?(?:contact|contacto)\s*$\s*^\s*([A-Z][^\n]+)$\s*^\s*([^\n]+)$",
        markdown,
        re.IGNORECASE | re.MULTILINE,
    )
    signoff = re.search(
        r"^\s*(?:best|regards|best regards|thanks|thank you|saludos|un saludo|atentamente)[,!.]?\s*$\s*"
        r"^\s*([A-Z][a-zA-Z'’-]+ [A-Z][a-zA-Z'’-]+)\s*$\s*^\s*([^\n]+)$",
        markdown,
        re.IGNORECASE | re.MULTILINE,
    )
    for match in (block, signoff):
        if match:
            name, role = match.group(1).strip(), match.group(2).strip()
            break
    email = re.search(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", markdown)
    return {"name": name, "role": role, "email": email.group(0) if email else None}


def extract_metadata(markdown: str) -> dict[str, Any]:
    text = normalize(markdown)
    scope = detect_scope(markdown)
    country, country_scores = extract_country(markdown)
    volume_match = VOLUME.search(text)
    sku_match = re.search(rf"({NUMBER})\s*skus?\b", text)
    budget_match = BUDGET.search(markdown)
    deadline, deadline_kind = extract_deadline(markdown)
    industry = next(
        (label for label, cues in INDUSTRY_CUES.items() if any(re.search(cue, text) for cue in cues)),
        None,
    )
    services = scope["services_requested"]
    return {
        "client_name": extract_client_name(markdown),
        "client_country": country,
        "currency": COUNTRY_CURRENCY.get(country) if country else None,
        "services_requested": services,
        "monthly_volume": parse_number(volume_match.group(1)) if volume_match else None,
        "deadline": deadline,
        "budget_range": budget_match.group(1).strip() if budget_match else None,
        "departments_needed": [SERVICE_TO_DEPARTMENT[service] for service in services],
        "extra": {
            "deadline_kind": deadline_kind,
            "client_reference": _first((r"rfp reference(?: no\.?)?\s*:\s*(\S+)",), markdown),
            "date_issued": _iso_date(_first((r"date issued\s*:\s*(.+)$",), markdown) or ""),
            "contact": extract_contact(markdown),
            "industry": industry,
            "sku_count": parse_number(sku_match.group(1)) if sku_match else None,
            "services_excluded": scope["services_excluded"],
            "scope_evidence": scope["evidence"],
            "exclusion_evidence": scope["exclusion_evidence"],
            "unsupported_requests": scope["unsupported_requests"],
            "country_scores": country_scores,
        },
    }
