"""
Milestone 8 — Agent Memory and Self-Improvement
================================================
Persistent memory store for the TrackFlow support agent.

Architecture
------------
We use **SQLite** as the sole memory backend because:

1. **Structured episodic memory** — TrackFlow's memorable facts are inherently
   structured: carrier+country rules, recurring incident context summaries, and
   B2B client preferences.  SQLite tables with typed columns model these
   naturally without the overhead of a vector index or knowledge graph.

2. **No semantic vector search needed for core flow** — Every memory is a
   deliberate, human-verified correction or fact, not a vague similarity match.
   Retrieval is always by exact key (carrier+country, client name, incident
   topic) or by type + recency, which SQL indexes handle efficiently.

3. **Already a project dependency** — SQLite is used by the Incidents Manager
   and inventory tests, so there is no new infrastructure to install, configure,
   or operate.

4. **Separation from RAG** — This store lives at a different path and uses a
   different schema than the company knowledge base (Qdrant ``_knowledge/``
   collections).  No memory data ever touches the RAG store, preserving
   retrieval eval integrity and poison controls.

**Why not Redis?** — Redis would add an external service dependency (Docker,
credentials, port management) for what is fundamentally a single-user,
moderate-write-volume store.  SQLite's transaction semantics also make the
audit log straightforward to implement correctly.

**Why not a VectorDB (Qdrant) for episodic memory?** — The volume of memorable
facts per day is expected to be low (< 10).  Vector search is most valuable when
you don't know the exact key you're looking for — but in this domain, memories
are always anchored to a known carrier, client, or incident topic.  A simple
key-value or filtered table query suffices.

**Why not a knowledge graph?** — The relationships in TrackFlow memory are
shallow (carrier → country → rule, client → preference, incident → context).
A graph's edge-traversal power is not needed for two-level lookups.

What is stored
--------------
See M8P1 BRIEFING: carrier rules (by carrier + country), recurring incident
context, recurring B2B client preferences.

What is NEVER stored
--------------------
- B2C addresses or internal warehouse routes (physical security).
- Data from single, non-repeating package incidents.
- Information from active commercial contract negotiations.

These constraints are enforced both at self-evaluation time (before a proposal
is created) and at write time (MemoryStore.write_memory validates them).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

MEMORY_DB_PATH = Path(__file__).resolve().parent / "memory.db"

# ---------------------------------------------------------------------------
# Domain constants — match the BRIEFING restrictions
# ---------------------------------------------------------------------------

# Patterns that indicate sensitive data which must never be stored.
SENSITIVE_PATTERNS: list[str] = [
    # B2C addresses: "123 Main St", "742 Evergreen Terrace", "Calle Mayor 45", apartment specifics
    r"\b\d+\s+(?:[A-Za-z]+\s+)+(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Lane|Ln|Drive|Dr|Court|Ct|Circle|Cir|Way|Terrace|Ter|Place|Pl|Square|Sq)\b",
    r"\bCalle\s+\w+\s+\d+",
    r"\b(?:apt|unit|suite|departamento|piso|planta|letra)\s*\.?\s*\w+",
    # Warehouse routes or internal facility references
    r"\b(?:dock|loading bay|gate|entrance|warehouse\s+(?:door|section|zone|aisle))\s*\d*",
    # Tracking numbers — one-off package queries (e.g. TRK-98765-Z, 1Z999AA1)
    r"\b[A-Z]{2,4}[-\s]?\d{5,}(?:[-\s][A-Z0-9]+)?\b",
    # Contract negotiation language
    r"\b(?:negotiation|proposal|quote|pricing|commercial\s+offer|contract\s+draft)\b",
]

# Memory types aligned with BRIEFING's "what IS worth remembering"
MEMORY_TYPE = Literal["carrier_rule", "incident_context", "b2b_preference"]
MEMORY_TYPES: tuple[str, ...] = ("carrier_rule", "incident_context", "b2b_preference")

# Proposal outcomes
PROPOSAL_OUTCOME = Literal["approved", "rejected", "discarded_by_timeout", "edited"]
PROPOSAL_OUTCOMES: tuple[str, ...] = ("approved", "rejected", "discarded_by_timeout", "edited")

# Consolidation types
CONSOLIDATION_TYPE = Literal["dedup", "expire", "summarize"]
CONSOLIDATION_TYPES: tuple[str, ...] = ("dedup", "expire", "summarize")

# ---------------------------------------------------------------------------
# Schema / helpers
# ---------------------------------------------------------------------------

_MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_key TEXT NOT NULL,
    memory_type TEXT NOT NULL CHECK (memory_type IN ('carrier_rule', 'incident_context', 'b2b_preference')),
    content TEXT NOT NULL,
    carrier TEXT,
    country TEXT,
    client_name TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    access_count INTEGER NOT NULL DEFAULT 0,
    last_accessed_at TEXT,
    consolidated_group TEXT
);

CREATE TABLE IF NOT EXISTS memory_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    proposal_uuid TEXT UNIQUE NOT NULL,
    proposal_text TEXT NOT NULL,
    rationale TEXT,
    memory_type TEXT,
    memory_key TEXT,
    user_message TEXT,
    agent_response TEXT,
    outcome TEXT CHECK (outcome IN ('pending', 'approved', 'rejected', 'discarded_by_timeout', 'edited')),
    edited_proposal TEXT,
    classified_intent TEXT,
    classification_confidence TEXT CHECK (classification_confidence IN ('high', 'medium', 'low')),
    timestamp TEXT NOT NULL,
    resolved_at TEXT,
    session_id TEXT
);

CREATE TABLE IF NOT EXISTS consolidation_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    consolidation_type TEXT NOT NULL CHECK (consolidation_type IN ('dedup', 'expire', 'summarize', 'noop')),
    entries_affected INTEGER NOT NULL,
    details TEXT,
    ran_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_memory_type ON memory_entries(memory_type);
CREATE INDEX IF NOT EXISTS idx_memory_key ON memory_entries(memory_key);
CREATE INDEX IF NOT EXISTS idx_memory_carrier_country ON memory_entries(carrier, country);
CREATE INDEX IF NOT EXISTS idx_proposals_outcome ON memory_proposals(outcome);
CREATE INDEX IF NOT EXISTS idx_proposals_uuid ON memory_proposals(proposal_uuid);
CREATE INDEX IF NOT EXISTS idx_proposals_timestamp ON memory_proposals(timestamp);
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_no_sensitive_data(content: str, context: str = "memory") -> None:
    """Raise ValueError if *content* matches sensitive patterns.

    This is a fast regex guard, NOT a substitute for the self-evaluation
    step's semantic check.  Both layers must pass before a memory write.
    """
    import re

    for pattern in SENSITIVE_PATTERNS:
        if re.search(pattern, content, re.IGNORECASE):
            raise ValueError(
                f"Cannot store memory for '{context}': content matches a "
                f"sensitive-data pattern ({pattern!r}) that is forbidden by "
                f"company policy."
            )


# ---------------------------------------------------------------------------
# Connection management
# ---------------------------------------------------------------------------


@contextmanager
def connection() -> sqlite3.Connection:
    """Yield a ready-to-use SQLite connection to the memory database."""
    MEMORY_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(MEMORY_DB_PATH), timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    with db:
        # Create tables if they don't exist
        for statement in _MEMORY_SCHEMA.split(";"):
            stmt = statement.strip()
            if stmt:
                try:
                    db.execute(stmt)
                except sqlite3.OperationalError as exc:
                    logger.warning("Schema statement ignored: %s", exc)
        yield db
    db.close()


# ---------------------------------------------------------------------------
# MemoryStore
# ---------------------------------------------------------------------------


class MemoryStore:
    """Persistent, auditable memory store for the TrackFlow support agent.

    Usage (preferred)::

        store = MemoryStore()
        store.write_memory(...)
        store.read_memory(...)
    """

    # ------------------------------------------------------------------
    # Write
    # ------------------------------------------------------------------

    @staticmethod
    def write_memory(
        memory_key: str,
        memory_type: str,
        content: str,
        *,
        carrier: str | None = None,
        country: str | None = None,
        client_name: str | None = None,
    ) -> dict[str, Any]:
        """Insert or update a memory entry.

        Parameters
        ----------
        memory_key:
            Unique identifier, e.g. ``"carrier_rule:SEUR:Spain"``.
        memory_type:
            One of ``"carrier_rule"``, ``"incident_context"``, ``"b2b_preference"``.
        content:
            The memory text.
        carrier, country, client_name:
            Optional structured fields for filtered retrieval.

        Returns
        -------
        dict:
            The inserted/updated row.

        Raises
        ------
        ValueError:
            If content matches sensitive patterns or type is invalid.
        """
        if memory_type not in MEMORY_TYPES:
            raise ValueError(
                f"Invalid memory_type '{memory_type}'. Must be one of {MEMORY_TYPES}."
            )
        _validate_no_sensitive_data(content, context=memory_key)

        now = _now_iso()
        with connection() as db:
            existing = db.execute(
                "SELECT id FROM memory_entries WHERE memory_key = ?",
                (memory_key,),
            ).fetchone()

            if existing:
                db.execute(
                    "UPDATE memory_entries SET content = ?, updated_at = ?, "
                    "carrier = COALESCE(?, carrier), "
                    "country = COALESCE(?, country), "
                    "client_name = COALESCE(?, client_name) "
                    "WHERE id = ?",
                    (content, now, carrier, country, client_name, existing["id"]),
                )
            else:
                db.execute(
                    "INSERT INTO memory_entries "
                    "(memory_key, memory_type, content, carrier, country, "
                    " client_name, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (memory_key, memory_type, content, carrier, country,
                     client_name, now, now),
                )

            row = db.execute(
                "SELECT * FROM memory_entries WHERE memory_key = ?",
                (memory_key,),
            ).fetchone()
            return dict(row)

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------

    @staticmethod
    def read_memory(memory_key: str) -> dict[str, Any] | None:
        """Read a single memory entry by key and bump its access count.

        Returns None when the key does not exist.
        """
        now = _now_iso()
        with connection() as db:
            row = db.execute(
                "SELECT * FROM memory_entries WHERE memory_key = ?",
                (memory_key,),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                "UPDATE memory_entries SET access_count = access_count + 1, "
                "last_accessed_at = ? WHERE id = ?",
                (now, row["id"]),
                        )
            # Re-read to return the updated row
            row = db.execute(
                "SELECT * FROM memory_entries WHERE id = ?",
                (row["id"],),
            ).fetchone()
            return dict(row)

    @staticmethod
    def query_memories(
        *,
        memory_key: str | None = None,
        memory_type: str | None = None,
        carrier: str | None = None,
        country: str | None = None,
        client_name: str | None = None,
        search_text: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search memory entries with optional filters.

        All parameters are ANDed together.  When *search_text* is provided,
        a simple SQL `LIKE` match is performed on the content column
        (case-insensitive, prefix/anchor).
        """
        clauses: list[str] = []
        params: list[Any] = []
        if memory_key:
            clauses.append("memory_key = ?")
            params.append(memory_key)
        if memory_type:
            clauses.append("memory_type = ?")
            params.append(memory_type)
        if carrier:
            clauses.append("carrier = ?")
            params.append(carrier)
        if country:
            clauses.append("country = ?")
            params.append(country)
        if client_name:
            clauses.append("client_name = ?")
            params.append(client_name)
        if search_text:
            clauses.append("content LIKE ?")
            params.append(f"%{search_text}%")

        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        order = " ORDER BY updated_at DESC"

        with connection() as db:
            rows = db.execute(
                f"SELECT * FROM memory_entries{where}{order} LIMIT ?",
                params + [limit],
                    ).fetchall()
            # Bump access_count for returned entries
            for row in rows:
                db.execute(
                    "UPDATE memory_entries SET access_count = access_count + 1, "
                    "last_accessed_at = ? WHERE id = ?",
                    (_now_iso(), row["id"]),
                )
            # Re-fetch to get updated counts
            rows = db.execute(
                f"SELECT * FROM memory_entries{where}{order} LIMIT ?",
                params + [limit],
            ).fetchall()
            return [dict(row) for row in rows]

    @staticmethod
    def delete_memory(memory_key: str) -> bool:
        """Delete a memory entry. Returns True if a row was removed."""
        with connection() as db:
            cursor = db.execute(
                "DELETE FROM memory_entries WHERE memory_key = ?",
                (memory_key,),
            )
            return cursor.rowcount > 0

    @staticmethod
    def list_all() -> list[dict[str, Any]]:
        """Return all memory entries, ordered by most recently updated."""
        with connection() as db:
            rows = db.execute(
                "SELECT * FROM memory_entries ORDER BY updated_at DESC"
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Proposal audit log
    # ------------------------------------------------------------------

    @staticmethod
    def record_proposal(
        proposal_text: str,
        *,
        rationale: str | None = None,
        memory_type: str | None = None,
        memory_key: str | None = None,
        user_message: str | None = None,
        agent_response: str | None = None,
        session_id: str | None = None,
    ) -> str:
        """Record a new pending memory proposal.

        Returns the proposal UUID.
        """
        proposal_uuid = str(uuid.uuid4())
        now = _now_iso()
        with connection() as db:
            db.execute(
                "INSERT INTO memory_proposals "
                "(proposal_uuid, proposal_text, rationale, memory_type, "
                " memory_key, user_message, agent_response, outcome, "
                " classified_intent, timestamp) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (proposal_uuid, proposal_text, rationale, memory_type,
                                         memory_key, user_message, agent_response, 'pending', None, now),
            )
        return proposal_uuid

    @staticmethod
    def resolve_proposal(
        proposal_uuid: str,
        outcome: str,
        *,
        classified_intent: str | None = None,
        classification_confidence: str = "high",
        edited_proposal: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Mark a proposal as resolved with the given outcome.

        Returns the updated proposal row, or None if not found.
        """
        if outcome not in PROPOSAL_OUTCOMES:
            raise ValueError(f"Invalid outcome '{outcome}'.")
        if classification_confidence not in ("high", "medium", "low"):
            raise ValueError("classification_confidence must be high/medium/low.")

        now = _now_iso()
        with connection() as db:
            existing = db.execute(
                "SELECT * FROM memory_proposals WHERE proposal_uuid = ?",
                (proposal_uuid,),
            ).fetchone()
            if existing is None:
                return None
            if existing["outcome"] != "pending":
                raise ValueError(
                    f"Proposal {proposal_uuid} is already resolved "
                    f"(outcome={existing['outcome']})."
                )

            db.execute(
                "UPDATE memory_proposals SET outcome = ?, resolved_at = ?, "
                "classified_intent = ?, classification_confidence = ?, "
                "edited_proposal = COALESCE(?, edited_proposal), "
                "session_id = COALESCE(?, session_id) "
                "WHERE proposal_uuid = ?",
                (outcome, now, classified_intent, classification_confidence,
                 edited_proposal, session_id, proposal_uuid),
            )
            row = db.execute(
                "SELECT * FROM memory_proposals WHERE proposal_uuid = ?",
                (proposal_uuid,),
            ).fetchone()
            return dict(row)

    @staticmethod
    def get_pending_proposal() -> dict[str, Any] | None:
        """Return the oldest unresolved proposal, or None."""
        with connection() as db:
            row = db.execute(
                "SELECT * FROM memory_proposals WHERE outcome = 'pending' "
                "ORDER BY timestamp ASC LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def get_proposal(proposal_uuid: str) -> dict[str, Any] | None:
        """Return a specific proposal by UUID."""
        with connection() as db:
            row = db.execute(
                "SELECT * FROM memory_proposals WHERE proposal_uuid = ?",
                (proposal_uuid,),
            ).fetchone()
            return dict(row) if row else None

    @staticmethod
    def get_proposal_log(
        *,
        outcome: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return proposal audit log entries, newest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with connection() as db:
            rows = db.execute(
                f"SELECT * FROM memory_proposals{where} ORDER BY timestamp DESC LIMIT ?",
                params + [limit],
            ).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Consolidation
    # ------------------------------------------------------------------

    @staticmethod
    def consolidate(*, dry_run: bool = False) -> dict[str, Any]:
        """Run the full consolidation cycle and return a summary.

        Steps
        -----
        1. **Expire** — Remove entries older than 90 days with < 3 accesses.
        2. **Deduplicate** — Merge entries with the same ``memory_key``,
           keeping the most recently updated version.
        3. **Summarize** — For carrier_rule entries sharing carrier+country,
           merge them into one consolidated entry.

        Parameters
        ----------
        dry_run:
            If True, report what would be done without modifying data.

        Returns
        -------
        dict:
            Summary with counts per consolidation type.
        """
        summary: dict[str, int] = {"expired": 0, "deduped": 0, "summarized": 0}
        details: list[str] = []

        with connection() as db:
            # 1. Expire old, low-access entries
            stale = db.execute(
                "SELECT id, memory_key, access_count, created_at FROM memory_entries "
                "WHERE created_at < date('now', '-90 day') AND access_count < 3"
            ).fetchall()
            if not dry_run:
                for row in stale:
                    db.execute("DELETE FROM memory_entries WHERE id = ?", (row["id"],))
                    details.append(
                        f"Expired '{row['memory_key']}' "
                        f"(created={row['created_at']}, accesses={row['access_count']})"
                    )
            summary["expired"] = len(stale)

            # 2. Deduplicate — keep the row with the latest updated_at per key
            dupes = db.execute(
                "SELECT memory_key, COUNT(*) as cnt, MAX(updated_at) as latest "
                "FROM memory_entries GROUP BY memory_key HAVING cnt > 1"
            ).fetchall()
            deduped_count = 0
            for dupe in dupes:
                rows = db.execute(
                    "SELECT id, updated_at FROM memory_entries "
                    "WHERE memory_key = ? ORDER BY updated_at DESC",
                    (dupe["memory_key"],),
                ).fetchall()
                # Keep the first (most recent), delete the rest
                for row in rows[1:]:
                    if not dry_run:
                        db.execute("DELETE FROM memory_entries WHERE id = ?", (row["id"],))
                    deduped_count += 1
                    details.append(f"Deduped '{dupe['memory_key']}' (id={row['id']})")
            summary["deduped"] = deduped_count

            # 3. Summarize carrier rules sharing carrier+country
            groups = db.execute(
                "SELECT carrier, country, COUNT(*) as cnt, "
                "MAX(updated_at) as latest "
                "FROM memory_entries "
                "WHERE memory_type = 'carrier_rule' AND carrier IS NOT NULL "
                "GROUP BY carrier, country HAVING cnt > 1"
            ).fetchall()
            for group in groups:
                entries = db.execute(
                    "SELECT id, content, updated_at FROM memory_entries "
                    "WHERE memory_type = 'carrier_rule' "
                    "AND carrier = ? AND country = ? "
                    "ORDER BY updated_at DESC",
                    (group["carrier"], group["country"]),
                ).fetchall()
                # Merge contents: keep the most recent as the summary
                merged = "; ".join(
                    entry["content"] for entry in entries
                )
                if not dry_run:
                    # Update the first (most recent) with merged content
                    db.execute(
                        "UPDATE memory_entries SET content = ?, updated_at = ?, "
                        "consolidated_group = ? WHERE id = ?",
                        (merged, _now_iso(),
                         f"summarized:{group['carrier']}:{group['country']}",
                         entries[0]["id"]),
                    )
                    # Delete the others
                    for entry in entries[1:]:
                        db.execute(
                            "DELETE FROM memory_entries WHERE id = ?",
                            (entry["id"],),
                        )
                summary["summarized"] += len(entries) - 1
                details.append(
                    f"Summarized {len(entries)} entries for "
                    f"carrier={group['carrier']}, country={group['country']}"
                )

        # Log the consolidation run — one entry per operation type
        now = _now_iso()
        total = sum(summary.values())
        consolidated_types = [
            ("expire", summary["expired"]),
            ("dedup", summary["deduped"]),
            ("summarize", summary["summarized"]),
                ]
        with connection() as db:
            for ctype, affected in consolidated_types:
                if affected > 0:
                    type_details = [d for d in details if d.lower().startswith(ctype)]
                    db.execute(
                        "INSERT INTO consolidation_log "
                        "(consolidation_type, entries_affected, details, ran_at) "
                        "VALUES (?, ?, ?, ?)",
                        (ctype, affected, json.dumps(type_details), now),
                    )
            if total == 0:
                db.execute(
                    "INSERT INTO consolidation_log "
                    "(consolidation_type, entries_affected, details, ran_at) "
                    "VALUES (?, ?, ?, ?)",
                                            ("noop", 0, json.dumps(["No consolidation actions needed"]), now),
                )

        result: dict[str, Any] = {
            "dry_run": dry_run,
            "summary": summary,
            "total": total,
            "details": details,
        }
        return result

    @staticmethod
    def get_consolidation_log(limit: int = 20) -> list[dict[str, Any]]:
        """Return consolidation log entries, most recent first."""
        with connection() as db:
            rows = db.execute(
                "SELECT * FROM consolidation_log ORDER BY ran_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    @staticmethod
    def count() -> int:
        """Return the total number of stored memory entries."""
        with connection() as db:
            return db.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0]

    @staticmethod
    def stats() -> dict[str, Any]:
        """Return summary statistics about the memory store."""
        with connection() as db:
            total = db.execute("SELECT COUNT(*) FROM memory_entries").fetchone()[0]
            by_type = {
                row["memory_type"]: row["cnt"]
                for row in db.execute(
                    "SELECT memory_type, COUNT(*) as cnt FROM memory_entries "
                    "GROUP BY memory_type"
                ).fetchall()
            }
            proposals_total = db.execute(
                "SELECT COUNT(*) FROM memory_proposals"
            ).fetchone()[0]
            proposals_pending = db.execute(
                "SELECT COUNT(*) FROM memory_proposals WHERE outcome = 'pending'"
            ).fetchone()[0]
            return {
                "total_entries": total,
                "by_type": by_type,
                            "total_proposals": proposals_total,
                "proposals_pending": proposals_pending,
            }
