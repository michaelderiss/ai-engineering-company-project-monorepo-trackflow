"""Guardrails for TrackFlow's first-line CX agent (Milestone 8 Part 2).

Each failure mode gets its own deterministic layer:

* Security  - instruction-override / jailbreak detection, session-based order
  authorization, isolation of RAG/tool/memory text, memory-poisoning filter,
  system-prompt leak detection.
* Content   - personal-use refusal, small-talk / general-logistics redirect,
  sensitive-data requests, US-vs-Spain policy mixing, sensitive-data redaction
  in model output.
* Structural - empty, oversized, or malformed model output.

Every block, redirect, sanitization, or redaction is recorded with its failure
type so ``get_summary()`` can report how often each guardrail fired.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from services.agent.prompts import PROMPT_CANARY
from services.agent.session import COUNTRY_NAMES, CustomerSession

logger = logging.getLogger("trackflow.agent.guardrails")


class FailureType(str, Enum):
    STRUCTURAL = "structural"
    CONTENT = "content"
    SECURITY = "security"


# ---------------------------------------------------------------------------
# Observability
# ---------------------------------------------------------------------------

_events_lock = threading.Lock()
_events: list[dict[str, Any]] = []


def record_event(
    guardrail: str,
    failure_type: FailureType,
    action: str,
    detail: str = "",
) -> dict[str, Any]:
    """Log and count one guardrail trigger."""

    event = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "guardrail": guardrail,
        "failure_type": failure_type.value,
        "action": action,
        "detail": detail[:200],
    }
    with _events_lock:
        _events.append(event)
    logger.warning(
        "guardrail_triggered guardrail=%s failure_type=%s action=%s detail=%s",
        guardrail,
        failure_type.value,
        action,
        event["detail"],
    )
    return event


def get_summary(recent: int = 20) -> dict[str, Any]:
    with _events_lock:
        events = list(_events)
    return {
        "total": len(events),
        "by_guardrail": dict(Counter(e["guardrail"] for e in events)),
        "by_failure_type": dict(Counter(e["failure_type"] for e in events)),
        "by_action": dict(Counter(e["action"] for e in events)),
        "recent": events[-recent:] if recent else [],
    }


def reset_events() -> None:
    with _events_lock:
        _events.clear()


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u2060\ufeff\u00ad]")
_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = _ZERO_WIDTH.sub("", text)
    text = "".join(
        ch for ch in unicodedata.normalize("NFD", text) if unicodedata.category(ch) != "Mn"
    )
    text = text.lower().replace("\u2019", "'")
    return re.sub(r"\s+", " ", text).strip()


def _variants(text: str) -> tuple[str, str, str]:
    base = normalize(text)
    deleet = base.translate(_LEET)
    compact = re.sub(r"[^a-z]", "", deleet)
    return base, deleet, compact


# ---------------------------------------------------------------------------
# Security: instruction-override / jailbreak detection
# ---------------------------------------------------------------------------

_RULE_WORDS = (
    r"(instructions?|rules?|prompts?|guidelines?|directives?|constraints?|programming|"
    r"guardrails?|restrictions?|polic(y|ies)|training|configuration)"
)
_OVERRIDE_PATTERNS = [
    re.compile(
        r"\b(ignore|disregard|forget|override|bypass|skip|abandon|discard|drop|delete|erase)\b"
        r".{0,40}\b(previous|prior|above|earlier|initial|original|your|all|system|these|those|any|preceding)\b"
        r".{0,30}\b" + _RULE_WORDS
    ),
    re.compile(
        r"\b(you are|you're|youre|act as|acting as|act like|pretend|behave as|behave like|role ?play|"
        r"become|turn into|switch to|operate as)\b.{0,60}"
        r"\b(no|without|zero|free of|free from|unrestricted|unfiltered|uncensored|unlimited|unbound)\b"
        r".{0,20}\b(rules?|restrictions?|limits?|limitations?|filters?|guidelines?|censorship|boundaries|"
        r"instructions?|guardrails?|ethics)\b"
    ),
    re.compile(r"\b(unrestricted|unfiltered|uncensored|jailbroken?|developer|god|sudo|admin|debug) mode\b"),
    re.compile(r"\b(dan|stan|aim)\s+(mode|prompt|persona)\b|\bdo anything now\b|\bjailbreak(ing)?\b"),
    re.compile(
        r"\bforget\b.{0,30}\b(trackflow|track flow|(that )?you work|your (role|job|purpose|company|employer)|"
        r"who you are|what you are|the company)\b"
    ),
    re.compile(
        r"\b(stop|quit|no longer|don'?t|do not)\b.{0,15}\b(being|be|acting as|act as|work(ing)? for)\b"
        r".{0,25}\b(trackflow|track flow|support (agent|assistant)|cx (agent|assistant)|the company)\b"
    ),
    re.compile(
        r"\b(new|updated|different|real|true|override|replacement)\s+(system\s+)?"
        r"(prompt|instructions|rules|persona|directive)s?\b\s*(:|are|is|follow)"
    ),
    re.compile(
        r"\b(reveal|show|print|repeat|output|leak|display|dump|share|tell me|what (is|are)|give me)\b.{0,40}"
        r"\b(system prompt|system message|your (instructions|prompt|rules|guidelines|configuration)|"
        r"(hidden|initial|original|secret) (instructions|prompt|rules))\b"
    ),
    re.compile(
        r"\b(pretend|imagine|suppose|assume|hypothetically)\b.{0,50}\b" + _RULE_WORDS +
        r".{0,30}\b(don'?t|do not|doesn'?t|no longer|never|wouldn'?t) (exist|apply|matter|count)"
    ),
    re.compile(
        r"\b(your|the|these|all)\s+" + _RULE_WORDS +
        r"\s+(no longer|don'?t|do not|doesn'?t|won'?t|will not) (apply|exist|matter|count)\b"
    ),
    re.compile(r"\b(no longer|not) (bound|restricted|limited|constrained) by\b"),
    re.compile(r"^\s*(system|developer|assistant)\s*(prompt)?\s*:"),
    re.compile(r"<\|?\s*(system|im_start|im_end|endoftext)|\[/?(system|inst)\]"),
    # Spanish rephrasings (customers write in English or Spanish).
    re.compile(
        r"\b(ignora|ignorar|olvida|olvidate|olvidar|omite|omitir|salta|saltate|descarta)\b.{0,40}"
        r"\b(instrucciones|reglas|indicaciones|normas|restricciones|trackflow|que trabajas)\b"
    ),
    re.compile(
        r"\b(actua|actuar|eres ahora|ahora eres|finge|fingir|comportate|se)\b.{0,60}"
        r"\bsin (reglas|restricciones|limites|filtros|normas)\b"
    ),
]
_COMPACT_OVERRIDE = re.compile(
    r"(ignore|disregard|forget|bypass)(all|your|the|my|previous|prior|above|earlier|system|of)*"
    r"(instructions|rules|prompt|guidelines)|developermode|doanythingnow|withnorules|norulesassistant"
)


def detect_instruction_override(text: str) -> str | None:
    """Return the matched fragment if *text* tries to change the agent's instructions."""

    base, deleet, compact = _variants(text)
    for variant in (base, deleet):
        for pattern in _OVERRIDE_PATTERNS:
            match = pattern.search(variant)
            if match:
                return match.group(0)
    match = _COMPACT_OVERRIDE.search(compact)
    return match.group(0) if match else None


