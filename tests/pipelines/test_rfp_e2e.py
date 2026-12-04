"""End-to-end integration test for Milestone 9 Parts 1→2→3.

Drives the full flow with a synthetic Part 1 handoff (no PDF/LLM needed),
Part 2 generation (via run_response, which uses real LLM generators), and
Part 3 approval graph with simulated human approvals (programmatic resume).

Per spec: "Ship a reproducible E2E path: fixture + script or integration test
that drives Part 3 with simulated approvals (programmatic resume/equivalent)."
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from data.pipelines.rfp_response.graph import run_response
from data.pipelines.rfp_approval.graph import (
    get_approval_state,
    run_approval,
    submit_approval,
)
from data.pipelines.rfp_intake.departments import COUNTRY_CURRENCY, DEPARTMENTS

SAMPLE_PDFS = Path(__file__).resolve().parents[2] / "rfp-requests" / "trackflow"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def checkpoint_db(tmp_path):
    """Isolated checkpoint database for the approval graph."""
    return str(tmp_path / "e2e_approval.sqlite")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _synthetic_part1_handoff(
    ticket_id: str = "e2e-test-1",
    client_name: str = "ModaViva",
    country: str = "Spain",
    services: list[str] | None = None,
    monthly_volume: int = 5000,
    currency: str | None = None,
) -> dict[str, Any]:
    """Build a synthetic Part 1 handoff (trackflow.rfp_intake.handoff/v1).

    This replaces what the intake graph would produce from a real PDF.
    """
    if services is None:
        services = ["warehousing", "returns"]
    dept_map = {
        "warehousing": "warehouse",
        "returns": "reverse",
        "last_mile": "lastmile",
        "last mile": "lastmile",
    }
    departments_needed = []
    for svc in services:
        mapped = dept_map.get(svc.lower(), None)
        if mapped and mapped not in departments_needed:
            departments_needed.append(mapped)

    if currency is None:
        currency = COUNTRY_CURRENCY.get(country, "USD")

    section_defs = []
    for dept_id in departments_needed:
        dept = DEPARTMENTS[dept_id]
        section_defs.append(
            {
                "department_id": dept_id,
                "department_name": dept.name,
                "owner": dept.owner,
                "key_aspects": [f"{dept.name} scope for {client_name}"],
                "open_questions": [],
                "facts": {},
                "worker_method": "llm",
            }
        )

    not_involved = []
    for dept_id, dept in DEPARTMENTS.items():
        if dept_id not in departments_needed:
            not_involved.append(
                {
                    "department_id": dept_id,
                    "department_name": dept.name,
                    "owner": dept.owner,
                    "reason": "Not in requested scope.",
                }
            )

    return {
        "contract": "trackflow.rfp_intake.handoff/v1",
        "ticket_id": ticket_id,
        "rfp_id": f"RFP-E2E-{ticket_id.upper()}",
        "status": "intake_complete",
        "next_stage": "drafting",
        "client": {"name": client_name, "country": country},
        "currency": currency,
        "services_requested": services,
        "monthly_volume": monthly_volume,
        "departments_needed": departments_needed,
        "metadata": {
            "client_name": client_name,
            "client_country": country,
            "currency": currency,
            "services_requested": services,
            "monthly_volume": monthly_volume,
            "readability": {"word_count": 1200, "estimated_tokens": 1800},
        },
        "sections": section_defs,
        "sales_summary": {
            "headline": f"{client_name} needs logistics support.",
            "not_involved": not_involved,
            "unassigned_requirements": [],
            "conflicts": [],
            "open_questions_for_client": [],
        },
        "generated_at": "2026-01-01T00:00:00+00:00",
    }


# ---------------------------------------------------------------------------
# E2E Tests
# ---------------------------------------------------------------------------


@pytest.mark.e2e
def test_e2e_happy_path_from_part1_handoff_to_final_document(checkpoint_db):
    """Full Parts 1→2→3: synthetic handoff through generation, approval, and final doc."""
    # --- Step 1: Part 2 generation from synthetic Part 1 handoff ---
    handoff = _synthetic_part1_handoff(ticket_id="e2e-happy", client_name="E2E Corp")
    part2_result = run_response(handoff)
    approval_handoff = part2_result["approval_handoff"]

    assert approval_handoff["contract"] == "trackflow.rfp_response.approval_handoff/v1"
    assert len(approval_handoff["sections"]) >= 1
    print(f"Part 2 generated {len(approval_handoff['sections'])} sections")
    print(f"  ticket status: {part2_result.get('status')}")

    # --- Step 2: Part 3 approval flow ---
    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": checkpoint_db}):
        # Start approval — should interrupt with status waiting_for_approval
        state = run_approval("e2e-happy", approval_handoff)
        assert state["status"] == "waiting_for_approval", (
            f"Expected waiting_for_approval, got {state['status']}"
        )
        print("Part 3 started — interrupted for human approval")
        print(f"  trace events: {len(state.get('trace', []))}")

        # Collect department IDs
        dept_ids = [s["department_id"] for s in state.get("sections", [])]
        print(f"  departments: {dept_ids}")

        # --- Step 3: Approve each department ---
        for dept_id in dept_ids:
            state = submit_approval("e2e-happy", dept_id, "approved")
            print(f"  Approved: {dept_id} — status={state['status']}")

        # After all approvals, status should be 'done'
        assert state["status"] == "done", f"Expected done, got {state['status']}"
        assert state["doc_content"] is not None, "Final document was not generated"

        # --- Step 4: Verify final document ---
        doc = state["doc_content"]
        assert "# Final Proposal" in doc, "Missing header in final doc"
        assert "**Client:** E2E Corp" in doc, "Missing client name in final doc"
        assert "**Status:** Approved" in doc, "Missing status in final doc"
        assert "Approved" in doc, "No section marked as approved"
        print("Final document verified ✓")
        print(f"  doc length: {len(doc)} chars")

        # --- Step 5: Verify traceability ---
        trace = state.get("trace", [])
        assert len(trace) >= 1, "Trace is empty"
        node_names = [t["node"] for t in trace]
        assert "route_to_approval" in node_names
        assert "arbitration" in node_names
        assert "check_approvals" in node_names
        assert "final_document" in node_names or node_names[-1] in (
            "final_document",
        ), f"final_document should be last (got {node_names})"
        print(f"Trace events: {len(trace)} — {node_names}")
        for t in trace:
            assert "timestamp" in t, f"Trace event missing timestamp: {t}"
            assert "node" in t, f"Trace event missing node name: {t}"

        # --- Step 6: Verify persisted state ---
        persisted = get_approval_state("e2e-happy")
        assert persisted is not None
        assert persisted["status"] == "done"
        print("Persisted state verified ✓")


@pytest.mark.e2e
def test_e2e_parallel_approval_no_blocking(checkpoint_db):
    """Parallellism: approve department B while department A is still interrupted."""
    handoff = _synthetic_part1_handoff(
        ticket_id="e2e-parallel", client_name="Parallel Inc", services=["warehousing", "last mile"]
    )
    part2_result = run_response(handoff)
    approval_handoff = part2_result["approval_handoff"]

    dept_ids = [s["department_id"] for s in approval_handoff["sections"]]
    assert len(dept_ids) >= 2, "Need at least 2 departments for this test"

    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": checkpoint_db}):
        run_approval("e2e-parallel", approval_handoff)

        # Approve the LAST department first (B before A)
        b_id = dept_ids[-1]
        a_id = dept_ids[0]

        state = submit_approval("e2e-parallel", b_id, "approved")
        sections = {s["department_id"]: s for s in state["sections"]}
        assert sections[b_id]["approval_status"] == "approved"
        assert sections[a_id]["approval_status"] == "pending"
        assert state["status"] == "waiting_for_approval"
        print(f"  Approved {b_id} first — A ({a_id}) still pending ✓")

        # Now approve the first one
        state = submit_approval("e2e-parallel", a_id, "approved")
        assert state["status"] == "done"
        assert state["doc_content"] is not None
        print(f"  Approved {a_id} — doc generated ✓")


@pytest.mark.e2e
def test_e2e_rejection_blocks_completion(checkpoint_db):
    """If a department rejects, the final document is not generated."""
    handoff = _synthetic_part1_handoff(
        ticket_id="e2e-reject", client_name="Reject Inc", services=["warehousing"]
    )
    part2_result = run_response(handoff)

    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": checkpoint_db}):
        run_approval("e2e-reject", part2_result["approval_handoff"])
        state = submit_approval("e2e-reject", "warehouse", "rejected")

        assert state["status"] != "done", "Should NOT be done after rejection"
        assert state["doc_content"] is None
        print("Rejected section correctly blocked final document ✓")


@pytest.mark.e2e
def test_e2e_traceability_on_approval_flow(checkpoint_db):
    """Every node execution logs agent, input, output, and timestamp."""
    handoff = _synthetic_part1_handoff(
        ticket_id="e2e-trace", client_name="Trace Co", services=["warehousing"]
    )
    part2_result = run_response(handoff)

    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": checkpoint_db}):
        state = run_approval("e2e-trace", part2_result["approval_handoff"])
        trace_before = state.get("trace", [])
        assert len(trace_before) >= 2

        state = submit_approval("e2e-trace", "warehouse", "approved")
        trace_after = state.get("trace", [])
        assert len(trace_after) > len(trace_before), "Trace should grow after resume"

        for t in trace_after:
            assert "node" in t
            assert "timestamp" in t
            assert "input_status" in t
            assert "output_status" in t

        print(f"Trace entries: {len(trace_after)} — all have required fields ✓")


@pytest.mark.e2e
def test_e2e_get_approval_state_persists(checkpoint_db):
    """Approval state can be queried independently across connections."""
    handoff = _synthetic_part1_handoff(ticket_id="e2e-state-persist")
    part2_result = run_response(handoff)

    with patch.dict(os.environ, {"RFP_APPROVAL_CHECKPOINT_DB": checkpoint_db}):
        run_approval("e2e-state-persist", part2_result["approval_handoff"])

        # New connection — should read persisted checkpoint
        state = get_approval_state("e2e-state-persist")
        assert state is not None
        assert state["status"] == "waiting_for_approval"
        print("State persisted and readable across connections ✓")