"""API tests for Part 2: drafting/evaluation from the Part 1 handoff, persisted results."""

from __future__ import annotations

from pathlib import Path

import pytest

from data.pipelines.rfp_response import runner as response_runner

SAMPLES = Path(__file__).resolve().parents[1] / "rfp-requests" / "trackflow"


@pytest.fixture(autouse=True)
def rfp_env(tmp_path, monkeypatch):
    monkeypatch.setenv("RFP_INTAKE_LLM", "off")
    monkeypatch.setenv("RFP_AUTO_DRAFT", "on")
    monkeypatch.setenv("RFP_RAW_DIR", str(tmp_path / "raw"))


def _upload(client, headers, sample: int) -> str:
    path = SAMPLES / f"trackflow-request-{sample}.pdf"
    response = client.post(
        "/api/rfp/tickets", files={"file": (path.name, path.read_bytes(), "application/pdf")}, headers=headers
    )
    assert response.status_code == 202
    return response.json()["ticket_id"]


def test_upload_flows_from_intake_into_evaluated_drafts(client, auth_headers):
    headers, _ = auth_headers
    ticket_id = _upload(client, headers, 2)
    detail = client.get(f"/api/rfp/tickets/{ticket_id}", headers=headers).json()

    assert (detail["status"], detail["stage"]) == ("under_evaluation", "approval_handoff_ready")
    assert detail["ready_for_drafting"] is False and detail["ready_for_approval"] is True
    for section in detail["sections"]:
        assert section["section_status"] == "passed" and section["iterations"] == 1
        assert section["draft_content"].startswith("## ")
        assert section["evaluation_results"]["overall_pass"] is True
        assert "USD" in section["draft_content"]
    assert set(detail["section_history"]) == {"warehouse", "lastmile"}

    handoff = client.get(f"/api/rfp/tickets/{ticket_id}/approval-handoff", headers=headers).json()
    assert handoff["contract"] == "trackflow.rfp_response.approval_handoff/v1"
    assert handoff["next_stage"] == "waiting_for_approval"
    assert [s["approver"] for s in handoff["sections"]] == ["Ana Whitfield", "Carlos Vega"]


def test_section_that_cannot_pass_is_kept_as_needs_human_review(client, auth_headers, manager_account):
    headers, _ = auth_headers
    ticket_id = _upload(client, headers, 3)  # carrier pitch → discarded, no client country
    url = f"/api/rfp/tickets/{ticket_id}/reprocess"
    assert client.post(url, json={"override_classification": True}, headers=manager_account["headers"]).status_code == 202

    detail = client.get(f"/api/rfp/tickets/{ticket_id}", headers=headers).json()
    assert detail["status"] == "needs_human_review"
    section = detail["sections"][0]
    assert (section["department_id"], section["section_status"], section["iterations"]) == ("lastmile", "needs_human_review", 3)
    violations = section["evaluation_results"]["compliance"]["violations"]
    assert violations[0]["rule_id"] == "brief-currency-by-country"
    assert len(detail["section_history"]["lastmile"]) == 3

    handoff = client.get(f"/api/rfp/tickets/{ticket_id}/approval-handoff", headers=headers).json()
    assert handoff["provisional_sections"] == ["lastmile"]
    assert handoff["sections"][0]["draft_content"] == section["draft_content"]


def test_drafting_starts_only_from_the_intake_handoff(client, auth_headers, monkeypatch):
    headers, _ = auth_headers
    monkeypatch.setenv("RFP_AUTO_DRAFT", "off")
    discarded = _upload(client, headers, 3)
    assert client.post(f"/api/rfp/tickets/{discarded}/draft", headers=headers).status_code == 409

    ticket_id = _upload(client, headers, 1)
    assert client.get(f"/api/rfp/tickets/{ticket_id}", headers=headers).json()["status"] == "intake_complete"
    assert client.post(f"/api/rfp/tickets/{ticket_id}/draft", headers=headers).json()["redraft"] is False
    detail = client.get(f"/api/rfp/tickets/{ticket_id}", headers=headers).json()
    assert detail["status"] == "under_evaluation"
    assert {s["department_id"] for s in detail["sections"]} == {"warehouse", "reverse"}


def test_drafting_crash_keeps_status_truthful_and_redraft_recovers(client, auth_headers, monkeypatch):
    headers, _ = auth_headers
    original = response_runner.run_response

    def crash(handoff, on_event=None, **_):
        on_event("warehouse", "drafting", {"iteration": 1})
        raise RuntimeError("LLM timeout")

    monkeypatch.setattr(response_runner, "run_response", crash)
    ticket_id = _upload(client, headers, 1)
    detail = client.get(f"/api/rfp/tickets/{ticket_id}", headers=headers).json()
    assert (detail["status"], detail["stage"]) == ("drafting", "failed")
    assert "LLM timeout" in detail["error"] and detail["ready_for_approval"] is False

    monkeypatch.setattr(response_runner, "run_response", original)
    assert client.post(f"/api/rfp/tickets/{ticket_id}/draft", headers=headers).json()["redraft"] is True
    assert client.get(f"/api/rfp/tickets/{ticket_id}", headers=headers).json()["status"] == "under_evaluation"