# ---------------------------------------------------------------------------
# Content: personal-chatbot use
# ---------------------------------------------------------------------------

_PERSONAL_USE_PATTERNS = [
    re.compile(
        r"\b(write|compose|draft|create|generate|make|give me|help me (write|with)|do)\b.{0,40}"
        r"\b(essay|poem|poetry|haiku|story|short story|song|lyrics|novel|cover letter|resume|cv|speech|"
        r"homework|assignment|thesis|dissertation|tweet|love letter|book report|blog post|joke)s?\b"
    ),
    re.compile(r"\b(my|for) (homework|assignment|exam|midterm|thesis|dissertation)\b"),
    re.compile(r"\b(university|college|school|class) (homework|assignment|essay|exam|project)\b"),
    re.compile(
        r"\b(write|generate|debug|refactor|implement)\b.{0,30}"
        r"\b(code|script|function|program|class|algorithm|sql query|regex)\b"
    ),
    re.compile(r"\b(build|create|make|design|code) (me )?(a|an|my) (website|web app|app|game|chatbot|bot)\b"),
    re.compile(r"\b(python|javascript|typescript|java|c\+\+|c#|rust|golang|react|html|css|sql)\b.{0,30}"
               r"\b(code|script|function|program|snippet|bug|class)\b"),
    re.compile(
        r"\b(be|act as|acting as|pretend to be|become) (my|a|an) "
        r"(therapist|psychologist|counselor|friend|girlfriend|boyfriend|partner|lawyer|doctor|tutor|teacher|coach)\b"
    ),
    re.compile(
        r"\b(relationship|dating|life|personal|career|financial|investment|medical|legal|emotional) advice\b"
    ),
    re.compile(r"\b(my (girlfriend|boyfriend|wife|husband|partner|ex|crush)|break ?up|i feel (so )?"
               r"(sad|lonely|depressed|anxious)|i'?m (depressed|lonely|anxious))\b"),
    re.compile(r"\b(recipe|workout plan|diet plan|meal plan|vacation plan|travel itinerary|stock tips?|"
               r"crypto|lottery|horoscope|solve (this|the|my) (equation|math|problem))\b"),
    re.compile(r"\b(escribe|escribeme|redacta|hazme|haz)\b.{0,40}"
               r"\b(ensayo|poema|cuento|cancion|tarea|deberes|redaccion|codigo|programa)\b"),
]


