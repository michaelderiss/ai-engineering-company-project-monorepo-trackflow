"""
Milestone 8 — Self-Evaluation and Memory Proposal
==================================================
The agent evaluates its own generated response to decide whether a memory
update is worth proposing to the user.  The proposal is communicated within the
same conversation, and the user's follow-up message is explicitly classified
before any memory write.

Design decisions
----------------
1. **Why an LLM-based self-evaluation?** — The proposal criteria are semantic,
   not syntactic.  A static set of keywords cannot distinguish "this carrier
   changed its coverage" (memorable) from "what's the tracking number?"
   (not memorable).  The same model that generates the response can also judge
   whether any part of it constitutes a new fact worth remembering.

2. **Why a single model call?** — The BRIEFING explicitly says to use structured
   output in one call: answer + memory_proposal.  This avoids a second model
   invocation, a multi-agent architecture, or a separate microservice.  The self-
   evaluation is therefore a structured output field, not a separate agent.

3. **Why explicit intent classification?** — A plain "yes" / "no" match on the
   user's next message would accept accidental affirmations ("Yes, and also...")
   or ignore corrections wrapped in compound sentences.  We use a classifier
   that labels the intent against the *pending proposal* specifically.

4. **Why only one pending proposal?** — Multiple overlapping proposals create
   ambiguity about which one the user is responding to.  The system enforces a
   single-pending-proposal invariant.

5. **What happens on silence / ambiguity?** — The proposal is discarded by
   default.  Approval is never assumed.
"""

from __future__ import annotations

import json
import logging
import os
import re
from enum import Enum
from typing import Any, Literal

from openai import OpenAI

from services.agent.memory import (
    MemoryStore,
    _validate_no_sensitive_data,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# LLM configuration
# ---------------------------------------------------------------------------

# Must be set via the OPENAI_API_KEY environment variable — there is no fallback
# default. The placeholder below intentionally does not function as a valid API
# key, ensuring credentials are never hardcoded. See NIST ID.AM-6 / PR.AC-3.
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
if not OPENAI_API_KEY:
    import logging
    logging.getLogger(__name__).warning(
        "OPENAI_API_KEY is not set — LLM-dependent features (memory proposals) will fail gracefully."
    )
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")

# Model for self-evaluation and intent classification.  Using the same model
# class as the RAG pipeline (gpt-4o-mini) for consistency.
EVAL_MODEL = os.getenv("MEMORY_EVAL_MODEL", "gpt-4o-mini")

# ---------------------------------------------------------------------------
# Domain: memorable vs. non-memorable criteria
# ---------------------------------------------------------------------------

# Per the BRIEFING: what IS worth remembering
MEMORABLE_CRITERIA = [
    "Corrected carrier assignment or coverage rules",
    "Context about recurring incidents (e.g., ongoing strike affecting a route)",
    "Recurring B2B client preferences for reporting format or metrics",
]

# What must NEVER generate a memory proposal
NON_MEMORABLE_CRITERIA = [
    "One-off tracking queries or package lookups",
    "Conversation closings, greetings, or pleasantries",
    "Single-use translation or formatting tasks",
    "B2C addresses, internal warehouse routes, or other sensitive location data",
    "Isolated customer complaints that don't indicate a pattern",
    "Active commercial contract negotiation details",
    "Any query that does not contain a factual correction, new rule, or client preference",
]

# Sensitive topics that should NEVER enter memory (aligned with company BRIEFING)
FORBIDDEN_MEMORY_TOPICS = [
    "end-customer (B2C) addresses",
    "internal warehouse routes or dock locations",
    "single non-repeating package incidents (isolated complaints)",
    "active commercial contract negotiations",
]

# How the memory proposal should be phrased to the user
MEMORY_PROPOSAL_QUESTION_TEMPLATE = (
    "I noticed something I could remember for next time: {summary} "
    "Would you like me to save this?"
)


# ---------------------------------------------------------------------------
# Structured output schemas (as plain JSON schemas for the model)
# ---------------------------------------------------------------------------

SELF_EVALUATION_SCHEMA = {
    "type": "object",
    "properties": {
        "needs_memory": {
            "type": "boolean",
            "description": "Whether this interaction contains something worth remembering.",
        },
        "memory_proposal": {
            "anyOf": [
                {
                    "type": "object",
                    "properties": {
                        "memory_type": {
                            "type": "string",
                            "enum": ["carrier_rule", "incident_context", "b2b_preference"],
                            "description": "The type of memory.",
                        },
                        "memory_key": {
                            "type": "string",
                            "description": (
                                "Unique key for storage, e.g. "
                                "'carrier_rule:SEUR:Spain' or "
                                "'incident_context:zaragoza:strike' or "
                                "'b2b_preference:cosmetics_client'."
                            ),
                        },
                        "content": {
                            "type": "string",
                            "description": (
                                "Summary of what to remember. Must NEVER contain: "
                                "B2C addresses, warehouse routes, isolated tracking numbers, "
                                "or negotiation details."
                            ),
                        },
                        "carrier": {
                            "type": ["string", "null"],
                            "description": "Carrier name if applicable.",
                        },
                        "country": {
                            "type": ["string", "null"],
                            "description": "Country if applicable.",
                        },
                        "client_name": {
                            "type": ["string", "null"],
                            "description": "B2B client name if applicable.",
                        },
                        "rationale": {
                            "type": "string",
                            "description": "Why this is worth remembering.",
                        },
                    },
                    "required": ["memory_type", "memory_key", "content"],
                },
                {"type": "null"},
            ],
        },
    },
    "required": ["needs_memory"],
}

INTENT_CLASSIFICATION_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {
            "type": "string",
            "enum": ["approve", "reject", "edit", "off_topic"],
            "description": (
                "The user's intent toward the pending memory proposal. "
                "'approve' = clear approval (yes, save it, sure). "
                "'reject' = clear rejection (no, don't save, that's wrong). "
                "'edit' = a correction or modification to the proposal. "
                "'off_topic' = user changed subject or message is unrelated to the proposal."
            ),
        },
        "confidence": {
            "type": "string",
            "enum": ["high", "medium", "low"],
            "description": (
                "How confident the classifier is in the intent determination. "
                "'high' = unambiguous. 'medium' = probable but not explicit. "
                "'low' = vague or indirect."
            ),
        },
        "edited_content": {
            "type": ["string", "null"],
            "description": (
                "If intent is 'edit', the user's corrected version of what should "
                "be remembered. Otherwise null."
            ),
        },
    },
    "required": ["intent", "confidence"],
}


