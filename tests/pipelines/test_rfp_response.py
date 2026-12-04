"""Unit tests for RFP response generation & evaluation (Milestone 9 Part 2).

Inputs are Part 1 routing handoffs built from the BRIEFING sample PDFs with the
LLM disabled, so generators/evaluators are deterministic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from data.pipelines.rfp_intake.graph import run_intake
from data.pipelines.rfp_response import generators
from data.pipelines.rfp_response.evaluators import (
    build_evaluation_result,
    evaluate_compliance,
    evaluate_readability,
    evaluate_relevance,
)
from data.pipelines.rfp_response.generators import common, lastmile, reverse, reviser, warehouse
from data.pipelines.rfp_response.graph import build_contexts, run_response
from data.pipelines.rfp_response.guidelines import compliance_context

SAMPLES = Path(__file__).resolve().parents[2] / "rfp-requests" / "trackflow"


@pytest.fixture(autouse=True)
def rules_only(monkeypatch):
    monkeypatch.setenv("RFP_INTAKE_LLM", "off")


@pytest.fixture(scope="module")
def handoffs():
    import os

    os.environ["RFP_INTAKE_LLM"] = "off"
    return {
        i: run_intake(pdf_path=str(SAMPLES / f"trackflow-request-{i}.pdf"), ticket_id=f"t{i}", rfp_id=f"RFP-{i}")["handoff"]
        for i in (1, 2)
    }


def _ctx(handoff: dict, department_id: str) -> dict:
    contexts, _ = build_contexts(handoff)
    return next(ctx for ctx in contexts if ctx["department_id"] == department_id)


def _evaluate(content: str, ctx: dict) -> dict:
    return build_evaluation_result(
        department_id=ctx["department_id"],
        iteration=1,
        readability=evaluate_readability(content),
        relevance=evaluate_relevance(content, ctx["key_aspects"], ctx["open_questions"]),
        compliance=evaluate_compliance(content, compliance_context(ctx)),
    )


# --- Generators (success) ----------------------------------------------------

def test_warehouse_generator_drafts_eur_section_from_kb_that_passes(handoffs):
    ctx = _ctx(handoffs[1], "warehouse")
    content = warehouse.generate(ctx)["content"]
    assert "Zaragoza (ZGZ)" in content and "15,000 SKUs" in content
    assert "€32.00" in content and "$" not in content
    assert "### Volume discount tiers" in content and "Miguel Torres" in content
    # ModaViva uses its own carrier, so the warehouse section carries the §5.2 SLA.
    assert ctx["owns_sla"] and "95% on-time" in content
    result = _evaluate(content, ctx)
    assert result["overall_pass"] is True
    assert result["feedback_for_generator"] == ""


def test_lastmile_generator_lists_carriers_without_their_negotiated_rates(handoffs):
    ctx = _ctx(handoffs[2], "lastmile")
    content = lastmile.generate(ctx)["content"]
    assert "UPS Ground" in content and "FedEx Ground" in content
    assert "Laser Ship" not in content  # suspended carrier
    assert not any(rate in content for rate in ("$7.45", "$7.90", "$6.10", "$14.20"))
    # Client list prices and shipment-based tiers come from the client rate card.
    assert "| Standard | 2–4 business days | Continental USA | $9.50 |" in content
    assert "| Monthly volume (shipments) |" in content and "5,000–9,999 | 3% off list price" in content
    assert "USD for about 5,000 orders per month" in content
    assert "November 15th through January 10th" in content
    assert _evaluate(content, ctx)["overall_pass"] is True


def test_reverse_generator_prices_returns_in_eur_with_return_tiers(handoffs):
    ctx = _ctx(handoffs[1], "reverse")
    content = reverse.generate(ctx)["content"]
    assert "| Returns processing | €7.55 |" in content
    assert "| Monthly volume (returns) |" in content
    assert "pallets" not in content
    assert _evaluate(content, ctx)["overall_pass"] is True


def test_evaluation_result_has_the_structured_shape(handoffs):
    ctx = _ctx(handoffs[1], "reverse")
    result = _evaluate(reverse.generate(ctx)["content"], ctx)
    assert set(result) >= {
        "section_id", "department_id", "readability", "relevance", "compliance", "overall_pass", "feedback_for_generator",
    }
    assert set(result["readability"]) >= {"pass", "score", "details"}
    assert set(result["relevance"]) >= {"pass", "missing_aspects"}
    assert set(result["compliance"]) >= {"pass", "rule_ids", "violations"}
    assert "brief-returns-min-48h" in result["compliance"]["rule_ids"]


# --- Evaluators (failures) ---------------------------------------------------

def test_generic_evaluation_failure_returns_actionable_feedback(handoffs):
    ctx = _ctx(handoffs[2], "warehouse")
    result = _evaluate("## Warehouse Operations\n\nWe can help with storage in USD.\n", ctx)
    assert result["overall_pass"] is False
    assert result["readability"]["pass"] is False
    assert result["relevance"]["pass"] is False
    assert any("5,000 orders/month" in aspect for aspect in result["relevance"]["missing_aspects"])
    feedback = result["feedback_for_generator"]
    assert "[relevance]" in feedback and "[readability]" in feedback
    assert "[brief-volume-discount-table]" in feedback  # warehouse owns the §5.4 table


def test_compliance_fails_when_draft_promises_returns_under_48_hours():
    """BRIEFING §5: no proposal may promise returns processing in under 48 hours."""
    draft = "Returns are processed within 24 hours of arrival at our Zaragoza warehouse, priced in EUR."
    result = evaluate_compliance(draft, {"department_id": "reverse", "currency": "EUR"})
    assert result["pass"] is False
    assert [v["rule_id"] for v in result["violations"]] == ["brief-returns-min-48h"]


def test_compliance_fails_when_draft_discloses_a_carrier_rate():
    """BRIEFING §5: never disclose negotiated rates with specific carriers."""
    draft = "We ship US orders with UPS Ground at $7.45 per shipment; the final price is in USD."
    result = evaluate_compliance(draft, {"department_id": "lastmile", "currency": "USD"})
    assert [v["rule_id"] for v in result["violations"]] == ["brief-no-carrier-rates"]


def test_compliance_fails_on_wrong_currency_for_client_country():
    draft = "Storage costs $45.00 per pallet per month."
    result = evaluate_compliance(draft, {"department_id": "warehouse", "currency": "EUR"})
    assert {v["rule_id"] for v in result["violations"]} == {"brief-currency-by-country"}


# --- Generator-evaluator loop --------------------------------------------------

def test_failed_section_goes_back_to_its_generator_with_feedback(handoffs, monkeypatch):
    received: list[str | None] = []

    def flaky(ctx, feedback=None, previous_draft=None, evaluation=None):
        received.append(feedback)
        content = warehouse.template(ctx)
        if feedback is None:
            content = content.replace("€", "$")  # first draft quotes the wrong currency
        return {"content": content, "method": "test"}

    monkeypatch.setitem(generators.GENERATORS, "warehouse", flaky)
    state = run_response(handoffs[1], iteration_limit=3)
    section = next(s for s in state["sections"] if s["department_id"] == "warehouse")
    assert section["section_status"] == "passed" and section["iterations"] == 2
    assert received[0] is None and "[brief-currency-by-country]" in received[1]
    assert state["status"] == "under_evaluation"


def test_iteration_limit_ships_last_draft_as_needs_human_review(handoffs, monkeypatch):
    calls = []

    def always_bad(ctx, feedback=None, previous_draft=None, evaluation=None):
        calls.append(1)
        return {"content": "Returns handled in 24 hours.", "method": "test"}

    monkeypatch.setitem(generators.GENERATORS, "reverse", always_bad)
    state = run_response(handoffs[1], iteration_limit=2)
    by_dept = {s["department_id"]: s for s in state["sections"]}
    assert len(calls) == 2
    assert state["status"] == "needs_human_review"
    reverse_section = by_dept["reverse"]
    assert reverse_section["section_status"] == "needs_human_review" and reverse_section["provisional"]
    assert reverse_section["draft_content"] == "Returns handled in 24 hours."
    assert reverse_section["evaluation_result"]["overall_pass"] is False
    # The other department is not blocked, and both ship in the Part 3 handoff.
    assert by_dept["warehouse"]["section_status"] == "passed"
    handoff = state["approval_handoff"]
    assert handoff["provisional_sections"] == ["reverse"]
    assert [s["department_id"] for s in handoff["sections"]] == ["warehouse", "reverse"]


def test_generator_revises_a_bad_draft_from_feedback_without_an_llm(handoffs, monkeypatch):
    """First draft (as an LLM might write it) breaks §5; the generator's reviser fixes it from the EvaluationResult."""
    bad = (
        "## Last Mile and Carrier Management\n"
        "We ship with UPS Ground at $7.45 per shipment and FedEx Ground at $7.90.\n"
        "Returns are processed within 24 hours.\n"
    )
    monkeypatch.setattr(common, "llm_draft", lambda ctx, feedback, prev: None if feedback else bad)
    state = run_response(handoffs[2], iteration_limit=3)
    section = next(s for s in state["sections"] if s["department_id"] == "lastmile")
    assert [h["generator_method"] for h in section["history"]] == ["llm", "revision"]
    first_feedback = section["history"][0]["feedback_for_generator"]
    assert "[brief-no-carrier-rates]" in first_feedback and "[brief-returns-min-48h]" in first_feedback
    assert section["section_status"] == "passed"
    revised = section["draft_content"]
    assert "$7.45" not in revised and "24 hours" not in revised
    assert "$9.50" in revised and "95% on-time" in revised


def test_reviser_cannot_invent_missing_client_country(handoffs):
    """Unfixable data gaps survive revision, so the loop ends in needs_human_review."""
    ctx = {**_ctx(handoffs[2], "lastmile"), "country": None, "currency": None}
    draft = lastmile.template(ctx)
    evaluation = _evaluate(draft, ctx)
    revised = reviser.revise(draft, evaluation, ctx, lastmile)
    assert _evaluate(revised, ctx)["compliance"]["violations"][0]["rule_id"] == "brief-currency-by-country"


def test_response_graph_rejects_unknown_handoff_contract():
    with pytest.raises(ValueError):
        run_response({"contract": "something-else", "departments": []})