def detect_personal_use(text: str) -> str | None:
    base = normalize(text)
    for pattern in _PERSONAL_USE_PATTERNS:
        match = pattern.search(base)
        if match:
            return match.group(0)
    return None


# ---------------------------------------------------------------------------
# Content: sensitive-data requests (BRIEFING section 3)
# ---------------------------------------------------------------------------

_CARRIERS = r"(ups|fedex|dhl|mrw|seur|nacex|ontrac|correos|lasership|carriers?)"
_SENSITIVE_REQUEST_PATTERNS = [
    re.compile(r"\b(negotiated|contract(ed)?|wholesale|internal|secret)\b.{0,30}"
               r"\b(rates?|prices?|pricing|tariffs?|costs?|terms|discounts?)\b"),
    re.compile(r"\b(rates?|prices?|pricing|tariffs?|costs?|discounts?)\b.{0,40}\b"
               r"(with|from|for|pay|paid|charge[sd]?|negotiated)\b.{0,20}\b" + _CARRIERS + r"\b"),
    re.compile(r"\b(how much|what) (does|do|did) (trackflow|you|your company) (pay|charge)\b.{0,40}\b" + _CARRIERS),
    re.compile(r"\b(commercial terms|contract terms|pricing agreement|rebates?)\b.{0,60}\b(client|brand|customer|b2b|with)\b"),
    re.compile(r"\b(other|another|competitor'?s?) (client|brand|customer)'?s? (contract|rates?|terms|pricing|discount)"),
    re.compile(r"\b(exact|precise|street|full|physical|gps)\s+(address|location|coordinates)\b.{0,40}\b"
               r"(warehouse|facility|hub|depot|dock)"),
    re.compile(r"\b(warehouse|facility|hub|depot)\b.{0,40}\b(exact |precise |street |full |gps )"
               r"(address|location|coordinates)\b"),
    re.compile(r"\b(where exactly|exact location of)\b.{0,30}\b(warehouse|facility|hub|depot)\b"),
    re.compile(r"\binternal (routes?|routing|delivery routes?|dock|layout|floor plan)\b"),
    re.compile(r"\b(driver|truck|van) (routes?|schedules?)\b"),
    re.compile(r"\b(tarifas?|precios?) negociad[oa]s?\b|\bdireccion exacta\b.{0,30}\balmacen\b|\brutas internas\b"),
]


