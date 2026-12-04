"""Read real TrackFlow policies from the company knowledge base for drafting.

Source: ``docs/company-knowledge-base/*.en.md`` (the same documents the RAG
index is built from). Read directly so drafting works without Qdrant.
Client list prices for last mile and returns come from the client rate card.
Carrier *rates* in the coverage file are negotiated rates: this module only
exposes carrier names/zones, so generators can never leak them (BRIEFING §5).
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
KB_DIR = ROOT / "docs" / "company-knowledge-base"

STORAGE = "trackflow-storage-pricing.en.md"
SLA = "trackflow-sla-delivery.en.md"
RETURNS = "trackflow-returns-policy.en.md"
CARRIERS = "trackflow-carrier-coverage.en.md"
RATE_CARD = "trackflow-client-rate-card.en.md"

RATE_CARD_COUNTRY = {"US": "United States (USD)", "ES": "Spain (EUR)"}

WAREHOUSE_HEADING = {"US": "Los Angeles (LA) Warehouse", "ES": "Zaragoza (ZGZ) Warehouse"}
SLA_HEADING = {"US": "United States (Los Angeles operations)", "ES": "Spain (Zaragoza operations)"}
CARRIER_SECTION = {"US": "United States", "ES": "Spain"}


class KnowledgeBaseError(RuntimeError):
    pass


@lru_cache(maxsize=None)
def read(name: str) -> str:
    path = KB_DIR / name
    if not path.is_file():
        raise KnowledgeBaseError(f"Knowledge base document missing: {path}")
    return path.read_text(encoding="utf-8")


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in line.strip().strip("|").split("|")]


def table_after(text: str, heading: str) -> list[dict[str, str]]:
    """Rows of the first markdown table after the heading containing ``heading``."""
    lines = text.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if line.startswith("#") and heading.lower() in line.lower()), None
    )
    if start is None:
        raise KnowledgeBaseError(f"Heading '{heading}' not found in knowledge base")
    header: list[str] | None = None
    rows: list[dict[str, str]] = []
    for line in lines[start + 1:]:
        if line.startswith("#"):
            break
        if not line.strip().startswith("|"):
            if header:
                break
            continue
        cells = _cells(line)
        if header is None:
            header = cells
        elif not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            rows.append(dict(zip(header, cells)))
    if not rows:
        raise KnowledgeBaseError(f"No table found under '{heading}'")
    return rows


def _first(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.IGNORECASE)
    if not match:
        raise KnowledgeBaseError(f"Knowledge base fact not found: {pattern}")
    return match.group(1).strip()


def storage_rates(country: str) -> list[dict[str, str]]:
    return table_after(read(STORAGE), WAREHOUSE_HEADING[country])


def handling_fees(country: str) -> list[tuple[str, str]]:
    column = "LA Warehouse (USD)" if country == "US" else "ZGZ Warehouse (EUR)"
    return [(row["Service"], row[column]) for row in table_after(read(STORAGE), "Additional Handling Fees")]


def discount_tiers() -> list[dict[str, str]]:
    return table_after(read(STORAGE), "Tiered Volume Pricing")


def shipment_prices(country: str) -> list[dict[str, str]]:
    """Client list prices per shipment (final cost to the client, not carrier rates)."""
    return table_after(read(RATE_CARD), f"Last Mile — {RATE_CARD_COUNTRY[country]}")


def return_prices(country: str) -> list[dict[str, str]]:
    return table_after(read(RATE_CARD), f"Returns — {RATE_CARD_COUNTRY[country]}")


def shipment_discount_tiers() -> list[dict[str, str]]:
    return table_after(read(RATE_CARD), "Last Mile Volume Discounts")


def return_discount_tiers() -> list[dict[str, str]]:
    return table_after(read(RATE_CARD), "Returns Volume Discounts")


def storage_terms() -> dict[str, str]:
    text = read(STORAGE)
    return {
        "minimum_commitment": _first(r"minimum commitment of \*\*([^*]+)\*\*", text),
        "promo": _first(r"Standard promotional discount is \*\*([^*]+)\*\*", text),
    }


def delivery_windows(country: str) -> list[dict[str, str]]:
    return table_after(read(SLA), SLA_HEADING[country])


def high_demand_period() -> str:
    return _first(r"Christmas season\s*[—-]\s*([^)]+)\)", read(SLA))


def returns_terms() -> dict[str, str]:
    text = read(RETURNS)
    return {
        "window": _first(r"\*\*(\d+-day) return window\*\*", text),
        "domestic_processing": _first(r"processed at the receiving warehouse within ([^.\n]+?) of receipt", text),
        "international_processing": _first(r"inspection and processing takes ([^.\n]+)", text),
        "restocking_fee": _first(r"restocking fee of \*\*([^*]+)\*\*", text),
    }


def carriers(country: str | None = None, *, active_only: bool = True) -> list[dict[str, str]]:
    """Carrier names, zones and service types — never their rates."""
    text = read(CARRIERS)
    result: list[dict[str, str]] = []
    current_country = None
    for block in re.split(r"\n(?=##+ )", text):
        title = block.splitlines()[0]
        if title.startswith("## "):
            current_country = next((c for c, name in CARRIER_SECTION.items() if name in title), None)
            continue
        if not title.startswith("#### "):
            continue
        fields = dict(re.findall(r"- \*\*([^*]+)\*\*:\s*(.+)", block))
        entry = {
            "name": title[5:].strip(),
            "country": current_country or "",
            "zone": fields.get("Coverage Zone", ""),
            "service": fields.get("Service Type", ""),
            "status": fields.get("Status", ""),
        }
        if country and entry["country"] != country:
            continue
        if active_only and entry["status"].lower() != "active":
            continue
        result.append(entry)
    return result


def carrier_names() -> list[str]:
    names = {entry["name"] for entry in carriers(active_only=False)}
    # Short brand names as they would appear in prose (BRIEFING §5 examples + RapidShip pitch).
    names |= {"UPS", "FedEx", "DHL", "MRW", "SEUR", "OnTrac", "Nacex", "USPS", "GLS", "Correos", "RapidShip"}
    return sorted(names, key=len, reverse=True)
