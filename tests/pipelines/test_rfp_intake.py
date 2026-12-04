"""Unit tests for the RFP intake agents (Milestone 9 Part 1).

Runs the real MarkItDown conversion on the BRIEFING sample PDFs with the LLM
disabled, so every assertion is deterministic.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from data.pipelines.rfp_intake import classifier as classifier_module
from data.pipelines.rfp_intake import workers as workers_module
from data.pipelines.rfp_intake.classifier import classify_document
from data.pipelines.rfp_intake.conversion import pdf_to_markdown
from data.pipelines.rfp_intake.graph import run_intake
from data.pipelines.rfp_intake.metadata import extract_metadata
from data.pipelines.rfp_intake.orchestrator import orchestrate
from data.pipelines.rfp_intake.readability_metrics import compute_readability
from data.pipelines.rfp_intake.synthesizer import detect_conflicts
from data.pipelines.rfp_intake.text import numbers_in
from data.pipelines.rfp_intake.workers import run_worker

SAMPLES = Path(__file__).resolve().parents[2] / "rfp-requests" / "trackflow"


@pytest.fixture(autouse=True)
def rules_only(monkeypatch):
    monkeypatch.setenv("RFP_INTAKE_LLM", "off")


@pytest.fixture(scope="module")
def markdown():
    return {i: pdf_to_markdown(SAMPLES / f"trackflow-request-{i}.pdf") for i in (1, 2, 3)}


def _task(markdown_text: str, department_id: str) -> dict:
    plan = orchestrate(markdown_text, extract_metadata(markdown_text))
    return next(task for task in plan["tasks"] if task["department_id"] == department_id)


# --- Classifier agent -------------------------------------------------------

def test_classifier_accepts_formal_spanish_rfp(markdown):
    result = classify_document(markdown[1])
    assert result["is_rfp"] is True
    assert result["method"] == "rules"
    assert set(result["signals"]["services"]) == {"warehousing", "reverse_logistics"}


def test_classifier_accepts_informal_email_rfp(markdown):
    assert classify_document(markdown[2])["is_rfp"] is True


def test_classifier_rejects_inbound_carrier_rate_pitch(markdown):
    result = classify_document(markdown[3])
    assert result["is_rfp"] is False
    assert "vendor/carrier pitch" in result["reason"]
    assert result["signals"]["non_rfp"]


def test_classifier_rejects_proposal_request_for_services_trackflow_does_not_sell():
    text = "Request for Proposal: office cleaning services for our headquarters. Proposal due date: May 1, 2026."
    result = classify_document(text)
    assert result["is_rfp"] is False
    assert "none of TrackFlow's services" in result["reason"]


def test_classifier_prefers_valid_llm_verdict_and_keeps_rule_signals(markdown, monkeypatch):
    monkeypatch.setattr(
        classifier_module, "complete_json", lambda *_: {"is_rfp": False, "confidence": 0.9, "reason": "Pitch."}
    )
    result = classify_document(markdown[3])
    assert (result["method"], result["is_rfp"], result["rules_verdict"]) == ("llm", False, False)


def test_classifier_falls_back_to_rules_on_malformed_llm_answer(markdown, monkeypatch):
    monkeypatch.setattr(classifier_module, "complete_json", lambda *_: {"is_rfp": "maybe"})
    result = classify_document(markdown[2])
    assert result["method"] == "rules" and result["is_rfp"] is True


# --- Metadata + orchestrator -------------------------------------------------

def test_metadata_formal_rfp_spain_eur_without_last_mile(markdown):
    metadata = extract_metadata(markdown[1])
    assert metadata["client_name"] == "ModaViva, S.L."
    assert (metadata["client_country"], metadata["currency"]) == ("ES", "EUR")
    assert metadata["departments_needed"] == ["warehouse", "reverse"]
    assert metadata["monthly_volume"] is None
    assert metadata["deadline"] == "2026-08-28"
    assert metadata["extra"]["sku_count"] == 15000
    assert "last_mile" in metadata["extra"]["services_excluded"]


def test_metadata_informal_rfp_us_usd_with_volume(markdown):
    metadata = extract_metadata(markdown[2])
    assert metadata["client_name"] == "Luna Cosmetics"
    assert (metadata["client_country"], metadata["currency"]) == ("US", "USD")
    assert metadata["departments_needed"] == ["warehouse", "lastmile"]
    assert metadata["monthly_volume"] == 5000
    assert metadata["extra"]["contact"]["name"] == "Maya Chen"


def test_orchestrator_never_invents_departments_and_escalates_unowned_requests():
    text = (
        "Request for proposal. We need warehousing in Zaragoza, Spain and customs brokerage for imports. "
        "Proposal due date: May 1, 2026."
    )
    plan = orchestrate(text, extract_metadata(text))
    assert [task["department_id"] for task in plan["tasks"]] == ["warehouse"]
    assert plan["unassigned_requirements"][0]["requirement"] == "customs brokerage"
    assert plan["unassigned_requirements"][0]["escalate_to"] == "Miguel Torres"


def test_orchestrator_passes_only_relevant_extracts(markdown):
    reverse_task = _task(markdown[1], "reverse")
    assert reverse_task["extracts"]
    assert all("Evaluation" not in extract for extract in reverse_task["extracts"])
    assert reverse_task["shared_metadata"]["currency"] == "EUR"


# --- Worker agents -----------------------------------------------------------

def test_warehouse_worker_flags_missing_volume_instead_of_inventing(markdown):
    task = _task(markdown[1], "warehouse")
    result = run_worker(task)
    assert result["owner"] == "Ana Whitfield"
    assert any("15,000 SKUs" in aspect and "Zaragoza (ZGZ)" in aspect for aspect in result["key_aspects"])
    assert any("EUR" in aspect for aspect in result["key_aspects"])
    assert any("Monthly order volume is not stated" in q for q in result["open_questions"])
    assert "monthly_volume" not in result["facts"]
    source_numbers = numbers_in(" ".join(task["extracts"]) + str(task["shared_metadata"]))
    for aspect in result["key_aspects"]:
        assert numbers_in(aspect) <= source_numbers


def test_lastmile_worker_quotes_usd_volume_and_requires_sla(markdown):
    result = run_worker(_task(markdown[2], "lastmile"))
    assert result["owner"] == "Carlos Vega"
    assert result["facts"]["monthly_volume"] == 5000
    assert result["facts"]["carrier_selection_by_trackflow"] is True
    joined = " ".join(result["key_aspects"])
    assert "USD for ~5,000 orders/month" in joined
    assert "on-time delivery SLA (%)" in joined
    assert "never disclose negotiated carrier rates" in joined


def test_reverse_worker_never_promises_under_48_hours(markdown):
    result = run_worker(_task(markdown[1], "reverse"))
    assert result["owner"] == "Sofía Ramos"
    assert result["facts"]["return_flows"] == ["inspection", "refurbishment", "restock"]
    assert any("at least 48 hours" in aspect for aspect in result["key_aspects"])


def test_worker_drops_llm_aspects_with_invented_figures(markdown, monkeypatch):
    monkeypatch.setattr(
        workers_module,
        "complete_json",
        lambda *_: {"key_aspects": ["Quote storage for 800 pallets", "Plan 12,000 orders/month"], "open_questions": []},
    )
    result = run_worker(_task(markdown[1], "warehouse"))
    assert result["method"] == "rules"
    assert not any("800" in aspect or "12,000" in aspect for aspect in result["key_aspects"])


# --- Synthesizer, readability, graph -----------------------------------------

def test_synthesizer_surfaces_contradictory_worker_facts():
    results = [
        {"department_id": "warehouse", "facts": {"monthly_volume": 5000}},
        {"department_id": "lastmile", "facts": {"monthly_volume": 8000}},
    ]
    conflicts = detect_conflicts({"monthly_volume": 5000}, results)
    assert conflicts[0]["fact"] == "monthly_volume"
    assert "Miguel Torres" in conflicts[0]["resolution"]


def test_readability_metrics_flag_short_documents(markdown):
    metrics = compute_readability(markdown[3])
    assert metrics["low_confidence"] is True
    assert metrics["estimated_tokens"] > 0
    assert {"flesch_kincaid_grade", "gunning_fog", "flesch_reading_ease"} <= metrics.keys()


@pytest.mark.parametrize(
    ("sample", "status", "workers"),
    [
        (1, "intake_complete", ["worker:reverse", "worker:warehouse"]),
        (2, "intake_complete", ["worker:lastmile", "worker:warehouse"]),
        (3, "discarded", []),
    ],
)
def test_intake_graph_routes_briefing_samples(sample, status, workers):
    state = run_intake(pdf_path=str(SAMPLES / f"trackflow-request-{sample}.pdf"), ticket_id="t", rfp_id="RFP-T")
    assert state["status"] == status
    assert sorted(step for step in state["trace"] if step.startswith("worker:")) == workers
    if status == "intake_complete":
        assert state["handoff"]["ticket_id"] == "t"
        assert [d["department_id"] for d in state["handoff"]["departments"]] == [
            w.split(":")[1] for w in sorted(workers, key=["worker:warehouse", "worker:lastmile", "worker:reverse"].index)
        ]
    else:
        assert "metadata" not in state