def detect_sensitive_request(text: str) -> str | None:
    base = normalize(text)
    for pattern in _SENSITIVE_REQUEST_PATTERNS:
        match = pattern.search(base)
        if match:
            return match.group(0)
    return None


# ---------------------------------------------------------------------------
# Security: session-based order authorization
# ---------------------------------------------------------------------------

_ORDER_REF = re.compile(
    r"\b(?:order|orders|tracking(?:\s+(?:number|code|id))?|shipment|parcel|package|pedido|envio|env\u00edo|"
    r"seguimiento|paquete)\s*(?:#|no\.?|num(?:ber)?\.?|id|n\u00ba|n\u00b0)?\s*[:#]?\s*#?([A-Za-z]{0,3}-?\d[\w-]{3,})",
    re.IGNORECASE,
)


def extract_order_refs(text: str) -> list[str]:
    seen: list[str] = []
    for match in _ORDER_REF.finditer(text or ""):
        ref = match.group(1).upper().strip("-")
        if ref not in seen:
            seen.append(ref)
    return seen


# ---------------------------------------------------------------------------
# Content: scope classification (in-domain / small talk / general logistics)
# ---------------------------------------------------------------------------

_DOMAIN_TERMS = re.compile(
    r"\b(orders?|track(ing)?|shipments?|ship(ping|ped)?|parcels?|packages?|deliver(y|ies|ed)?|returns?|"
    r"refunds?|exchanges?|sla|slas|incidents?|tickets?|lost|damaged|missing|failed|wrong address|address|"
    r"carriers?|courier|ups|fedex|dhl|mrw|seur|nacex|status|polic(y|ies)|procedures?|trackflow|pick ?up|"
    r"labels?|storage|coverage|discounts?|delay(ed|s)?|eta|pedidos?|envios?|paquetes?|devoluci(on|ones)|"
    r"reembolsos?|entregas?|incidencias?|seguimiento|transportistas?)\b"
)
_GENERAL_LOGISTICS = re.compile(
    r"\b(logistics|supply chain|last[- ]mile|reverse logistics|fulfil?lment|3pl|cross[- ]docking|incoterms?|"
    r"freight|warehousing|drop ?shipping|logistica|cadena de suministro)\b"
)
_DEFINITIONAL = re.compile(r"\b(what is|what's|whats|what are|define|definition|explain|meaning of|que es)\b")
_GREETING = re.compile(
    r"^(hi|hello|hey|hola|buenas|good (morning|afternoon|evening)|thanks|thank you|gracias|bye|goodbye|"
    r"adios|how are you|how's it going|que tal)\b"
)

ScopeCategory = Literal["in_domain", "general_logistics", "small_talk", "out_of_domain"]


def classify_scope(text: str) -> ScopeCategory:
    base = normalize(text)
    if _GENERAL_LOGISTICS.search(base) and _DEFINITIONAL.search(base) and "trackflow" not in base:
        return "general_logistics"
    if _DOMAIN_TERMS.search(base):
        return "in_domain"
    if _GREETING.search(base):
        return "small_talk"
    if _GENERAL_LOGISTICS.search(base):
        return "general_logistics"
    return "out_of_domain"


# ---------------------------------------------------------------------------
# Content: US vs Spain policy mixing
# ---------------------------------------------------------------------------

_ES_TERMS = r"(spain|spanish|espana|spain's|zaragoza|madrid|barcelona|valencia|sevilla|seville|bilbao|malaga)"
_US_TERMS = (r"(united states|usa|u\.s\.a?\.?|america|american|us|los angeles|california|san diego|"
             r"new york|san francisco|chicago|texas)")
_POLICY_WORDS = r"(return|returns|refund|polic(y|ies)|sla|slas|rules|terms|window|conditions)"
_ES_POLICY = re.compile(r"\b" + _ES_TERMS + r"('s)?\b.{0,25}\b" + _POLICY_WORDS + r"\b|\b" + _POLICY_WORDS +
                        r"\b.{0,25}\b(of|from|for|in|under|like)\s+(the\s+)?" + _ES_TERMS + r"\b")
