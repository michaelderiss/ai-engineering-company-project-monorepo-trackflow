"""API tests for RFP intake tickets: async upload, status lifecycle, handoff."""

from __future__ import annotations

from pathlib import Path

import pytest

from data.pipelines.rfp_intake import runner as runner_module

SAMPLES = Path(__file__).resolve().parents[1] / "rfp-requests" / "trackflow"


@pytest.fixture(autouse=True)
def rfp_env(tmp_path, monkeypatch):
    monkeypatch.setenv("RFP_INTAKE_LLM", "off")
    monkeypatch.setenv("RFP_AUTO_DRAFT", "off")  # Part 1 assertions stop at intake_complete
    monkeypatch.setenv("RFP_RAW_DIR", str(tmp_path / "raw"))


def _upload(client, headers, sample: int):
    path = SAMPLES / f"trackflow-request-{sample}.pdf"
    return client.post(
        "/api/rfp/tickets",
        files={"file": (path.name, path.read_bytes(), "application/pdf")},
        headers=headers,
    )


def test_upload_returns_202_then_ticket_reaches_intake_complete(client, auth_headers, tmp_path):
    headers, _ = auth_headers
    response = _upload(client, headers, 2)
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "analyzing"

    stored = list((tmp_path / "raw").glob("*.pdf"))
    assert len(stored) == 1 and stored[0].name.startswith(body["ticket_id"])

    detail = client.get(body["poll_url"], headers=headers).json()
    assert detail["status"] == "intake_complete"
    assert detail["ready_for_drafting"] is True
    assert detail["metadata"]["currency"] == "USD"
    assert detail["metadata"]["readability"]["estimated_tokens"] > 0
    assert {s["department_id"]: s["owner"] for s in detail["sections"]} == {
        "warehouse": "Ana Whitfield",
        "lastmile": "Carlos Vega",
    }
    handoff = client.get(f"/api/rfp/tickets/{body['ticket_id']}/handoff", headers=headers).json()
    assert handoff["ticket_id"] == body["ticket_id"] and handoff["next_stage"] == "drafting"


def test_non_rfp_is_discarded_without_affecting_other_tickets(client, auth_headers):
    headers, _ = auth_headers
    pitch = _upload(client, headers, 3).json()["ticket_id"]
    formal = _upload(client, headers, 1).json()["ticket_id"]

    statuses = {t["ticket_id"]: t["status"] for t in client.get("/api/rfp/tickets", headers=headers).json()}
    assert statuses == {pitch: "discarded", formal: "intake_complete"}
    discarded = client.get(f"/api/rfp/tickets/{pitch}", headers=headers).json()
    assert discarded["classification"]["is_rfp"] is False
    assert discarded["sections"] == []
    assert client.get(f"/api/rfp/tickets/{pitch}/handoff", headers=headers).status_code == 409


def test_upload_rejects_non_pdf(client, auth_headers):
    headers, _ = auth_headers
    response = client.post(
        "/api/rfp/tickets", files={"file": ("rfp.pdf", b"not a pdf", "application/pdf")}, headers=headers
    )
    assert response.status_code == 400


def test_pipeline_crash_keeps_ticket_truthful_and_retry_recovers(client, auth_headers, monkeypatch):
    headers, _ = auth_headers
    original = runner_module.run_intake

    def crash(**kwargs):
        kwargs["on_stage"]("classifying")
        raise RuntimeError("LLM timeout")

    monkeypatch.setattr(runner_module, "run_intake", crash)
    ticket_id = _upload(client, headers, 1).json()["ticket_id"]
    detail = client.get(f"/api/rfp/tickets/{ticket_id}", headers=headers).json()
    assert (detail["status"], detail["stage"]) == ("analyzing", "failed")
    assert "classifying" in detail["error"]

    monkeypatch.setattr(runner_module, "run_intake", original)
    assert client.post(f"/api/rfp/tickets/{ticket_id}/reprocess", headers=headers).status_code == 202
    assert client.get(f"/api/rfp/tickets/{ticket_id}", headers=headers).json()["status"] == "intake_complete"


def test_classifier_override_requires_manager(client, auth_headers, manager_account):
    headers, _ = auth_headers
    ticket_id = _upload(client, headers, 3).json()["ticket_id"]
    url = f"/api/rfp/tickets/{ticket_id}/reprocess"
    assert client.post(url, json={"override_classification": True}, headers=headers).status_code == 403

    assert client.post(url, json={"override_classification": True}, headers=manager_account["headers"]).status_code == 202
    detail = client.get(f"/api/rfp/tickets/{ticket_id}", headers=headers).json()
    assert detail["status"] == "intake_complete"
    assert detail["classification"]["overridden_by_human"] is True
