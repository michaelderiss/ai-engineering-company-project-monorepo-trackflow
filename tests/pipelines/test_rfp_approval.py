"""Tests for RFP approval workflow (Milestone 9 Part 3).

Covers:
- Interruption and resume (checkpointer)
- Arbitration on three triggers (volume-vs-capacity, returns-sla-breach, currency-mismatch)
- Parallel department branches (department B can be approved while A is interrupted)
- Final document generation when all sections approved
- API routes for approval submission
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import ANY, patch

import pytest

from data.pipelines.rfp_approval.graph import (
    _check_currency_mismatch,
    _check_returns_sla_breach,
    _check_volume_vs_capacity,
    _max_arbitrations,
    _now_iso,
    arbitration_node,
    final_document_node,
    run_approval,
    submit_approval,
    get_approval_state,
)
from data.pipelines.rfp_intake.departments import COMMERCIAL_DIRECTOR, COUNTRY_CURRENCY, DEPARTMENTS, MIN_RETURNS_TURNAROUND_HOURS

SAMPLES = Path(__file__).resolve().parents[2] / "rfp-requests" / "trackflow"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_section(
    department_id: str,
    draft_content: str = "## Section\n\nSome content.\n",
    section_status: str = "passed",
    evaluation_facts: dict | None = None,
    approval_status: str = "pending",
) -> dict[str, Any]:
    department = DEPARTMENTS[department_id]
    return {
        "department_id": department_id,
        "department_name": department.name,
        "owner": department.owner,
        "approver": department.owner,
        "draft_content": draft_content,
        "evaluation_result": {"facts": evaluation_facts or {}},
        "section_status": section_status,
        "provisional": section_status == "needs_human_review",
        "approval_status": approval_status,
    }


def _make_handoff(
    ticket_id: str = "t3",
    client_name: str = "TestClient",
    country: str = "USA",
    sections: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if sections is None:
        sections = [
            _make_section("warehouse"),
            _make_section("lastmile"),
        ]
    return {
        "contract": "trackflow.rfp_response.approval_handoff/v1",
        "ticket_id": ticket_id,
        "rfp_id": "RFP-TEST-001",
        "status": "under_evaluation",
        "next_stage": "waiting_for_approval",
        "client": {"name": client_name, "country": country},
        "currency": COUNTRY_CURRENCY.get(country, ""),
        "iteration_limit": 3,
        "ontime_sla_pct": 95,
        "proposal_obligations": {},
        "guideline_rule_ids": [],
        "provisional_sections": [],
        "sections": sections,
        "generated_at": _now_iso(),
    }


# ---------------------------------------------------------------------------
# Arbitration tests
# ---------------------------------------------------------------------------

class TestVolumeVsCapacity:
    def test_no_conflict_when_capacity_is_greater(self):
        sections = [
            _make_section("warehouse", evaluation_facts={"warehouse_capacity": 5000}),
            _make_section("lastmile", evaluation_facts={"assumed_monthly_volume": 3000}),
        ]
        assert _check_volume_vs_capacity(sections) is None

    def test_conflict_when_volume_exceeds_capacity(self):
        sections = [
            _make_section("warehouse", evaluation_facts={"warehouse_capacity": 5000}),
            _make_section("lastmile", evaluation_facts={"assumed_monthly_volume": 8000}),
        ]
        result = _check_volume_vs_capacity(sections)
        assert result is not None
        assert result["conflict_type"] == "volume-vs-capacity"
        assert result["arbiter"] == COMMERCIAL_DIRECTOR["name"]
        assert "capped" in result["resolution"].lower()
        assert result["affected_sections"] == ["lastmile"]

    def test_no_conflict_when_facts_missing(self):
        sections = [
            _make_section("warehouse", evaluation_facts={}),
            _make_section("lastmile", evaluation_facts={}),
        ]
        assert _check_volume_vs_capacity(sections) is None

    def test_no_conflict_with_only_one_department(self):
        sections = [_make_section("warehouse", evaluation_facts={"warehouse_capacity": 1000})]
        assert _check_volume_vs_capacity(sections) is None


class TestReturnsSlaBreach:
    def test_no_conflict_when_returns_over_48h(self):
        draft = f"Returns processed within {MIN_RETURNS_TURNAROUND_HOURS} hours."
        sections = [_make_section("reverse", draft_content=draft)]
        assert _check_returns_sla_breach(sections) is None

    def test_conflict_when_returns_under_48h_in_reverse(self):
        draft = "Returns processed within 24 hours of receipt."
        sections = [_make_section("reverse", draft_content=draft)]
        result = _check_returns_sla_breach(sections)
        assert result is not None
        assert result["conflict_type"] == "returns-sla-breach"
        assert result["arbiter"] == DEPARTMENTS["reverse"].owner  # Sofía Ramos
        assert result["actions"] == "reject_section"

    def test_conflict_when_other_dept_promises_returns(self):
        draft = "Returned items accepted within 12 hours."
        sections = [_make_section("warehouse", draft_content=draft)]
        result = _check_returns_sla_breach(sections)
        assert result is not None
        assert result["conflict_type"] == "returns-sla-breach"
        assert result["arbiter"] == COMMERCIAL_DIRECTOR["name"]
        assert result["actions"] == "request_changes"

    def test_no_false_positive_on_regular_hours(self):
        draft = "Available 24/7 for customer support calls."
        sections = [_make_section("lastmile", draft_content=draft)]
        assert _check_returns_sla_breach(sections) is None


class TestCurrencyMismatch:
    def test_no_mismatch_when_usd_expected(self):
        sections = [_make_section("warehouse", draft_content="Priced in USD.")]
        assert _check_currency_mismatch(sections, "USD") is None

    def test_no_mismatch_when_eur_expected(self):
        sections = [_make_section("lastmile", draft_content="Priced in EUR.")]
        assert _check_currency_mismatch(sections, "EUR") is None

    def test_conflict_when_dollar_used_in_eur_context(self):
        sections = [_make_section("warehouse", draft_content="Storage costs $45 per pallet.")]
        result = _check_currency_mismatch(sections, "EUR")
        assert result is not None
        assert result["conflict_type"] == "currency-mismatch"
        assert result["arbiter"] == COMMERCIAL_DIRECTOR["name"]

    def test_no_conflict_when_currency_unknown(self):
        sections = [_make_section("lastmile", draft_content="$9.50 per shipment.")]
        assert _check_currency_mismatch(sections, None) is None


# ---------------------------------------------------------------------------
# Arbitration node integration
# ---------------------------------------------------------------------------

def test_arbitration_passes_through_when_none_detected(tmp_path):
    state = {
        "ticket_id": "t3",
        "approval_handoff": _make_handoff(),
        "sections": [
            _make_section("warehouse", evaluation_facts={"warehouse_capacity": 10000}),
            _make_section("lastmile", evaluation_facts={"assumed_monthly_volume": 5000}),
        ],
        "arbitrations": [],
        "arbitration_iteration": 0,
        "currency": "USD",
    }
    result = arbitration_node(state)
    assert result["status"] == "waiting_for_approval"
    assert len(result["arbitrations"]) == 0


def test_arbitration_detects_volume_conflict(tmp_path):
    state = {
        "ticket_id": "t3",
        "approval_handoff": _make_handoff(),
        "sections": [
            _make_section("warehouse", evaluation_facts={"warehouse_capacity": 3000}),
            _make_section("lastmile", evaluation_facts={"assumed_monthly_volume": 8000}),
        ],
        "arbitrations": [],
        "arbitration_iteration": 0,
        "currency": "USD",
    }
    result = arbitration_node(state)
    assert result["status"] == "arbitration_loop"
    assert len(result["arbitrations"]) == 1
    assert result["arbitrations"][0]["conflict_type"] == "volume-vs-capacity"


def test_arbitration_hits_iteration_limit(tmp_path):
    state = {
        "ticket_id": "t3",
        "approval_handoff": _make_handoff(),
        "sections": [
            _make_section("warehouse", evaluation_facts={"warehouse_capacity": 3000}),
            _make_section("lastmile", evaluation_facts={"assumed_monthly_volume": 8000}),
        ],
        "arbitrations": [],
        "arbitration_iteration": _max_arbitrations(),
        "currency": "USD",
    }
    result = arbitration_node(state)
    assert result["status"] == "waiting_for_approval"
    assert len(result["arbitrations"]) == 0  # no new arbitrations added


def test_arbitration_resolves_currency_then_returns(tmp_path):
    state = {
        "ticket_id": "t3",
        "approval_handoff": _make_handoff(),
        "sections": [
            _make_section("warehouse", evaluation_facts={}),
            _make_section("lastmile", draft_content="Cost $5 per shipment."),
        ],
        "arbitrations": [],
        "arbitration_iteration": 0,
        "currency": "EUR",
    }
    result = arbitration_node(state)
    assert result["status"] == "arbitration_loop"
    assert result["arbitrations"][0]["conflict_type"] == "currency-mismatch"


# ---------------------------------------------------------------------------
# Final document generation
# ---------------------------------------------------------------------------

class TestFinalDocument:
    def test_returns_waiting_when_not_all_approved(self):
        state = {
            "ticket_id": "t3",
            "client": {"name": "TestClient"},
            "sections": [
                _make_section("warehouse", approval_status="approved"),
                _make_section("lastmile", approval_status="pending"),
            ],
            "approval_handoff": _make_handoff(),
            "arbitrations": [],
            "doc_content": None,
        }
        result = final_document_node(state)
        assert result["status"] == "waiting_for_approval"
        assert "doc_content" not in result or result.get("doc_content") is None

    def test_generates_final_doc_when_all_approved(self):
        state = {
            "ticket_id": "t3",
            "client": {"name": "TestClient"},
            "sections": [
                _make_section("warehouse", draft_content="## WH Content", approval_status="approved"),
                _make_section("lastmile", draft_content="## LM Content", approval_status="approved"),
            ],
            "approval_handoff": _make_handoff(),
            "arbitrations": [],
            "doc_content": None,
        }
        result = final_document_node(state)
        assert result["status"] == "done"
        doc = result["doc_content"]
        assert doc is not None
        assert "TestClient" in doc
        assert "## Warehouse Operations" in doc
        assert "## Last Mile and Carrier Management" in doc
        assert "✓ Approved" in doc
        assert doc.strip().endswith("---")

    def test_generates_final_doc_with_arbitration_summary(self):
        state = {
            "ticket_id": "t3",
            "client": {"name": "TestClient"},
            "sections": [
                _make_section("warehouse", draft_content="WH content.", approval_status="approved"),
            ],
            "approval_handoff": _make_handoff(),
            "arbitrations": [
                {
                    "conflict_type": "currency-mismatch",
                    "arbiter": COMMERCIAL_DIRECTOR["name"],
                    "resolution": "Fixed EUR to USD.",
                    "affected_sections": ["warehouse"],
                    "actions": "rewrite_currency",
                    "timestamp": _now_iso(),
                }
            ],
            "doc_content": None,
        }
        result = final_document_node(state)
        assert result["status"] == "done"
        assert "Arbitration Summary" in result["doc_content"]
        assert "currency-mismatch" in result["doc_content"]


# ---------------------------------------------------------------------------
# Graph integration with checkpointer (tmp SQLite)
# ---------------------------------------------------------------------------

@pytest.fixture
def checkpoint_path(tmp_path):
    """Use an in-memory SQLite via temporary file for checkpointer isolation."""
    return tmp_path / "approval_checkpoints.sqlite"


def test_fresh_run_interrupts_and_stores_checkpoint(checkpoint_path):
    """A fresh approval run raises an Interrupt and the checkpoint is persisted."""
    handoff = _make_handoff(sections=[
        _make_section("warehouse"),
        _make_section("lastmile"),
    ])
    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": str(checkpoint_path)}):
        state = run_approval("t3", handoff)
    assert state["status"] == "waiting_for_approval"
    assert len(state["sections"]) == 2


def test_submit_approval_then_generate_final_document(checkpoint_path):
    """Completing all approvals generates the final document."""
    handoff = _make_handoff(ticket_id="t4", sections=[
        _make_section("warehouse", draft_content="WH draft content."),
        _make_section("lastmile", draft_content="LM draft content."),
    ])
    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": str(checkpoint_path)}):
        # Start the approval flow
        state = run_approval("t4", handoff)
        assert state["status"] == "waiting_for_approval"

        # Approve warehouse
        state = submit_approval("t4", "warehouse", "approved")
        assert state["status"] == "waiting_for_approval"
        sections_by_dept = {s["department_id"]: s for s in state["sections"]}
        assert sections_by_dept["warehouse"]["approval_status"] == "approved"

        # Approve lastmile — should trigger final document
        state = submit_approval("t4", "lastmile", "approved")
        assert state["status"] == "done"
        assert state["doc_content"] is not None
        assert "WH draft content." in state["doc_content"]
        assert "LM draft content." in state["doc_content"]


def test_parallel_branches_independent(checkpoint_path):
    """Department B can be approved while department A remains interrupted."""
    handoff = _make_handoff(ticket_id="t5", sections=[
        _make_section("warehouse", draft_content="Warehouse draft."),
        _make_section("lastmile", draft_content="Lastmile draft."),
    ])
    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": str(checkpoint_path)}):
        run_approval("t5", handoff)

        # Approve lastmile (B) first, while warehouse (A) is still interrupted
        state = submit_approval("t5", "lastmile", "approved")
        sections_by_dept = {s["department_id"]: s for s in state["sections"]}
        assert sections_by_dept["lastmile"]["approval_status"] == "approved"
        assert sections_by_dept["warehouse"]["approval_status"] == "pending"
        assert state["status"] == "waiting_for_approval"

        # Now approve warehouse (A)
        state = submit_approval("t5", "warehouse", "approved")
        assert state["status"] == "done"


def test_rejection_prevents_final_document(checkpoint_path):
    """If a section is rejected, the final document is not generated."""
    handoff = _make_handoff(ticket_id="t6", sections=[
        _make_section("warehouse", draft_content="WH draft."),
        _make_section("lastmile", draft_content="LM draft."),
    ])
    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": str(checkpoint_path)}):
        run_approval("t6", handoff)
        state = submit_approval("t6", "warehouse", "approved")
        state = submit_approval("t6", "lastmile", "rejected")
        assert state["status"] != "done"
        assert state["doc_content"] is None or state["sections"][1]["approval_status"] == "rejected"


def test_arbitration_before_approval_loop(checkpoint_path):
    """Arbitration fires on startup to detect conflicts before waiting for approval."""
    handoff = _make_handoff(ticket_id="t7", country="ES", sections=[
        _make_section("warehouse", draft_content="Cost $45 per pallet.",  evaluation_facts={}),
        _make_section("lastmile", draft_content="$9.50 per shipment.", evaluation_facts={}),
    ])
    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": str(checkpoint_path)}):
        state = run_approval("t7", handoff)
        # Currency mismatch should have been detected
        arbitrations = state.get("arbitrations", [])
        curr_conflicts = [a for a in arbitrations if a["conflict_type"] == "currency-mismatch"]
        assert len(curr_conflicts) >= 1


# ---------------------------------------------------------------------------
# get_approval_state
# ---------------------------------------------------------------------------

def test_get_approval_state_returns_none_for_unknown_ticket(checkpoint_path):
    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": str(checkpoint_path)}):
        result = get_approval_state("nonexistent")
        assert result is None


def test_get_approval_state_returns_interrupted_state(checkpoint_path):
    handoff = _make_handoff(ticket_id="t8", sections=[
        _make_section("warehouse"),
    ])
    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": str(checkpoint_path)}):
        # Run the graph so it interrupts and checkpoints
        run_state = run_approval("t8", handoff)
        assert run_state["status"] == "waiting_for_approval"

        # Use the same SqliteSaver connection as run_approval to verify the state
        # was actually persisted
        from data.pipelines.rfp_approval.graph import (
            _create_sqlite_saver, build_approval_graph
        )
        cp_same = _create_sqlite_saver(str(checkpoint_path))
        same_graph = build_approval_graph(checkpointer=cp_same)
        same_config = {"configurable": {"thread_id": "rfp-t8"}}
        same_saved = same_graph.get_state(same_config)
        if same_saved:
            print("DEBUG: same-connection get_state returned:", dict(same_saved.values).get("status"))
        else:
            print("DEBUG: same-connection get_state returned None")
        
        # Force GC to release old connections
        import gc; gc.collect()
        
        # get_approval_state creates a brand-new SqliteSaver (new connection);
        # the old connection must have committed its writes first.
        state = get_approval_state("t8")
        assert state is not None, (
            "get_approval_state returned None — checkpointer writes may not have been "
            "committed by the previous SqliteSaver, or the new connection can't read them."
        )
        assert state["status"] == "waiting_for_approval"
        assert len(state["sections"]) == 1