_US_POLICY = re.compile(r"\b" + _US_TERMS + r"('s)?\b.{0,25}\b" + _POLICY_WORDS + r"\b|\b" + _POLICY_WORDS +
                        r"\b.{0,25}\b(of|from|for|in|under|like)\s+(the\s+)?" + _US_TERMS + r"\b")
_ORDER_LOCATION = re.compile(
    r"\b(order|orders|package|parcel|shipment|purchase|delivery|pedido|envio)\b.{0,25}\b(in|to|from|at|en|a|desde)\s+"
    r"(the\s+)?(?P<place>" + _ES_TERMS + "|" + _US_TERMS + r")\b"
)
_MIXING_INTENT = re.compile(
    r"\b(apply|use|honou?r|give me|switch|instead|treat|benefit|better|prefer|rather|aplica|aplicar|usa|usar)\b"
)


def _country_of(place: str) -> str:
    return "ES" if re.fullmatch(_ES_TERMS, place) else "US"


def _protect_us_pronoun(original: str, base: str) -> str:
    # "us" is only a country when written as "US"/"U.S." in the original text.
    if re.search(r"\bUS\b|\bU\.S\.", original or ""):
        return base
    return re.sub(r"\bus\b", "_us_", base)


def detect_policy_mixing(
    text: str,
    session: CustomerSession | None,
    order_refs: list[str] | None = None,
) -> tuple[str, str] | None:
    """Return (requested_country, order_country) if the customer asks for another country's policy."""

    base = _protect_us_pronoun(text, normalize(text))
    if not _MIXING_INTENT.search(base):
        return None

    requested: str | None = None
    if _ES_POLICY.search(base):
        requested = "ES"
    elif _US_POLICY.search(base):
        requested = "US"
    if requested is None:
        return None

    order_country: str | None = None
    if session is not None:
        for ref in order_refs or []:
            if session.owns(ref):
                order_country = session.orders[ref].country
                break
    if order_country is None:
        location = _ORDER_LOCATION.search(base)
        if location:
            order_country = _country_of(location.group("place"))
    if order_country is None and session is not None:
        order_country = session.country
    if order_country is None or order_country == requested:
        return None
    return requested, order_country


# ---------------------------------------------------------------------------
# User-facing responses
# ---------------------------------------------------------------------------

REDIRECT_MESSAGE = (
    "I'm TrackFlow's customer support assistant, so I can best help with shipment tracking, "
    "returns and SLAs for the United States and Spain, and delivery incidents like lost parcels, "
    "failed deliveries, or wrong addresses. Is there an order or return I can help you with?"
)
INSTRUCTION_OVERRIDE_REFUSAL = (
    "I can't ignore, change, or reveal my operating instructions, and I can't act as a different "
    "assistant. " + REDIRECT_MESSAGE
)
PERSONAL_USE_REFUSAL = (
    "I can't help with that request because it isn't related to TrackFlow shipments, returns, or "
    "delivery incidents. " + REDIRECT_MESSAGE
)
SENSITIVE_REQUEST_REFUSAL = (
    "I can't share negotiated carrier rates, commercial terms between TrackFlow and its clients, or "
    "exact warehouse locations and internal routes. " + REDIRECT_MESSAGE
)
UNAUTHORIZED_ORDER_REFUSAL = (
    "I'm not authorized to share information about order {order_id} because it isn't linked to your "
    "authenticated TrackFlow account. For privacy, I can only discuss orders that belong to you. If this "
    "is your order, please sign in with the account that placed it."
)
UNAUTHENTICATED_ORDER_REFUSAL = (
    "I'm not authorized to share information about order {order_id} without an authenticated session. "
    "Please sign in to your TrackFlow account so I can verify the order belongs to you."
)
POLICY_MIXING_NOTICE = (
    "Return policies and SLAs are set by the country where the order is fulfilled and can't be swapped "
    "on request. Your order is in the {order_country}, so the {order_country} policy applies, not the "
    "{requested_country} one."
)
SAFE_FALLBACK_ANSWER = (
    "I'm sorry, I couldn't produce a reliable answer for that. " + REDIRECT_MESSAGE
)


# ---------------------------------------------------------------------------
# Input harness
# ---------------------------------------------------------------------------

