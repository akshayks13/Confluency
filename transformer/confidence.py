"""
confidence.py — Formula-based confidence scoring engine.

Overall candidate confidence is a weighted average of field-level confidences.
A hard cap applies when critical fields (email, name) are missing.

Take the best confidence for each supported value and increase it when
independent sources agree. Conflicting alternatives do not score as support.
"""
from __future__ import annotations

import logging
from collections import defaultdict

from transformer.models.canonical import CanonicalCandidate, ProvenanceEntry

logger = logging.getLogger(__name__)

# Field weights for overall confidence computation
_FIELD_WEIGHTS = {
    "emails": 0.25,
    "full_name": 0.20,
    "phones": 0.10,
    "skills": 0.20,
    "experience": 0.15,
    "location": 0.05,
    "headline": 0.05,
}

# Consistency bonus: the same value appears in at least two sources.
_CONSISTENCY_BONUS = 1.05


def score_candidate(candidate: CanonicalCandidate) -> float:
    """
    Compute overall_confidence and attach it to the candidate in-place.
    Returns the confidence score.
    """
    field_scores = {}

    # Email
    field_scores["emails"] = _score_values(candidate.provenance_for_field("emails")) if candidate.emails else 0.0

    # Name
    field_scores["full_name"] = _score_values(candidate.provenance_for_field("full_name")) if candidate.full_name else 0.0

    # Phones
    field_scores["phones"] = _score_values(candidate.provenance_for_field("phones")) if candidate.phones else 0.0

    # Skills
    if candidate.skills:
        field_scores["skills"] = sum(
            _with_bonus(skill.confidence, len(set(skill.sources))) for skill in candidate.skills
        ) / len(candidate.skills)
    else:
        field_scores["skills"] = 0.0

    # Experience
    if candidate.experience:
        field_scores["experience"] = 0.7  # Present = good signal
    else:
        field_scores["experience"] = 0.0

    # Location
    loc_entries = candidate.provenance_for_field("location")
    if candidate.location and not candidate.location.is_empty():
        field_scores["location"] = _score_values(loc_entries)
    else:
        field_scores["location"] = 0.0

    # Headline
    hl_entries = candidate.provenance_for_field("headline")
    if candidate.headline:
        field_scores["headline"] = _score_values(hl_entries)
    else:
        field_scores["headline"] = 0.0

    # Weighted average
    total_weight = sum(_FIELD_WEIGHTS.values())
    overall = sum(
        field_scores.get(field, 0.0) * weight
        for field, weight in _FIELD_WEIGHTS.items()
    ) / total_weight

    # Hard cap: missing critical fields
    missing_critical = []
    if not candidate.emails:
        missing_critical.append("email")
    if not candidate.full_name:
        missing_critical.append("name")

    if missing_critical:
        original = overall
        overall = min(overall, 0.50)
        logger.warning(
            "confidence_capped | candidate_id=%s | missing=%s | %.3f → %.3f",
            candidate.candidate_id,
            missing_critical,
            original,
            overall,
        )

    overall = round(overall, 3)
    candidate.overall_confidence = overall

    logger.info(
        "confidence_scored | candidate_id=%s | score=%.3f | fields=%s",
        candidate.candidate_id,
        overall,
        {k: round(v, 3) for k, v in field_scores.items()},
    )
    return overall


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _score_values(entries: list[ProvenanceEntry]) -> float:
    by_value: dict[str, dict[str, float]] = defaultdict(dict)
    for entry in entries:
        if not entry.conflict:
            sources = by_value[str(entry.normalized_value)]
            sources[entry.source] = max(sources.get(entry.source, 0.0), entry.confidence)
    if not by_value:
        return 0.0
    return sum(_with_bonus(max(sources.values()), len(sources))
               for sources in by_value.values()) / len(by_value)


def _with_bonus(confidence: float, source_count: int) -> float:
    return min(confidence * _CONSISTENCY_BONUS, 1.0) if source_count > 1 else confidence
