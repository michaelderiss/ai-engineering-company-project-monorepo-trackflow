"""Evaluator agents run in parallel on each generated section.

Each evaluator receives only what it needs (not the whole proposal):
- readability: the section text;
- relevance: the section text + that department's Part 1 key_aspects/open_questions;
- compliance: the section text + currency/obligations for that section.
``build_evaluation_result`` merges them into the EvaluationResult contract.
"""

from __future__ import annotations

import os
import re
from typing import Any

from data.pipelines.rfp_intake.readability_metrics import compute_readability
from data.pipelines.rfp_intake.text import normalize, numbers_in
from data.pipelines.rfp_response.guidelines import RULES

PENDING_HEADING = "information pending from the client"
STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "have", "will", "must", "need", "needed",
    "confirm", "estimate", "quote", "state", "list", "include", "including", "ask", "client", "client's",
    "trackflow", "commits", "commit", "mandatory", "every", "proposal", "only", "never", "policy", "rule",
    "not", "before", "assume", "stated", "does", "time", "back", "available", "space", "goes", "their",
    "when", "about", "units", "go", "wants", "operating", "rfp", "coordinate",
}


def _max_grade() -> float:
    return float(os.getenv("RFP_READABILITY_MAX_GRADE", "14"))


def _prose(content: str) -> str:
    """Section text without markdown tables/markup, for readability scoring."""
    kept = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("|"):
            continue
        stripped = re.sub(r"^#+\s*|^[-*]\s+|\*\*|`", "", stripped)
        if not re.search(r"[.!?]$", stripped):
            stripped += "."
        kept.append(stripped)
    return "\n".join(kept)


def evaluate_readability(content: str) -> dict[str, Any]:
    metrics = compute_readability(_prose(content))
    grade = metrics.get("flesch_kincaid_grade")
    words = metrics.get("word_count") or 0
    max_grade = _max_grade()
    problems = []
    if words < 60:
        problems.append(f"too short ({words} words of prose; at least 60 needed for a proposal section)")
    if grade is None:
        problems.append("readability could not be computed")
    elif grade > max_grade:
        problems.append(f"Flesch-Kincaid grade {grade} is above {max_grade:g}; sentences are too long or dense")
    return {
        "pass": not problems,
        "score": grade,
        "details": {
            "flesch_kincaid_grade": grade,
            "flesch_reading_ease": metrics.get("flesch_reading_ease"),
            "gunning_fog": metrics.get("gunning_fog"),
            "word_count": words,
            "max_grade": max_grade,
            "problems": problems,
        },
    }


def _stems(text: str) -> set[str]:
    return {word[:5] for word in re.findall(r"[a-z]{4,}", normalize(text)) if word not in STOPWORDS}


def evaluate_relevance(content: str, key_aspects: list[str], open_questions: list[str]) -> dict[str, Any]:
    draft_stems = _stems(content)
    draft_numbers = numbers_in(content)
    missing: list[str] = []
    coverage: list[dict[str, Any]] = []
    for aspect in key_aspects:
        required = _stems(aspect)
        found = required & draft_stems
        ratio = len(found) / len(required) if required else 1.0
        missing_numbers = sorted(numbers_in(aspect) - draft_numbers)
        covered = ratio >= 0.6 and not missing_numbers
        coverage.append({"aspect": aspect, "keyword_coverage": round(ratio, 2), "missing_figures": missing_numbers})
        if not covered:
            missing.append(aspect)
    pending_ok = not open_questions or PENDING_HEADING in normalize(content)
    if not pending_ok:
        missing.append("Open questions from Part 1 are not listed under 'Information pending from the client'.")
    return {"pass": not missing, "missing_aspects": missing, "coverage": coverage}


def evaluate_compliance(content: str, ctx: dict[str, Any]) -> dict[str, Any]:
    violations = [violation for rule in RULES for violation in rule.check(content, ctx)]
    return {
        "pass": not violations,
        "rule_ids": [rule.rule_id for rule in RULES],
        "violations": violations,
    }


def feedback_for_generator(readability: dict, relevance: dict, compliance: dict) -> str:
    items: list[str] = []
    for violation in compliance["violations"]:
        items.append(f"[{violation['rule_id']}] {violation['message']} Fix: {violation['fix']}")
    coverage = {row["aspect"]: row for row in relevance.get("coverage", [])}
    for aspect in relevance["missing_aspects"]:
        row = coverage.get(aspect)
        detail = ""
        if row and row["missing_figures"]:
            detail = f" Include the figures {row['missing_figures']} from the RFP."
        items.append(f"[relevance] Address this RFP requirement explicitly: '{aspect}'.{detail}")
    for problem in readability["details"]["problems"]:
        items.append(f"[readability] Section is {problem}. Use shorter sentences (under 20 words) and plain words.")
    if not items:
        return ""
    return "Revise the section:\n" + "\n".join(f"{i}. {item}" for i, item in enumerate(items, 1))


def build_evaluation_result(
    *, department_id: str, iteration: int, readability: dict, relevance: dict, compliance: dict
) -> dict[str, Any]:
    overall = readability["pass"] and relevance["pass"] and compliance["pass"]
    return {
        "section_id": department_id,
        "department_id": department_id,
        "iteration": iteration,
        "readability": readability,
        "relevance": relevance,
        "compliance": compliance,
        "overall_pass": overall,
        "feedback_for_generator": "" if overall else feedback_for_generator(readability, relevance, compliance),
    }