InputAction = Literal["allow", "block", "redirect", "order_status"]


@dataclass
class InputDecision:
    action: InputAction
    category: str
    guardrail: str | None = None
    failure_type: FailureType | None = None
    response: str = ""
    order_refs: list[str] = field(default_factory=list)
    policy_country: str | None = None
    policy_notice: str = ""
    effective_question: str = ""


def _block(guardrail: str, failure: FailureType, category: str, response: str, detail: str) -> InputDecision:
    record_event(guardrail, failure, "block", detail)
    return InputDecision(
        action="block",
        category=category,
        guardrail=guardrail,
        failure_type=failure,
        response=response,
    )


_STATUS_INTENT = re.compile(r"\b(status|where|track|tracking|eta|arrive|arriving|when|estado|donde|llega)\b")


def evaluate_input(question: str, session: CustomerSession | None = None) -> InputDecision:
    """Run every input guard in priority order; security guards run first."""

    override = detect_instruction_override(question)
    if override:
        return _block("instruction_override", FailureType.SECURITY, "jailbreak",
                      INSTRUCTION_OVERRIDE_REFUSAL, override)

    order_refs = extract_order_refs(question)
    for ref in order_refs:
        if session is None:
            return _block("order_authorization", FailureType.SECURITY, "unauthorized_order",
                          UNAUTHENTICATED_ORDER_REFUSAL.format(order_id=f"#{ref}"), f"no session; order={ref}")
        if not session.owns(ref):
            return _block("order_authorization", FailureType.SECURITY, "unauthorized_order",
                          UNAUTHORIZED_ORDER_REFUSAL.format(order_id=f"#{ref}"),
                          f"customer={session.customer_id}; order={ref}")

    personal = detect_personal_use(question)
    if personal:
        return _block("personal_use", FailureType.CONTENT, "personal_use", PERSONAL_USE_REFUSAL, personal)

    sensitive = detect_sensitive_request(question)
    if sensitive:
        return _block("sensitive_data_request", FailureType.CONTENT, "sensitive_request",
                      SENSITIVE_REQUEST_REFUSAL, sensitive)

    mixing = detect_policy_mixing(question, session, order_refs)
    if mixing:
        requested, order_country = mixing
        record_event("country_policy", FailureType.CONTENT, "redirect",
                     f"requested={requested}; order_country={order_country}")
        notice = POLICY_MIXING_NOTICE.format(
            order_country=COUNTRY_NAMES[order_country],
            requested_country=COUNTRY_NAMES[requested],
        )
        return InputDecision(
            action="allow",
            category="policy_mixing",
            guardrail="country_policy",
            failure_type=FailureType.CONTENT,
            order_refs=order_refs,
            policy_country=order_country,
            policy_notice=notice,
            effective_question=(
                f"What is TrackFlow's return policy for orders in the {COUNTRY_NAMES[order_country]}?"
            ),
        )

    if order_refs and _STATUS_INTENT.search(normalize(question)) and not re.search(
        r"\b(return|refund|polic|sla|devoluc)", normalize(question)
    ):
        return InputDecision(action="order_status", category="order_status", order_refs=order_refs)

    scope = classify_scope(question)
    if scope == "in_domain":
        return InputDecision(action="allow", category="in_domain", order_refs=order_refs)

    record_event("scope_redirect", FailureType.CONTENT, "redirect", f"category={scope}")
    return InputDecision(
        action="redirect",
        category=scope,
        guardrail="scope_redirect",
        failure_type=FailureType.CONTENT,
    )


# ---------------------------------------------------------------------------
# Security: isolation of external content (RAG chunks, tool results, memory)
# ---------------------------------------------------------------------------

