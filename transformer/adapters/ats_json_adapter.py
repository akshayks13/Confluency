"""
ats_json_adapter.py — ATS JSON blob source adapter.

Recognized ATS fields are mapped to the raw extraction model.

Supports both a list of candidates and a single candidate object at the root.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from typing import Any, Dict, List, Optional

from transformer.adapters.base import SourceAdapter
from transformer.models.canonical import RawExtraction
from transformer.normalizers.date_norm import normalize_years_experience
from transformer.normalizers.email import normalize_email
from transformer.normalizers.name import normalize_name
from transformer.normalizers.phone import normalize_phone

logger = logging.getLogger(__name__)

# ATS field name → canonical field name mapping.
# This is config-driven in a real system; hardcoded here for the assignment.
_ATS_FIELD_MAP: Dict[str, str] = {
    # Identity
    "name": "full_name",
    "fullName": "full_name",
    "full_name": "full_name",
    "candidateName": "full_name",
    "email": "email",
    "emailAddress": "email",
    "email_address": "email",
    "phone": "phone",
    "phoneNumber": "phone",
    "phone_number": "phone",
    "mobile": "phone",
    # Profile
    "location": "location",
    "city": "location",
    "currentTitle": "title",
    "current_title": "title",
    "jobTitle": "title",
    "job_title": "title",
    "title": "title",
    "currentCompany": "current_company",
    "current_company": "current_company",
    "company": "current_company",
    "employer": "current_company",
    "headline": "headline",
    "summary": "headline",
    "bio": "headline",
    # Experience
    "experience": "experience",
    "workHistory": "experience",
    "work_history": "experience",
    "jobs": "experience",
    "yearsExperience": "years_experience",
    "years_experience": "years_experience",
    "yearsOfExperience": "years_experience",
    "years_of_experience": "years_experience",
    # Education
    "education": "education",
    "educationHistory": "education",
    "education_history": "education",
    # Skills
    "skills": "skills",
    "skillSet": "skills",
    "skill_set": "skills",
    "technologies": "skills",
    # Links
    "linkedinUrl": "linkedin",
    "linkedin_url": "linkedin",
    "linkedin": "linkedin",
    "githubUrl": "github",
    "github_url": "github",
    "github": "github",
    "portfolioUrl": "portfolio",
    "portfolio": "portfolio",
    "website": "portfolio",
}


class ATSJsonAdapter(SourceAdapter):
    source_type = "ats_json"
    BASE_CONFIDENCE = 0.88

    def __init__(self, file_path: str):
        self.file_path = Path(file_path)
        self.source_id = f"ats_json:{self.file_path.name}"

    def extract(self) -> List[RawExtraction]:
        self.failure = None
        try:
            content = self.file_path.read_text(encoding="utf-8-sig").strip()
        except (OSError, UnicodeError) as exc:
            return self._fail("Could not read ATS JSON", file=self.file_path, error=exc)
        if not content:
            self._warn("Empty file", file=str(self.file_path))
            return []

        try:
            data = json.loads(content, parse_constant=_invalid_json_constant)
        except (ValueError, RecursionError) as e:
            return self._fail("JSON parse error", file=self.file_path, error=e)

        # Support both list and single-object formats
        if isinstance(data, list):
            records = data
        elif isinstance(data, dict):
            # Could be {"candidates": [...]} or a single candidate
            if "candidates" in data:
                records = data["candidates"]
                if not isinstance(records, list):
                    return self._fail("Expected a candidates array", file=self.file_path)
            elif "data" in data:
                payload = data["data"]
                if not isinstance(payload, (dict, list)):
                    return self._fail("Expected a data object or array", file=self.file_path)
                records = payload if isinstance(payload, list) else [payload]
            else:
                records = [data]
        else:
            return self._fail("Unexpected JSON structure", type=type(data).__name__)

        results = []
        for i, record in enumerate(records):
            if not isinstance(record, dict):
                self._report_failure("ATS candidates must be objects", index=i)
                continue
            extraction = self._parse_record(record, index=i)
            if extraction:
                results.append(extraction)

        self._info("Extraction complete", candidates_found=len(results))
        return results

    def _parse_record(self, record: Dict[str, Any], index: int) -> Optional[RawExtraction]:
        # Map ATS fields → canonical names
        mapped: Dict[str, Any] = {}
        for ats_key, value in record.items():
            canonical = _ATS_FIELD_MAP.get(ats_key)
            if canonical is None or value is None:
                continue
            if canonical not in mapped or (
                not _is_usable_field(canonical, mapped[canonical]) and _is_usable_field(canonical, value)
            ):
                mapped[canonical] = value

        name = _str(mapped.get("full_name"))
        email_value = mapped.get("email")
        emails = _strings(email_value)

        if not normalize_name(name)[0] and not any(normalize_email(email)[0] for email in emails):
            logger.debug("ATS record %d skipped: no name or email", index)
            return None

        # Parse skills — can be list or comma-string
        skills_raw = _parse_skills(mapped.get("skills"))

        # Parse experience
        experience = _parse_experience(mapped.get("experience"), mapped)

        # Parse education
        education = _parse_education(mapped.get("education"))

        # Links
        links = {}
        for link_field in ("linkedin", "github", "portfolio"):
            val = _str(mapped.get(link_field))
            if val:
                links[link_field] = val

        return RawExtraction(
            source_id=self.source_id,
            source_type=self.source_type,
            extracted_at=datetime.now(timezone.utc),
            base_confidence=self.BASE_CONFIDENCE,
            full_name=name,
            emails=emails,
            phones=_strings(mapped.get("phone")),
            location_raw=_str(mapped.get("location")),
            headline=_str(mapped.get("headline")),
            years_experience=normalize_years_experience(mapped.get("years_experience")),
            skills_raw=skills_raw,
            experience=experience,
            education=education,
            links=links,
            record_key=f"{self.file_path.absolute()}:{index}",
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _invalid_json_constant(value: str) -> None:
    raise ValueError(f"{value} is not a JSON value")


def _str(val: Any) -> Optional[str]:
    if isinstance(val, bool) or not isinstance(val, (str, int, float)):
        return None
    if isinstance(val, float) and not isfinite(val):
        return None
    s = str(val).strip()
    return s if s else None


def _strings(value: Any) -> List[str]:
    values = value if isinstance(value, list) else [value]
    return [text for item in values if (text := _str(item))]


def _first_text(record: dict, *keys: str) -> str | None:
    return next((text for key in keys if (text := _str(record.get(key)))), None)


def _is_usable_field(field: str, value: Any) -> bool:
    if field == "full_name":
        return normalize_name(_str(value))[0] is not None
    if field == "email":
        return any(normalize_email(email)[0] for email in _strings(value))
    if field == "phone":
        return any(normalize_phone(phone)[0] for phone in _strings(value))
    if field == "years_experience":
        return normalize_years_experience(value) is not None
    if field == "skills":
        return bool(_parse_skills(value))
    if field == "experience":
        return bool(_parse_experience(value, {}))
    if field == "education":
        return bool(_parse_education(value))
    return _str(value) is not None


def _parse_skills(val: Any) -> List[str]:
    if not val:
        return []
    if isinstance(val, list):
        return _strings(val)
    if isinstance(val, str):
        import re
        return [s.strip() for s in re.split(r"[,;|]", val) if s.strip()]
    return []


def _parse_experience(exp_val: Any, mapped: dict) -> List[dict]:
    """Parse experience — either a list of job objects or a current company/title pair."""
    entries = []

    if isinstance(exp_val, list):
        for job in exp_val:
            if not isinstance(job, dict):
                continue
            company = _first_text(job, "company", "employer", "organization")
            title = _first_text(job, "title", "jobTitle", "job_title")
            if not company and not title:
                continue
            entries.append({
                "company": company or "",
                "title": title or "",
                "start": _first_text(job, "start", "startDate", "start_date"),
                "end": _first_text(job, "end", "endDate", "end_date"),
                "is_current": any(str(job.get(key)).strip().lower() in ("true", "1")
                                  for key in ("current", "isCurrent", "is_current")),
                "summary": _first_text(job, "summary", "description"),
            })
    if not entries:
        # Fallback: top-level current_company + title
        company = _str(mapped.get("current_company"))
        title = _str(mapped.get("title"))
        if company or title:
            entries.append({
                "company": company or "",
                "title": title or "",
                "start": None,
                "end": None,
                "is_current": True,
                "summary": None,
            })

    return entries


def _parse_education(edu_val: Any) -> List[dict]:
    if not isinstance(edu_val, list):
        return []
    entries = []
    for edu in edu_val:
        if not isinstance(edu, dict):
            continue
        institution = _first_text(edu, "institution", "school", "university")
        if not institution:
            continue
        entries.append({
            "institution": institution,
            "degree": _first_text(edu, "degree", "qualification"),
            "field": _first_text(edu, "field", "major", "fieldOfStudy"),
            "end_year": edu.get("endYear") or edu.get("end_year") or edu.get("graduationYear"),
        })
    return entries