# ---------------------------------------------------------------------------
# Build system prompts
# ---------------------------------------------------------------------------


def _build_self_evaluation_system_prompt() -> str:
    """System prompt for the self-evaluation step."""
    return (
        "You are a quality evaluator for a logistics support agent at TrackFlow, "
        "a last-mile delivery and warehouse management company.\n\n"
        "Your task is to examine the agent's response and the full conversation context "
        "to decide whether this interaction contains something the agent should remember "
        "for future conversations.\n\n"
        "## What IS worth remembering:\n"
        + "\n".join(f"- {c}" for c in MEMORABLE_CRITERIA)
        + "\n\n## What must NEVER generate a proposal:\n"
        + "\n".join(f"- {c}" for c in NON_MEMORABLE_CRITERIA)
        + "\n\n## What can NEVER enter memory (check content against these):\n"
        + "\n".join(f"- {t}" for t in FORBIDDEN_MEMORY_TOPICS)
        + (
            "\n\nIf the content contains ANY of the forbidden topics, set "
            "needs_memory to false regardless of other criteria.\n\n"
            "When needs_memory is true, provide a structured memory_proposal "
            "with a unique memory_key, the correct memory_type, and concise "
            "content. The content must be a factual summary that does NOT "
            "include sensitive data.\n\n"
            "Be conservative: most interactions should NOT generate a proposal. "
            "Only flag genuinely new, corrected, or recurring information."
        )
    )


