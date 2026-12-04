"""Deterministic reviser: fix a failed draft using its EvaluationResult.

Used by every generator on a retry when no LLM rewrite is available. Each
violation is patched where it occurs — offending lines are re-checked with the
same rule the evaluator used — and missing content is inserted from the KB, so
the next evaluation sees a genuinely different draft. Problems that need data
the generator does not have (e.g. an unknown client country) are left as-is
and end in needs_human_review.
"""

from __future__ import annotations

import re
from types import ModuleType
from typing import Any

from data.pipelines.rfp_intake.departments import COMMERCIAL_DIRECTOR
from data.pipelines.rfp_response import guidelines, knowledge
from data.pipelines.rfp_response.generators import common

MAX_SENTENCE_WORDS = 20


def _replace_lines(draft: str, check, ctx: dict[str, Any], replacement: list[str] | None) -> tuple[str, bool]:
    """Replace every line the rule flags. ``replacement`` is inserted once (or lines are dropped)."""
    out: list[str] = []
    changed = False
    for line in draft.splitlines():
        if line.strip() and check(line, ctx):
            if not changed and replacement:
                out.extend(replacement)
            changed = True
            continue
        out.append(line)
    return "\n".join(out), changed


def _insert_before_pending(draft: str, block: list[str]) -> str:
    lines = draft.rstrip("\n").splitlines()
    index = next((i for i, line in enumerate(lines) if line.strip() == common.PENDING_TITLE), len(lines))
    insert = ([""] if index and lines[index - 1].strip() else []) + block
    return "\n".join(lines[:index] + insert + lines[index:])


def _split_long_sentences(draft: str) -> str:
    def split(sentence: str) -> str:
        if len(sentence.split()) <= MAX_SENTENCE_WORDS:
            return sentence
        parts = re.split(r";\s+|,\s+(?:and|but|so|which)\s+|\s+—\s+", sentence, maxsplit=1)
        if len(parts) < 2:
            parts = re.split(r",\s+", sentence, maxsplit=1)
        if len(parts) < 2:
            return sentence
        first, rest = parts[0].rstrip(".") + ".", parts[1]
        return f"{first} {split(rest[:1].upper() + rest[1:])}"

    out = []
    for line in draft.splitlines():
        if line.strip().startswith(("|", "#")) or not line.strip():
            out.append(line)
            continue
        prefix = re.match(r"^\s*(?:[-*]\s+)?", line).group(0)
        body = line[len(prefix):]
        sentences = re.split(r"(?<=[.!?])\s+", body)
        out.append(prefix + " ".join(split(s) for s in sentences))
    return "\n".join(out)


def _template_blocks(department: ModuleType, ctx: dict[str, Any]) -> list[list[str]]:
    """The department's KB template split into '### ' blocks (real content to insert)."""
    blocks: list[list[str]] = []
    for line in department.template(ctx).splitlines():
        if line.startswith("### "):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    return [b + [""] for b in blocks if b[0].strip() != common.PENDING_TITLE]


def _cover_missing_aspects(draft: str, missing: list[str], ctx: dict[str, Any], department: ModuleType) -> str:
    from data.pipelines.rfp_response.evaluators import _stems

    blocks = _template_blocks(department, ctx)
    unmatched: list[str] = []
    for aspect in missing:
        wanted = _stems(aspect)
        best = max(blocks, key=lambda b: len(wanted & _stems("\n".join(b))), default=None)
        if best and wanted & _stems("\n".join(best)) and best[0] not in draft:
            draft = _insert_before_pending(draft, best)
        elif not best or not wanted & _stems("\n".join(best)):
            unmatched.append(aspect)
    if unmatched:
        draft = _insert_before_pending(draft, ["### Requirement coverage", ""] + [
            f"- {aspect.rstrip('.')}. {ctx['owner']} owns this commitment." for aspect in unmatched
        ] + [""])
    return draft


def revise(draft: str, evaluation: dict[str, Any], ctx: dict[str, Any], department: ModuleType) -> str:
    compliance_ctx = guidelines.compliance_context(ctx)
    violated = {v["rule_id"] for v in evaluation["compliance"]["violations"]}
    revised = draft

    if "brief-no-carrier-rates" in violated:
        revised, _ = _replace_lines(revised, guidelines.check_carrier_rates, compliance_ctx, [
            "TrackFlow never discloses the rates it negotiates with carriers; prices shown are final client prices.",
        ])
    if "brief-returns-min-48h" in violated:
        from data.pipelines.rfp_response.generators import reverse

        # Only the returns section restates the KB turnaround; elsewhere the promise is just removed.
        replacement = reverse.turnaround_lines() if ctx["department_id"] == "reverse" else None
        revised, _ = _replace_lines(revised, guidelines.check_returns_48h, compliance_ctx, replacement)
    if "kb-international-returns-manual" in violated:
        revised, _ = _replace_lines(revised, guidelines.check_international_returns, compliance_ctx, [
            f"International returns are handled manually and take {knowledge.returns_terms()['international_processing']}.",
        ])
    if "brief-currency-by-country" in violated and compliance_ctx["currency"]:
        expected = compliance_ctx["currency"]
        other_markers = guidelines.CURRENCY_MARKERS["EUR" if expected == "USD" else "USD"]

        def wrong_currency(line: str, _ctx: dict[str, Any]) -> bool:
            return any(re.search(marker, line.lower()) for marker in other_markers)

        revised, _ = _replace_lines(revised, wrong_currency, compliance_ctx, None)

    # Cover uncovered RFP aspects with the department's real KB blocks first...
    missing = [a for a in evaluation["relevance"]["missing_aspects"] if a in ctx.get("key_aspects", [])]
    if missing:
        revised = _cover_missing_aspects(revised, missing, ctx, department)

    # ...then re-check the rules on the current text and add only what is still missing.
    def still(check) -> bool:
        return bool(check(revised, compliance_ctx))

    if compliance_ctx["currency"] and still(guidelines.check_currency):
        revised = _insert_before_pending(revised, department.pricing_block(ctx))
    if still(guidelines.check_discount_table):
        revised = _insert_before_pending(revised, department.tier_table(ctx))
    if still(guidelines.check_ontime_sla):
        revised = _insert_before_pending(
            revised, ["### Service levels", ""] + common.ontime_commitment(ctx, department.SLA_SCOPE) + [""]
        )
    if still(guidelines.check_seasonal_sla):
        revised = _insert_before_pending(revised, [
            f"Delivery SLAs do not apply in high-demand periods ({knowledge.high_demand_period()}).", "",
        ])
    if still(guidelines.check_discount_approval):
        revised = _insert_before_pending(revised, [
            f"Any discount above 10% needs approval from {COMMERCIAL_DIRECTOR['name']}, our Commercial Director.", "",
        ])
    if ctx.get("open_questions") and common.PENDING_TITLE.lower() not in revised.lower():
        revised = revised.rstrip("\n") + "\n\n" + "\n".join(common.pending_block(ctx))
    if not evaluation["readability"]["pass"]:
        revised = _split_long_sentences(revised)
        if evaluation["readability"]["details"]["word_count"] < 60:
            # Too thin to be a proposal section: rebuild from the KB template, keeping nothing invented.
            revised = department.template(ctx)
    return revised.strip() + "\n"
