"""Text helpers shared by the RFP intake agents (normalization, clauses, figures)."""

from __future__ import annotations

import re
import unicodedata

CLAUSE_SPLIT = re.compile(r"[.;:\n•—–]+|\s-\s|\bbut\b|\bpero\b")
NUMBER = r"\d{1,3}(?:[.,]\d{3})+|\d+"


def normalize(text: str) -> str:
    """Lowercase, strip accents and unify apostrophes for keyword matching."""
    stripped = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in stripped if not unicodedata.combining(ch))
    return stripped.replace("’", "'").replace("‘", "'").lower()


def clauses(text: str) -> list[str]:
    return [clause.strip(" -") for clause in CLAUSE_SPLIT.split(normalize(text)) if clause.strip(" -")]


def lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def parse_number(raw: str) -> int:
    """Parse 5,000 / 15.000 / 1200 as integers (thousands separators in EN or ES)."""
    return int(re.sub(r"[.,]", "", raw))


def numbers_in(text: str) -> set[int]:
    return {parse_number(match) for match in re.findall(NUMBER, text)}


def matches_any(patterns: tuple[str, ...], text: str) -> list[str]:
    return [pattern for pattern in patterns if re.search(pattern, text)]