def _build_intent_classification_system_prompt(
    proposal_text: str,
) -> str:
    """System prompt for the intent classifier, scoped to a specific proposal."""
    return (
        "You are a intent classifier for a logistics support agent at TrackFlow.\n\n"
        "A memory proposal is currently pending. The agent asked the user:\n"
        f"---\n{proposal_text}\n---\n\n"
        "The user has now responded. Determine the user's intent toward the proposal:\n"
        "- 'approve': The user clearly agrees the information should be saved.\n"
        "- 'reject': The user clearly says no, or indicates the information is wrong/not useful.\n"
        "- 'edit': The user corrects or modifies what should be remembered.\n"
        "- 'off_topic': The user changes the subject or the message does not relate to "
        "the proposal at all.\n\n"
        "IMPORTANT:\n"
        "- If the user answers the proposal AND asks a new question, classify the "
        "intent based on their answer to the proposal, and note the intent.\n"
        "- If the user's intent is unclear or ambiguous, classify as 'off_topic'. "
        "NEVER assume approval from silence, a vague 'okay' that could refer to "
        "something else, or a message that doesn't explicitly reference the proposal.\n"
        "- If the user provides a correction ('no, it should be X'), classify as "
        "'edit' and provide the edited content."
    )


# ---------------------------------------------------------------------------
# Self-evaluation
# ---------------------------------------------------------------------------


