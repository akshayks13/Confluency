"""
conflict.py — Merge engine and conflict resolution.

Takes a list of RawExtraction objects for the same candidate and produces
a single CanonicalCandidate with field provenance.

For multi-value fields (emails, phones, skills, experience, education):
  → Union all values, deduplicate by normalized form.

For scalar fields (full_name, location, headline):
  → Highest field confidence wins. Alternative values are flagged in provenance.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from transformer.models.canonical import (
    CanonicalCandidate,
    ProvenanceEntry,
    Location,
    Skill,
    ExperienceEntry,
    EducationEntry,
    RawExtraction,
)
from transformer.normalizers.email import normalize_email
from transformer.normalizers.phone import normalize_phone
from transformer.normalizers.name import normalize_name
from transformer.normalizers.location import normalize_location
from transformer.normalizers.skills import normalize_skill
from transformer.normalizers.url import normalize_url, classify_url
from transformer.normalizers.date_norm import normalize_date, normalize_date_range, normalize_years_experience

logger = logging.getLogger(__name__)
_ScalarOptions = Dict[str, List[Tuple[Any, float, ProvenanceEntry]]]


def merge_extractions(
    candidate_id: str,
    extractions: List[RawExtraction],
) -> CanonicalCandidate:
    """
    Merge all extractions for one candidate into a single CanonicalCandidate.
    """
    candidate = CanonicalCandidate(candidate_id=candidate_id)
    candidate.sources_ingested = list(dict.fromkeys(e.source_id for e in extractions))

    extractions_sorted = sorted(
        extractions,
        key=lambda e: e.base_confidence,
        reverse=True,
    )

    provenance: List[ProvenanceEntry] = []

    # --- Multi-value fields (union all) ---
    all_emails: set[str] = set()
    all_phones: set[str] = set()
    all_skills: Dict[str, List[Any]] = {}              # canonical → [aliases, max_conf, sources]

    scalar_candidates: _ScalarOptions = {}
    fallback_location = None

    for extraction in extractions_sorted:
        src_priority = max(0.0, min(extraction.base_confidence, 1.0))
        source_id = extraction.source_id
        now = extraction.extracted_at

        # ---- Emails ----
        github_profile_emails = set()
        if extraction.source_type == "github":
            github_profile_emails = {
                normalize_email(email)[0] for email in (extraction.identity_emails or [])
            }
        for raw_email in extraction.emails:
            norm, conf = normalize_email(raw_email)
            if norm:
                method = "structured_field"
                if extraction.source_type == "github":
                    method = "api_field" if norm in github_profile_emails else "regex"
                all_emails.add(norm)
                provenance.append(_prov("emails", source_id, method, raw_email, norm, conf * src_priority, now))

        # ---- Phones ----
        for raw_phone in extraction.phones:
            norm, conf = normalize_phone(raw_phone)
            if norm:
                all_phones.add(norm)
                provenance.append(_prov("phones", source_id, "structured_field", raw_phone, norm, conf * src_priority, now))

        # ---- Skills ----
        if extraction.skills_raw:
            for raw_skill in extraction.skills_raw:
                skill_name, skill_conf, _ = normalize_skill(raw_skill)
                if not skill_name:
                    continue
                adjusted_conf = skill_conf * src_priority
                if extraction.source_type == "github":
                    adjusted_conf *= 0.85   # Language proxy — not a stated skill
                if skill_name not in all_skills:
                    all_skills[skill_name] = [[], 0.0, []]
                if raw_skill not in all_skills[skill_name][0]:
                    all_skills[skill_name][0].append(raw_skill)
                all_skills[skill_name][1] = max(all_skills[skill_name][1], adjusted_conf)
                if source_id not in all_skills[skill_name][2]:
                    all_skills[skill_name][2].append(source_id)

        # ---- Scalar: full_name ----
        if extraction.full_name:
            norm_name, conf = normalize_name(extraction.full_name)
            if norm_name:
                field_conf = conf * src_priority
                _add_scalar(scalar_candidates, provenance, "full_name", norm_name,
                            extraction.full_name, field_conf, extraction)

        # ---- Scalar: location ----
        if extraction.location_raw:
            loc, conf = normalize_location(extraction.location_raw)
            if not loc.is_empty():
                field_conf = conf * src_priority
                _add_scalar(scalar_candidates, provenance, "location", loc,
                            extraction.location_raw, field_conf, extraction)
            elif conf and fallback_location is None:
                fallback_location = loc

        # ---- Scalar: headline ----
        if extraction.headline and (hl := extraction.headline.strip()[:200]):
            field_conf = 0.7 * src_priority
            _add_scalar(scalar_candidates, provenance, "headline", hl,
                        extraction.headline, field_conf, extraction)

        years = normalize_years_experience(extraction.years_experience)
        if years is not None:
            _add_scalar(scalar_candidates, provenance, "years_experience", years,
                        extraction.years_experience, src_priority, extraction)

        # ---- Experience ----
        for exp in extraction.experience:
            exp_entry = _parse_experience_entry(exp, source_id)
            if exp_entry:
                candidate.experience = _dedup_add_experience(candidate.experience, exp_entry)

        # ---- Education ----
        for edu in extraction.education:
            edu_entry = _parse_education_entry(edu, source_id)
            if edu_entry:
                candidate.education = _dedup_add_education(candidate.education, edu_entry)

        # ---- Links ----
        for link_type, url_raw in extraction.links.items():
            if not url_raw:
                continue
            norm_url, _ = normalize_url(url_raw)
            if norm_url:
                classified = classify_url(norm_url)
                slot = classified if classified != "other" else link_type
                if slot in ("linkedin", "github") and slot != classified:
                    slot = "other"
                if slot in ("linkedin", "github", "portfolio"):
                    current = getattr(candidate.links, slot)
                    if current is None:
                        setattr(candidate.links, slot, norm_url)
                        continue
                    if current == norm_url:
                        continue
                if norm_url not in candidate.links.other:
                    candidate.links.other.append(norm_url)

    # --- Resolve scalar conflicts and assign winning values ---
    candidate.full_name = _resolve_scalar(scalar_candidates, "full_name")
    candidate.location = _resolve_scalar(scalar_candidates, "location") or fallback_location
    candidate.headline = _resolve_scalar(scalar_candidates, "headline")
    candidate.years_experience = _resolve_scalar(scalar_candidates, "years_experience")

    # --- Assign multi-value fields ---
    candidate.emails = sorted(all_emails)
    candidate.phones = sorted(all_phones)
    candidate.skills = [
        Skill(
            name=name,
            aliases_seen=data[0],
            confidence=round(data[1], 3),
            sources=data[2],
        )
        for name, data in all_skills.items()
    ]
    candidate.skills.sort(key=lambda s: -s.confidence)

    # Sort experience/education
    candidate.experience.sort(key=lambda e: e.start or "0000", reverse=True)
    candidate.education.sort(key=lambda e: e.end_year or 0, reverse=True)

    candidate.provenance = provenance
    return candidate


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _prov(
    field: str, source: str, method: str,
    raw: Any, norm: Any, confidence: float, extracted_at: datetime,
    conflict: bool = False, conflict_resolution: Optional[str] = None,
) -> ProvenanceEntry:
    return ProvenanceEntry(
        field=field,
        source=source,
        method=method,
        raw_value=str(raw),
        normalized_value=norm,
        confidence=round(min(confidence, 1.0), 3),
        extracted_at=extracted_at,
        conflict=conflict,
        conflict_resolution=conflict_resolution,
    )


def _add_scalar(
    candidates: _ScalarOptions,
    provenance: List[ProvenanceEntry],
    field: str,
    value: Any,
    raw: Any,
    confidence: float,
    extraction: RawExtraction,
) -> None:
    normalized = value
    if isinstance(value, Location):
        normalized = ", ".join(part for part in _comparison_value(value) if part)
    entry = _prov(
        field, extraction.source_id, "structured_field", raw, normalized, confidence, extraction.extracted_at
    )
    candidates.setdefault(field, []).append((value, confidence, entry))
    provenance.append(entry)


def _resolve_scalar(
    candidates: _ScalarOptions,
    field: str,
) -> Optional[Any]:
    """
    Pick the highest-confidence value for a scalar field.
    Flag differing values in provenance.
    """
    options = candidates.get(field, [])
    if not options:
        return None

    winner_value, _, winner = max(options, key=lambda option: option[1])
    winner_key = _comparison_value(winner_value)
    for value, _, entry in options:
        if _comparison_value(value) != winner_key:
            entry.conflict = True
            entry.conflict_resolution = f"source_priority:{winner.source}_wins"
            logger.info(
                "conflict_resolved | field=%s | winner=%s | loser=%s",
                field, winner.source, entry.source,
            )

    return winner_value


def _parse_experience_entry(exp: dict, source_id: str) -> Optional[ExperienceEntry]:
    company = (exp.get("company") or "").strip()
    title = (exp.get("title") or "").strip()
    if not company and not title:
        return None

    start, end, is_current, _ = normalize_date_range(exp.get("start"))
    is_current = is_current or exp.get("is_current") is True
    explicit_end, end_is_current, end_confidence = normalize_date(exp.get("end"))
    if end_confidence:
        end = explicit_end
        is_current = end_is_current
    elif end is not None:
        is_current = False

    return ExperienceEntry(
        company=company,
        title=title,
        start=start,
        end=end,
        is_current=is_current,
        summary=exp.get("summary"),
        source=source_id,
    )


def _parse_education_entry(edu: dict, source_id: str) -> Optional[EducationEntry]:
    institution = (edu.get("institution") or "").strip()
    if not institution:
        return None

    end_year = edu.get("end_year")
    if isinstance(end_year, bool) or (isinstance(end_year, float) and not end_year.is_integer()):
        end_year = None
    if end_year is not None:
        try:
            end_year = int(end_year)
        except (ValueError, TypeError, OverflowError):
            end_year = None
        else:
            if not 1 <= end_year <= 9999:
                end_year = None

    return EducationEntry(
        institution=institution,
        degree=edu.get("degree"),
        field_of_study=edu.get("field"),
        end_year=end_year,
        source=source_id,
    )


def _dedup_key_experience(e: ExperienceEntry) -> tuple[str, str, str | None]:
    company = " ".join(e.company.casefold().split())
    title = " ".join(e.title.casefold().split())
    return company, title, e.start


def _dedup_add_experience(
    existing: List[ExperienceEntry], new_entry: ExperienceEntry
) -> List[ExperienceEntry]:
    key = _dedup_key_experience(new_entry)
    for ex in existing:
        if _dedup_key_experience(ex) == key:
            # Corroboration — update source list
            if new_entry.source not in ex.source.split(","):
                ex.source += f",{new_entry.source}"
            if ex.summary is None:
                ex.summary = new_entry.summary
            if not ex.is_current and ex.end is None:
                ex.end = new_entry.end
            return existing
    existing.append(new_entry)
    return existing


def _dedup_add_education(
    existing: List[EducationEntry], new_entry: EducationEntry
) -> List[EducationEntry]:
    for ex in existing:
        if (
            ex.institution.lower() == new_entry.institution.lower()
            and ex.end_year == new_entry.end_year
            and (ex.degree or "").casefold() == (new_entry.degree or "").casefold()
            and (ex.field_of_study or "").casefold() == (new_entry.field_of_study or "").casefold()
        ):
            return existing
    existing.append(new_entry)
    return existing


def _comparison_value(value: Any) -> Any:
    if isinstance(value, Location):
        return value.city, value.region, value.country
    return value
