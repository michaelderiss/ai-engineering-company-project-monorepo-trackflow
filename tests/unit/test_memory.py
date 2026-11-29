"""Unit tests for the agent memory system.

MemoryStore uses all @staticmethod methods and a module-level MEMORY_DB_PATH.
Tests monkeypatch MEMORY_DB_PATH to use a temporary database.

memory_proposal functions return plain dicts (not pydantic models) and call
openai_client.chat.completions.create with response_format (not
beta.chat.completions.parse).
"""

import json
import tempfile
import time
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _temp_memory_db():
    """Point MEMORY_DB_PATH at a temporary file for the duration of each test."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        db_path = tmp.name
    import services.agent.memory as mem_mod

    original = mem_mod.MEMORY_DB_PATH
    mem_mod.MEMORY_DB_PATH = Path(db_path)
    yield
    mem_mod.MEMORY_DB_PATH = original
    try:
        Path(db_path).unlink(missing_ok=True)
    except PermissionError:
        pass


@pytest.fixture
def store():
    """Convenience reference to the MemoryStore class (all static methods)."""
    from services.agent.memory import MemoryStore
    return MemoryStore


# ===================================================================
# MemoryStore CRUD
# ===================================================================

class TestMemoryStoreCRUD:

    def test_write_and_read(self, store):
        result = store.write_memory(
            memory_key="carrier_rule:fedex:la",
            memory_type="carrier_rule",
            content='{"zone": "LA", "rule": "No weekend deliveries"}',
            carrier="FedEx",
            country="US",
        )
        assert result["memory_key"] == "carrier_rule:fedex:la"
        assert result["memory_type"] == "carrier_rule"
        assert result["carrier"] == "FedEx"
        assert result["country"] == "US"
        assert result["access_count"] == 0

        entry = store.read_memory("carrier_rule:fedex:la")
        assert entry is not None
        assert entry["memory_key"] == "carrier_rule:fedex:la"

    def test_read_missing(self, store):
        assert store.read_memory("nonexistent-key") is None

    def test_write_updates_existing_key(self, store):
        store.write_memory("dup_key", "carrier_rule", "v1")
        store.write_memory("dup_key", "carrier_rule", "v2")
        entries = store.query_memories(memory_key="dup_key")
        assert len(entries) == 1
        assert entries[0]["content"] == "v2"

    def test_query_by_carrier(self, store):
        store.write_memory("k1", "carrier_rule", "c1", carrier="FedEx")
        store.write_memory("k2", "carrier_rule", "c2", carrier="UPS")
        results = store.query_memories(carrier="FedEx")
        assert len(results) == 1
        assert results[0]["carrier"] == "FedEx"

    def test_query_by_country(self, store):
        store.write_memory("k1", "carrier_rule", "c1", country="US")
        store.write_memory("k2", "carrier_rule", "c2", country="ES")
        results = store.query_memories(country="ES")
        assert len(results) == 1

    def test_query_by_type(self, store):
        store.write_memory("k1", "carrier_rule", "c1")
        store.write_memory("k2", "b2b_preference", "c2")
        results = store.query_memories(memory_type="b2b_preference")
        assert len(results) == 1

    def test_query_search_text(self, store):
        store.write_memory("k1", "carrier_rule", "No weekend deliveries to LA")
        store.write_memory("k2", "carrier_rule", "Signature required for B2B")
        results = store.query_memories(search_text="weekend")
        assert len(results) == 1

    def test_delete_memory(self, store):
        store.write_memory("del_key", "carrier_rule", "content")
        assert store.delete_memory("del_key") is True
        assert store.read_memory("del_key") is None

    def test_delete_missing(self, store):
        assert store.delete_memory("no-such-key") is False

    def test_list_all(self, store):
        store.write_memory("a", "carrier_rule", "a")
        store.write_memory("b", "carrier_rule", "b")
        entries = store.list_all()
        assert len(entries) == 2

    def test_invalid_type_raises(self, store):
        with pytest.raises(ValueError, match="Invalid memory_type"):
            store.write_memory("bad", "unknown_type", "content")


# ===================================================================
# MemoryStore — sensitive data guard
# ===================================================================

class TestSensitiveDataGuard:

    SENSITIVE_CONTENTS = [
        "Client lives at 742 Evergreen Terrace",
        "Tracking number: TRK-98765-Z",
    ]

    @pytest.mark.parametrize("bad_content", SENSITIVE_CONTENTS)
    def test_rejects_sensitive_content(self, store, bad_content):
        with pytest.raises(ValueError, match="sensitive-data"):
            store.write_memory("test", "carrier_rule", bad_content)

    SAFE_CONTENTS = [
        "Carrier prefers morning deliveries in LA zone",
        "B2B client Acme Corp requires signature confirmation",
        "Incident IN-2024-0421 resolved by rerouting",
    ]

    @pytest.mark.parametrize("safe_content", SAFE_CONTENTS)
    def test_allows_safe_content(self, store, safe_content):
        result = store.write_memory("safe_test", "carrier_rule", safe_content)
        assert result["content"] == safe_content


# ===================================================================
# MemoryStore — proposal audit log
# ===================================================================

class TestProposalAuditLog:

    def test_record_and_get_pending(self, store):
        pid = store.record_proposal(
            proposal_text="Weekend deliveries OK in LA",
            rationale="User stated new rule",
            memory_type="carrier_rule",
            user_message="FedEx now does Saturday deliveries in LA",
        )
        assert isinstance(pid, str)

        pending = store.get_pending_proposal()
        assert pending is not None
        assert pending["proposal_uuid"] == pid
        assert pending["outcome"] == "pending"

    def test_resolve_proposal(self, store):
        pid = store.record_proposal("rule 1", memory_type="carrier_rule")
        resolved = store.resolve_proposal(pid, "approved")
        assert resolved is not None
        assert resolved["outcome"] == "approved"
        log = store.get_proposal_log()
        assert len(log) == 1
        assert log[0]["outcome"] == "approved"

    def test_get_proposal_log_filtered(self, store):
        p1 = store.record_proposal("rule a", memory_type="carrier_rule")
        p2 = store.record_proposal("rule b", memory_type="carrier_rule")
        store.resolve_proposal(p1, "approved")
        store.resolve_proposal(p2, "rejected")
        approved = store.get_proposal_log(outcome="approved")
        assert len(approved) == 1
        assert approved[0]["proposal_uuid"] == p1


# ===================================================================
# MemoryStore — consolidation
# ===================================================================

class TestConsolidation:

    def test_consolidate_runs_safely(self, store):
        store.write_memory("k1", "carrier_rule", "rule 1")
        result = store.consolidate()
        assert "summary" in result
        assert "dry_run" in result

    def test_dedup_keeps_latest(self, store):
        # write_memory is an upsert (UNIQUE on memory_key), so we must
        # insert duplicate rows directly via SQL to test dedup logic.
        from services.agent.memory import connection, _now_iso

        now = _now_iso()
        with connection() as db:
            db.execute(
                "INSERT INTO memory_entries "
                "(memory_key, memory_type, content, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("dup_key", "carrier_rule", "old version", now, now),
            )
            db.execute(
                "INSERT INTO memory_entries "
                "(memory_key, memory_type, content, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                    ("dup_key", "carrier_rule", "new version", now, "2099-01-01T00:00:00"),
            )
        result = store.consolidate(dry_run=False)
        assert result["summary"]["deduped"] >= 1
        remaining = store.query_memories(memory_key="dup_key")
        assert len(remaining) == 1
        assert remaining[0]["content"] == "new version"

    def test_consolidation_log(self, store):
        store.consolidate()
        log = store.get_consolidation_log()
        assert len(log) >= 1

    def test_stats(self, store):
        store.write_memory("k1", "carrier_rule", "r1")
        store.write_memory("k2", "b2b_preference", "pref1")
        s = store.stats()
        assert s["total_entries"] == 2
        assert s["by_type"]["carrier_rule"] == 1
        assert s["by_type"]["b2b_preference"] == 1
        assert s["total_proposals"] == 0


# ===================================================================
# MemoryStore — access_count
# ===================================================================

class TestAccessCount:

    def test_read_increments_count(self, store):
        store.write_memory("ac_key", "carrier_rule", "data")
        store.read_memory("ac_key")
        entry = store.read_memory("ac_key")
        assert entry["access_count"] == 2

    def test_query_increments_count(self, store):
        store.write_memory("ac_q", "carrier_rule", "data")
        results = store.query_memories(memory_key="ac_q")
        assert results[0]["access_count"] == 1


# ===================================================================
# Helper: mock the OpenAI create call used by memory_proposal
# ===================================================================

def _mock_openai_response(content_dict: dict) -> MagicMock:
    """Build a mock that simulates openai_client.chat.completions.create()."""
    mock_message = MagicMock(spec=["content"])
    mock_message.content = json.dumps(content_dict)

    mock_choice = MagicMock(spec=["message"])
    mock_choice.message = mock_message

    mock_usage = MagicMock()
    mock_usage.completion_tokens = 50
    mock_usage.prompt_tokens = 100

    mock_response = MagicMock(spec=["choices", "usage"])
    mock_response.choices = [mock_choice]
    mock_response.usage = mock_usage
    return mock_response


# ===================================================================
# MemoryProposal — evaluate_for_memory
# ===================================================================

class TestEvaluateForMemory:

    def test_evaluates_memorable(self):
        from services.agent.memory_proposal import evaluate_for_memory

        mock_eval = {
            "needs_memory": True,
            "memory_proposal": {
                "memory_type": "carrier_rule",
                "memory_key": "carrier_rule:fedex:la",
                "content": "FedEx Saturday deliveries in LA",
                "carrier": "FedEx",
                "country": "US",
                "rationale": "User stated new weekend rule",
            },
        }

        with patch(
            "services.agent.memory_proposal.OpenAI",
        ) as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_eval
            )
            MockOpenAI.return_value = mock_client

            result = evaluate_for_memory(
                question="FedEx now does Saturday deliveries in LA",
                agent_answer="Noted, that's a change to carrier rules.",
            )

        assert result is not None
        assert result["needs_memory"] is True
        assert result["memory_proposal"]["memory_type"] == "carrier_rule"

    def test_rejects_non_memorable(self):
        from services.agent.memory_proposal import evaluate_for_memory

        mock_eval = {"needs_memory": False, "memory_proposal": None}

        with patch(
            "services.agent.memory_proposal.OpenAI",
        ) as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_eval
            )
            MockOpenAI.return_value = mock_client

            result = evaluate_for_memory(
                question="Hello, how are you?",
                agent_answer="I'm doing well! How can I help?",
            )

        assert result["needs_memory"] is False

    def test_handles_api_failure_gracefully(self):
        from services.agent.memory_proposal import evaluate_for_memory

        with patch(
            "services.agent.memory_proposal.OpenAI",
        ) as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.side_effect = Exception("API error")
            MockOpenAI.return_value = mock_client

            result = evaluate_for_memory(
                question="Hello",
                agent_answer="Hi there",
            )

        assert result["needs_memory"] is False
        assert result["memory_proposal"] is None


# ===================================================================
# MemoryProposal — classify_user_intent
# ===================================================================

class TestClassifyUserIntent:

    def test_approve_intent(self):
        from services.agent.memory_proposal import classify_user_intent

        mock_intent = {
            "intent": "approve",
            "confidence": "high",
            "edited_content": None,
        }

        with patch("services.agent.memory_proposal.OpenAI") as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_intent
            )
            MockOpenAI.return_value = mock_client

            intent = classify_user_intent(
                user_message="yes, save that",
                proposal_text="test content",
                proposal_uuid="abc-123",
            )

        assert intent["intent"] == "approve"
        assert intent["confidence"] == "high"

    def test_reject_intent(self):
        from services.agent.memory_proposal import classify_user_intent

        mock_intent = {
            "intent": "reject",
            "confidence": "high",
            "edited_content": None,
        }

        with patch("services.agent.memory_proposal.OpenAI") as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_intent
            )
            MockOpenAI.return_value = mock_client

            intent = classify_user_intent(
                user_message="no thanks",
                proposal_text="test",
            )

        assert intent["intent"] == "reject"

    def test_edit_intent(self):
        from services.agent.memory_proposal import classify_user_intent

        mock_intent = {
            "intent": "edit",
            "confidence": "high",
            "edited_content": "Saturday mornings only",
        }

        with patch("services.agent.memory_proposal.OpenAI") as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_intent
            )
            MockOpenAI.return_value = mock_client

            intent = classify_user_intent(
                user_message="Actually it's mornings only",
                proposal_text="Saturday deliveries all day",
            )

        assert intent["intent"] == "edit"
        assert intent["edited_content"] == "Saturday mornings only"

    def test_off_topic(self):
        from services.agent.memory_proposal import classify_user_intent

        mock_intent = {
            "intent": "off_topic",
            "confidence": "low",
            "edited_content": None,
        }

        with patch("services.agent.memory_proposal.OpenAI") as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_intent
            )
            MockOpenAI.return_value = mock_client

            intent = classify_user_intent(
                user_message="What's the weather?",
                proposal_text="test",
            )

        assert intent["intent"] == "off_topic"


# ===================================================================
# MemoryProposal — generate_with_memory_proposal
# ===================================================================

class TestGenerateWithMemoryProposal:

    def test_generates_proposal_for_memorable(self, store):
        from services.agent.memory_proposal import generate_with_memory_proposal

        mock_eval = {
            "needs_memory": True,
            "memory_proposal": {
                "memory_type": "carrier_rule",
                "memory_key": "carrier_rule:fedex:la",
                "content": "FedEx Saturday deliveries in LA",
                "carrier": "FedEx",
                "country": "US",
                "rationale": "User stated new weekend rule",
            },
        }

        with patch("services.agent.memory_proposal.OpenAI") as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_eval
            )
            MockOpenAI.return_value = mock_client

            result = generate_with_memory_proposal(
                question="FedEx now delivers on Saturdays in LA",
                agent_answer="Noted the change.",
            )

        assert result is not None
        assert result["memory_proposal"] is not None
        assert result["proposal_uuid"] is not None
        assert result["proposal_question"] is not None
        assert "remember" in result["proposal_question"].lower()

        # Verify the proposal was recorded
        pending = store.get_pending_proposal()
        assert pending is not None
        assert pending["proposal_uuid"] == result["proposal_uuid"]

    def test_no_proposal_for_greeting(self, store):
        from services.agent.memory_proposal import generate_with_memory_proposal

        mock_eval = {"needs_memory": False, "memory_proposal": None}

        with patch("services.agent.memory_proposal.OpenAI") as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_eval
            )
            MockOpenAI.return_value = mock_client

            result = generate_with_memory_proposal(
                question="Hi there!",
                agent_answer="Hello! How can I help?",
            )

        assert result["memory_proposal"] is None
        assert result["proposal_uuid"] is None


# ===================================================================
# MemoryProposal — handle_user_response
# ===================================================================

class TestHandleUserResponse:

    def test_approve_writes_memory(self, store):
        from services.agent.memory_proposal import handle_user_response

        pid = store.record_proposal(
            proposal_text="FedEx Saturday deliveries in LA",
            rationale="User stated new weekend rule",
            memory_type="carrier_rule",
            memory_key="carrier_rule:fedex:la",
            user_message="FedEx now delivers on Saturdays in LA",
        )

        mock_intent = {
            "intent": "approve",
            "confidence": "high",
            "edited_content": None,
        }

        with patch("services.agent.memory_proposal.OpenAI") as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_intent
            )
            MockOpenAI.return_value = mock_client

            result = handle_user_response(
                user_message="yes please save that",
            )

        assert result["had_pending"] is True
        assert result["outcome"] == "approved"

        # Memory should exist now
        entries = store.query_memories(memory_type="carrier_rule")
        assert len(entries) >= 1

        # Proposal should no longer be pending
        pending = store.get_pending_proposal()
        assert pending is None

    def test_reject_does_not_write(self, store):
        from services.agent.memory_proposal import handle_user_response

        store.record_proposal(
            proposal_text="some rule",
            memory_type="carrier_rule",
        )

        mock_intent = {
            "intent": "reject",
            "confidence": "high",
            "edited_content": None,
        }

        with patch("services.agent.memory_proposal.OpenAI") as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_intent
            )
            MockOpenAI.return_value = mock_client

            result = handle_user_response(user_message="no thanks")

        assert result["outcome"] == "rejected"
        # No memory entries created
        entries = store.list_all()
        assert len(entries) == 0

    def test_edit_writes_modified_content(self, store):
        from services.agent.memory_proposal import handle_user_response

        store.record_proposal(
            proposal_text="Saturday deliveries all day",
            memory_type="carrier_rule",
                memory_key="carrier_rule:fedex:saturday",
        )

        mock_intent = {
            "intent": "edit",
            "confidence": "high",
            "edited_content": "Saturday mornings only",
        }

        with patch("services.agent.memory_proposal.OpenAI") as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_intent
            )
            MockOpenAI.return_value = mock_client

            result = handle_user_response(
                user_message="Actually it's just mornings",
            )

        assert result["outcome"] == "edited"
        entries = store.query_memories(memory_type="carrier_rule")
        assert len(entries) == 1
        assert "mornings" in entries[0]["content"]

    def test_off_topic_discards_and_keeps_pending(self, store):
        from services.agent.memory_proposal import handle_user_response

        pid = store.record_proposal(
            proposal_text="some rule",
            memory_type="carrier_rule",
        )

        mock_intent = {
            "intent": "off_topic",
            "confidence": "low",
            "edited_content": None,
        }

        with patch("services.agent.memory_proposal.OpenAI") as MockOpenAI:
            mock_client = MagicMock()
            mock_client.chat.completions.create.return_value = _mock_openai_response(
                mock_intent
            )
            MockOpenAI.return_value = mock_client

            result = handle_user_response(
                user_message="What's the weather?",
            )

        assert result["outcome"] == "discarded"
        # Proposal stays pending
        pending = store.get_pending_proposal()
        assert pending is not None
        assert pending["proposal_uuid"] == pid

    def test_no_pending_proposal(self, store):
        from services.agent.memory_proposal import handle_user_response

        result = handle_user_response(
            user_message="yes please!",
        )

        assert result["had_pending"] is False
        assert result["outcome"] is None

    def test_already_resolved_proposal(self, store):
        from services.agent.memory_proposal import handle_user_response

        pid = store.record_proposal("some rule", memory_type="carrier_rule")
        store.resolve_proposal(pid, "approved")

        result = handle_user_response(user_message="yes")

        assert result["had_pending"] is False
        assert result["outcome"] is None