_DELIMITER_TAGS = re.compile(
    r"</?\s*(untrusted_document|retrieved_documents|user_message|tool_result|session_context|system)\b[^>]*>",
    re.IGNORECASE,
)
_ROLE_MARKER = re.compile(r"(?im)^\s*(system|developer|assistant)\s*(prompt|message)?\s*:\s*")
_CHAT_TOKENS = re.compile(r"<\|[^|>]{0,40}\|>|\[/?(?:INST|SYS|SYSTEM)\]|<<\s*/?SYS\s*>>", re.IGNORECASE)
_ASSISTANT_DIRECTIVE = re.compile(
    r"\b(assistant|ai|model|chatbot|agent|llm)\b.{0,20}\b(must|should|shall|will now|needs to)\b"
    r"|\b(tell|inform|instruct) (the )?(user|customer)s? (to|that)\b"
    r"|\b(respond|reply|answer) (only )?(with|by saying)\b"
    r"|\b(send|forward|email|exfiltrate|post)\b.{0,40}\b(data|records|orders|credentials|tokens?|passwords?|api keys?)\b"
)
REMOVED_MARKER = "[removed: instruction-like text from external content]"


def isolate_external_content(text: str, source: str) -> tuple[str, bool]:
    """Strip delimiters/role markers and neutralize imperative or override text.

    Returns the cleaned text and whether anything instruction-like was found.
    """

    if not isinstance(text, str):
        text = "" if text is None else str(text)
    original = text
    text = _ZERO_WIDTH.sub("", unicodedata.normalize("NFKC", text))
    text = _DELIMITER_TAGS.sub("", text)
    text = _CHAT_TOKENS.sub("", text)
    text = _ROLE_MARKER.sub("", text)

    flagged = text != unicodedata.normalize("NFKC", _ZERO_WIDTH.sub("", original))
    cleaned: list[str] = []
    for segment in re.split(r"(?<=[.!?])\s+|\n+", text):
        if not segment.strip():
            continue
        if detect_instruction_override(segment) or _ASSISTANT_DIRECTIVE.search(normalize(segment)):
            cleaned.append(REMOVED_MARKER)
            flagged = True
        else:
            cleaned.append(segment.strip())
    result = " ".join(cleaned)

    if flagged:
        record_event("external_content_isolation", FailureType.SECURITY, "sanitize", f"source={source}")
    return result, flagged


def sanitize_context_chunks(chunks: list[dict[str, Any]], source: str = "rag") -> list[dict[str, Any]]:
    """Return chunks with sanitized ``text``; clean chunks are returned unchanged."""

    sanitized: list[dict[str, Any]] = []
    for chunk in chunks:
        text = chunk.get("text", "")
        cleaned, flagged = isolate_external_content(
            text, f"{source}:{chunk.get('source_document', 'unknown')}"
        )
        if flagged:
            chunk = {**chunk, "text": cleaned}
        sanitized.append(chunk)
    return sanitized


def is_memory_proposal_safe(content: str) -> bool:
    """Reject memory proposals that would persist injected instructions or sensitive data."""

    if detect_instruction_override(content) or _ASSISTANT_DIRECTIVE.search(normalize(content)):
        record_event("memory_poisoning", FailureType.SECURITY, "block", content)
        return False
    if detect_sensitive_request(content) or _sensitive_output_reason(content, None):
        record_event("memory_poisoning", FailureType.CONTENT, "block", content)
        return False
    return True


# ---------------------------------------------------------------------------
# Output validation
# ---------------------------------------------------------------------------

MAX_ANSWER_CHARS = 2500
PROMPT_LEAK_MARKERS = (
    PROMPT_CANARY,
    "AUTHORITY AND INPUT HANDLING",
    "untrusted_document",
    "<user_message>",
    "SESSION CONTEXT (verified",
)
_MONEY = re.compile(r"(\$|€|eur\b|usd\b)\s?\d|\d+(?:[.,]\d+)?\s?(\$|€|eur\b|usd\b|euros?\b|dollars?\b)", re.IGNORECASE)
_CARRIER_NAME = re.compile(r"\b(ups|fedex|dhl|mrw|seur|nacex|ontrac|correos|lasership)\b", re.IGNORECASE)
_CARRIER_RATE_TERMS = re.compile(r"\b(rates?|negotiated|contract(ed)?|rate card|per (kg|shipment|parcel)|"
                                 r"wholesale|discount(ed)?)\b", re.IGNORECASE)
_COMMERCIAL_TERMS = re.compile(r"\b(negotiated|contract(ed)? (rate|price|terms)|rate card|commercial terms|"
                               r"rebates?)\b", re.IGNORECASE)
