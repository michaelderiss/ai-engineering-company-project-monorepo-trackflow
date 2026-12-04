"""Scope detection: which TrackFlow services the client asks for (and excludes).

Works per clause so "storage and returns; we keep our own carrier for last
mile" requests warehousing + returns and explicitly excludes last mile.
Requirements that no TrackFlow department owns are reported, never mapped to
an invented department.
"""

from __future__ import annotations

import re
from typing import Any

from data.pipelines.rfp_intake.text import clauses

SERVICE_PATTERNS: dict[str, tuple[str, ...]] = {
    "warehousing": (
        r"warehous", r"almacen", r"\bstorage\b", r"fulfil+ment", r"\bskus?\b", r"\bpallets?\b",
        r"\bpalets?\b", r"\b3pl\b", r"preparacion de pedidos", r"pick(ing)? (and|&) pack",
    ),
    "last_mile": (
        r"last[- ]mile", r"ultima milla", r"\bshipping\b", r"\bcarriers?\b", r"transportistas?",
        r"\bdeliver(y|ies)\b", r"\breparto\b", r"\bparcels?\b", r"paqueteria",
    ),
    "reverse_logistics": (
        r"\breturns?\b", r"devoluci", r"reverse logistics", r"logistica inversa", r"\brestock",
        r"reacondicion", r"refurbish", r"\brma\b",
    ),
}

EXCLUSION_CUES: tuple[str, ...] = (
    r"\bno se requiere", r"\bno requerimos", r"\bno necesitamos", r"\bnot required\b",
    r"\bnot needed\b", r"\bno need (for|of)\b", r"\b(do not|don't|dont) (need|require)\b",
    r"\b(propio|own) (transportista|carrier)", r"\bown carriers?\b", r"\bout of scope\b",
    r"\bexcluded\b", r"fuera del alcance", r"\bnot (in|part of) (the )?scope\b",
    r"(mantiene|mantenemos) (su|nuestro) propio",
)

# Requests TrackFlow has no department for (BRIEFING §2.1 lists only three).
UNSUPPORTED_REQUESTS: dict[str, tuple[str, ...]] = {
    "customs brokerage": (r"\bcustoms\b", r"\baduanas?\b"),
    "freight forwarding": (r"freight forward", r"\b(air|ocean|sea) freight\b", r"\bflete\b"),
    "cold chain": (r"cold chain", r"cadena de frio", r"refrigerat"),
    "installation services": (r"\binstallation\b", r"\binstalacion\b"),
}


def detect_scope(markdown: str) -> dict[str, Any]:
    requested: dict[str, list[str]] = {service: [] for service in SERVICE_PATTERNS}
    excluded: dict[str, list[str]] = {service: [] for service in SERVICE_PATTERNS}
    unsupported: dict[str, list[str]] = {}

    for clause in clauses(markdown):
        negated = any(re.search(cue, clause) for cue in EXCLUSION_CUES)
        for service, patterns in SERVICE_PATTERNS.items():
            if any(re.search(pattern, clause) for pattern in patterns):
                (excluded if negated else requested)[service].append(clause)
        if not negated:
            for label, patterns in UNSUPPORTED_REQUESTS.items():
                if any(re.search(pattern, clause) for pattern in patterns):
                    unsupported.setdefault(label, []).append(clause)

    # An explicit exclusion is authoritative over incidental mentions.
    services = [s for s in SERVICE_PATTERNS if requested[s] and not excluded[s]]
    return {
        "services_requested": services,
        "services_excluded": [s for s in SERVICE_PATTERNS if excluded[s]],
        "evidence": {s: requested[s][:3] for s in services},
        "exclusion_evidence": {s: excluded[s][:3] for s in SERVICE_PATTERNS if excluded[s]},
        "unsupported_requests": [
            {"requirement": label, "evidence": evidence[:2]} for label, evidence in unsupported.items()
        ],
    }