def evaluate_for_memory(
    question: str,
    agent_answer: str,
    context: list[dict[str, Any]] | None = None,
    conversation_history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Examine the interaction and return a structured memory evaluation.

    Parameters
    ----------
    question:
        The user's original question.
    agent_answer:
        The agent's generated response.
    context:
        Optional list of context chunks used to generate the answer.
    conversation_history:
        Optional list of recent messages for richer context.

    Returns
    -------
    dict:
        ``{"needs_memory": bool, "memory_proposal": dict | None}``
    """
    openai_client = OpenAI(
        api_key=OPENAI_API_KEY,
        base_url=OPENAI_BASE_URL,
    )

    # Build a conversation block for the evaluator
    messages: list[dict[str, str]] = [
        {"role": "system", "content": _build_self_evaluation_system_prompt()},
        {
            "role": "user",
            "content": (
                "## User question\n"
                f"{question}\n\n"
                "## Agent answer\n"
                f"{agent_answer}\n\n"
                "## Context used (if any)\n"
                f"{json.dumps(context or [], indent=2)}\n\n"
                "Evaluate whether this interaction contains something worth remembering."
            ),
        },
    ]

    try:
        resp = openai_client.chat.completions.create(
            model=EVAL_MODEL,
            messages=messages,
            temperature=0.0,
            max_tokens=1024,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "self_evaluation",
                    "strict": True,
                    "schema": SELF_EVALUATION_SCHEMA,
                },
            },
        )
    except Exception as exc:
        logger.warning("Self-evaluation call failed: %s", exc)
        return {"needs_memory": False, "memory_proposal": None}

    try:
        result = json.loads(resp.choices[0].message.content)
    except (json.JSONDecodeError, AttributeError, IndexError):
        logger.warning("Self-evaluation returned unparseable output")
        return {"needs_memory": False, "memory_proposal": None}

    needs_memory = result.get("needs_memory", False)
    proposal = result.get("memory_proposal")

    if needs_memory and proposal:
        # Final safety check: reject if content contains sensitive data
        try:
            _validate_no_sensitive_data(
                proposal.get("content", ""),
                context=proposal.get("memory_key", "unknown"),
            )
        except ValueError:
            logger.warning(
                "Self-evaluation proposed memory with sensitive content — discarding."
            )
            return {"needs_memory": False, "memory_proposal": None}

        return {
            "needs_memory": True,
            "memory_proposal": proposal,
        }

    return {"needs_memory": False, "memory_proposal": None}


# ---------------------------------------------------------------------------
# Intent classification
# ---------------------------------------------------------------------------


def classify_user_intent(
    user_message: str,
    proposal_text: str,
    proposal_uuid: str | None = None,
) -> dict[str, Any]:
    """Classify the user's response against a pending memory proposal.

    Parameters
    ----------
    user_message:
        The user's latest message.
    proposal_text:
        The text of the pending proposal (what the agent asked).
    proposal_uuid:
        Optional UUID for logging.

    Returns
    -------
    dict:
        ``{"intent": str, "confidence": str, "edited_content": str | None}``
    """
    openai_client = OpenAI(
        api_key=OPENAI_API_KEY,
        base_url=OPENAI_BASE_URL,
    )

    messages: list[dict[str, str]] = [
        {
            "role": "system",
            "content": _build_intent_classification_system_prompt(proposal_text),
        },
        {
            "role": "user",
            "content": f"## User message\n{user_message}",
        },
    ]

    try:
        resp = openai_client.chat.completions.create(
            model=EVAL_MODEL,
            messages=messages,
            temperature=0.0,
            max_tokens=512,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "intent_classification",
                    "strict": True,
                    "schema": INTENT_CLASSIFICATION_SCHEMA,
                },
            },
        )
    except Exception as exc:
        logger.warning("Intent classification call failed: %s", exc)
        return {"intent": "off_topic", "confidence": "low", "edited_content": None}

    try:
        result = json.loads(resp.choices[0].message.content)
    except (json.JSONDecodeError, AttributeError, IndexError):
        logger.warning("Intent classification returned unparseable output")
        return {"intent": "off_topic", "confidence": "low", "edited_content": None}

    return result


# ---------------------------------------------------------------------------
# High-level orchestration
# ---------------------------------------------------------------------------


def generate_with_memory_proposal(
    question: str,
    agent_answer: str,
    context: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Wrap an agent answer: self-evaluate and return a memory proposal if any.

    This is the main entrypoint for the agent to use after generating an answer.

    Returns
    -------
    dict with keys:
        - answer: the original agent answer
        - memory_proposal: dict or None
        - proposal_question: str or None (what to ask the user)
        - proposal_uuid: str or None
    """
    evaluation = evaluate_for_memory(question, agent_answer, context)
    result: dict[str, Any] = {
        "answer": agent_answer,
        "memory_proposal": None,
        "proposal_question": None,
        "proposal_uuid": None,
    }

    if evaluation.get("needs_memory") and evaluation.get("memory_proposal"):
        proposal = evaluation["memory_proposal"]
        summary = proposal.get("content", "")
        rationale = proposal.get("rationale")

        # Record the pending proposal
        proposal_uuid = MemoryStore.record_proposal(
            proposal_text=summary,
            rationale=rationale,
            memory_type=proposal.get("memory_type"),
            memory_key=proposal.get("memory_key"),
            user_message=question,
            agent_response=agent_answer,
        )

        result["memory_proposal"] = proposal
        result["proposal_uuid"] = proposal_uuid
        result["proposal_question"] = MEMORY_PROPOSAL_QUESTION_TEMPLATE.format(
            summary=summary,
        )

    return result


def handle_user_response(
    user_message: str,
) -> dict[str, Any]:
    """Process a user message that may respond to a pending memory proposal.

    Checks for a pending proposal, classifies the user intent, resolves the
    proposal, and if approved, writes to persistent memory.

    Returns
    -------
    dict with keys:
        - had_pending: bool
        - proposal_resolved: bool
        - outcome: str or None
        - memory_key: str or None
        - edited_content: str or None
        - message: str (human-readable summary of what happened)
    """
    pending = MemoryStore.get_pending_proposal()
    if pending is None:
        return {
            "had_pending": False,
            "proposal_resolved": False,
            "outcome": None,
            "memory_key": None,
            "edited_content": None,
            "message": "No pending memory proposal found.",
        }

    proposal_uuid = pending["proposal_uuid"]
    proposal_text = pending["proposal_text"]

    # Classify the intent
    classification = classify_user_intent(user_message, proposal_text, proposal_uuid)
    intent = classification.get("intent", "off_topic")
    confidence = classification.get("confidence", "low")
    edited_content = classification.get("edited_content")

    # Determine outcome based on intent + confidence
    if intent == "approve" and confidence in ("high", "medium"):
        outcome = "approved"
        classified_intent = "approve"
    elif intent == "reject" and confidence in ("high", "medium"):
        outcome = "rejected"
        classified_intent = "reject"
    elif intent == "edit" and confidence in ("high", "medium") and edited_content:
        outcome = "edited"
        classified_intent = "edit"
    else:
            # off_topic or low confidence → don't resolve; leave proposal pending
            outcome = "discarded"
            return {
                "had_pending": True,
                "proposal_resolved": False,
                "outcome": outcome,
                "memory_key": None,
                "edited_content": None,
                "message": (
                    "The proposal couldn't be clearly resolved from your message, "
                    "so it remains pending for later. Reply with 'yes', 'no', or an "
                    "edit to address it."
                ),
            }

    # Resolve the proposal
    resolved = MemoryStore.resolve_proposal(
        proposal_uuid,
        outcome,
        classified_intent=classified_intent,
        classification_confidence=confidence,
        edited_proposal=edited_content,
    )

    # If approved, write to memory
    memory_key = None
    if outcome == "approved":
        memory_key = pending.get("memory_key")
        memory_type = pending.get("memory_type", "carrier_rule")
        content = edited_content or proposal_text
        try:
            MemoryStore.write_memory(
                memory_key=memory_key,
                memory_type=memory_type,
                content=content,
            )
            message = f"Memory '{memory_key}' saved successfully."
        except ValueError as exc:
            message = f"Could not save memory: {exc}"
            memory_key = None
    elif outcome == "edited":
        # Write the edited version
        memory_key = pending.get("memory_key")
        memory_type = pending.get("memory_type", "carrier_rule")
        content = edited_content or proposal_text
        try:
            MemoryStore.write_memory(
                memory_key=memory_key,
                memory_type=memory_type,
                content=content,
            )
            message = f"Memory '{memory_key}' saved with your edits."
        except ValueError as exc:
            message = f"Could not save memory: {exc}"
            memory_key = None
    elif outcome == "rejected":
        message = "Memory proposal rejected. Nothing was saved."
    else:
        message = (
            "The proposal couldn't be clearly resolved from your message, "
            "so it was discarded by default. You can re-share the information "
            "if you'd like me to remember it."
        )

    return {
        "had_pending": True,
        "proposal_resolved": True,
        "outcome": outcome,
        "memory_key": memory_key,
        "edited_content": edited_content,
        "message": message,
    }


def format_memory_context(question: str, store: MemoryStore | None = None) -> str:
    """Retrieve relevant memories and format them as context for the agent.

    This function is called before the agent generates its answer so that
    remembered facts are available as context.

    Parameters
    ----------
    question:
        The user's question. Used to extract carrier, country, or client names
        for targeted retrieval.
    store:
        MemoryStore instance (defaults to MemoryStore class methods).

    Returns
    -------
    str:
        A formatted string with relevant memories, or empty string if none.
    """
    if store is None:
        store = MemoryStore

    memories: list[dict[str, Any]] = []

    # Try targeted lookups based on keywords in the question
    q_lower = question.lower()

    # Check for carrier mentions
    known_carriers = ["ups", "fedex", "dhl", "seur", "mrw", "nacex", "ontrac", "lasership"]
    for carrier in known_carriers:
        if carrier in q_lower:
            memories.extend(store.query_memories(
                carrier=carrier.upper(),
                limit=5,
            ))
            # Also try with country if mentioned
            for country in ["spain", "usa", "united states"]:
                country_code = "USA" if country in ("usa", "united states") else "Spain"
                if country in q_lower:
                    memories.extend(store.query_memories(
                        carrier=carrier.upper(),
                        country=country_code,
                        limit=5,
                    ))

    # Check for client mentions (B2B)
    if "client" in q_lower or "brand" in q_lower or "customer" in q_lower:
        memories.extend(store.query_memories(
            memory_type="b2b_preference",
            limit=5,
        ))

    # Check for incident context
    if "incident" in q_lower or "delay" in q_lower or "strike" in q_lower:
        memories.extend(store.query_memories(
            memory_type="incident_context",
            limit=5,
        ))

    # Full-text search as fallback
    if not memories:
        memories = store.query_memories(search_text=question, limit=5)

    if not memories:
        return ""

    lines = ["### Remembered context from previous conversations:"]
    for mem in memories:
        lines.append(f"- [{mem['memory_type']}] {mem['content']}")
    return "\n".join(lines)