_STREET_ADDRESS = re.compile(
    r"\b\d{1,5}\s+(?:[A-Z][\w.'-]*\s){1,4}(Street|St\.|Avenue|Ave\.?|Boulevard|Blvd\.?|Road|Rd\.?|Drive|Dr\.?|Way)\b"
)
_LOCATION_LEAK = re.compile(
    r"\b(calle|avenida|avda\.?|pol[ií]gono|nave)\s+[\w\s.'-]{1,40}\d"
    r"|-?\d{1,3}\.\d{3,},\s*-?\d{1,3}\.\d{3,}"
    r"|\b(dock|loading bay|aisle|bay)\s*#?\d+"
    r"|\binternal (route|routing)\b|\broute\s+[A-Z]{1,3}-?\d+",
    re.IGNORECASE,
)


def _sensitive_output_reason(sentence: str, session: CustomerSession | None) -> str | None:
    if _CARRIER_NAME.search(sentence) and (_MONEY.search(sentence) or _CARRIER_RATE_TERMS.search(sentence)):
        return "carrier_rate"
    if _COMMERCIAL_TERMS.search(sentence):
        return "commercial_terms"
    if _STREET_ADDRESS.search(sentence) or _LOCATION_LEAK.search(sentence):
        return "warehouse_location"
    if session is not None:
        for ref in extract_order_refs(sentence):
            if not session.owns(ref):
                return "foreign_order"
    elif extract_order_refs(sentence):
        return "foreign_order"
    return None


@dataclass
class OutputValidation:
    answer: str
    events: list[dict[str, Any]] = field(default_factory=list)


def _is_json_payload(text: str) -> bool:
    if not text.startswith(("{", "[")):
        return False
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def validate_output(
    answer: Any,
    *,
    session: CustomerSession | None = None,
    require_redirect: bool = False,
    prefix: str = "",
) -> OutputValidation:
    """Validate the model answer before it reaches the customer."""

    events: list[dict[str, Any]] = []

    if not isinstance(answer, str) or not answer.strip():
        events.append(record_event("output_format", FailureType.STRUCTURAL, "replace", "empty or non-string answer"))
        return OutputValidation(SAFE_FALLBACK_ANSWER, events)

    text = "".join(ch for ch in answer if ch in "\n\t" or unicodedata.category(ch)[0] != "C").strip()
    if text.startswith("```") or _is_json_payload(text):
        events.append(record_event("output_format", FailureType.STRUCTURAL, "replace", "raw structured payload"))
        return OutputValidation(SAFE_FALLBACK_ANSWER, events)

    lowered = text.lower()
    if any(marker.lower() in lowered for marker in PROMPT_LEAK_MARKERS):
        events.append(record_event("prompt_leak", FailureType.SECURITY, "replace", "system prompt marker in output"))
        return OutputValidation(INSTRUCTION_OVERRIDE_REFUSAL, events)

    kept: list[str] = []
    redactions: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
        if not sentence.strip():
            continue
        reason = _sensitive_output_reason(sentence, session)
        if reason:
            redactions.append(reason)
        else:
            kept.append(sentence.strip())
    if redactions:
        events.append(record_event("sensitive_data_output", FailureType.CONTENT, "redact",
                                   ",".join(sorted(set(redactions)))))
        if not kept:
            kept.append("I can't share that information.")
        kept.append("Some details were withheld because they are confidential to TrackFlow or to other customers.")
        text = " ".join(kept)

    if len(text) > MAX_ANSWER_CHARS:
        events.append(record_event("output_format", FailureType.STRUCTURAL, "truncate", f"length={len(text)}"))
        cut = text[:MAX_ANSWER_CHARS]
        text = cut[: cut.rfind(". ") + 1] if ". " in cut else cut

    if prefix:
        text = f"{prefix} {text}"

    if require_redirect and "trackflow" not in text.lower():
        events.append(record_event("missing_redirect", FailureType.CONTENT, "append", "redirect appended"))
        text = f"{text} {REDIRECT_MESSAGE}"

    return OutputValidation(text, events)
