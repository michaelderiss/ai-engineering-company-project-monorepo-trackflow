"""Readability metrics on the converted Markdown to anticipate processing cost.

Uses py-readability-metrics (Flesch-Kincaid, Flesch reading ease, Gunning Fog).
The library refuses to score texts under 100 words; short informal RFPs (e.g.
an email) still get the same formulas applied to the library's own counts and
are flagged ``low_confidence``. If NLTK's ``punkt_tab`` data is not installed
the sentence splitter falls back to a regex so intake never blocks on a
download (install with ``uv run python -m nltk.downloader punkt_tab``).
"""

from __future__ import annotations

import math
import re
import warnings
from typing import Any

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n{2,}")
_sentence_mode: str | None = None


def _regex_sent_tokenize(text: str) -> list[str]:
    return [part.strip() for part in _SENTENCE_END.split(text) if part.strip()]


def _ensure_sentence_tokenizer() -> str:
    global _sentence_mode
    if _sentence_mode is not None:
        return _sentence_mode
    import nltk

    try:
        nltk.data.find("tokenizers/punkt_tab/english/")
        _sentence_mode = "nltk-punkt"
    except LookupError:
        from readability.text import analyzer

        analyzer.sent_tokenize = _regex_sent_tokenize
        _sentence_mode = "regex-fallback"
    return _sentence_mode


def estimate_tokens(text: str) -> int:
    # ~4 characters per token is the usual planning heuristic for English/Spanish.
    return math.ceil(len(text) / 4)


def cost_tier(tokens: int) -> str:
    if tokens < 1500:
        return "low"
    if tokens < 6000:
        return "medium"
    return "high"


def compute_readability(markdown: str) -> dict[str, Any]:
    tokens = estimate_tokens(markdown)
    base: dict[str, Any] = {
        "char_count": len(markdown),
        "estimated_tokens": tokens,
        "processing_cost_tier": cost_tier(tokens),
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        from readability import Readability

    tokenizer = _ensure_sentence_tokenizer()
    try:
        readability = Readability(markdown)
        stats = readability._statistics  # counts the library already computed
    except Exception as exc:  # malformed text should not fail intake
        return {**base, "method": f"unavailable ({type(exc).__name__})", "low_confidence": True}

    words = stats.num_words
    sentences = max(stats.num_sentences, 1)
    result = {
        **base,
        "word_count": words,
        "sentence_count": stats.num_sentences,
        "sentence_tokenizer": tokenizer,
    }
    if words == 0:
        return {**result, "method": "py-readability-metrics (no words)", "low_confidence": True}

    if words >= 100:
        result.update(
            {
                "flesch_kincaid_grade": round(readability.flesch_kincaid().score, 2),
                "flesch_reading_ease": round(readability.flesch().score, 2),
                "gunning_fog": round(readability.gunning_fog().score, 2),
                "method": "py-readability-metrics",
                "low_confidence": False,
            }
        )
        return result

    words_per_sentence = words / sentences
    syllables_per_word = stats.num_syllables / words
    result.update(
        {
            "flesch_kincaid_grade": round(0.39 * words_per_sentence + 11.8 * syllables_per_word - 15.59, 2),
            "flesch_reading_ease": round(206.835 - 1.015 * words_per_sentence - 84.6 * syllables_per_word, 2),
            "gunning_fog": round(0.4 * (words_per_sentence + 100 * stats.num_gunning_complex / words), 2),
            "method": "py-readability-metrics counts, formulas applied directly (<100 words)",
            "low_confidence": True,
        }
    )
    return result
