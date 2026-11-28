"""
csv_adapter.py — Recruiter CSV source adapter.

Expected columns (flexible — mapped via header normalization):
  name / full_name, email, phone, current_company, title / job_title,
  location, linkedin, github, skills, headline

Missing columns → field is None, never an error.
Malformed rows → skipped with a warning.
"""
from __future__ import annotations

import csv
import io
import logging
from codecs import BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

try:
    import chardet
    _CHARDET_AVAILABLE = True
except ImportError:
    _CHARDET_AVAILABLE = False

from transformer.adapters.base import SourceAdapter
from transformer.models.canonical import RawExtraction
from transformer.normalizers.date_norm import normalize_years_experience
from transformer.normalizers.email import normalize_email
from transformer.normalizers.name import normalize_name
from transformer.normalizers.phone import normalize_phone

logger = logging.getLogger(__name__)

# Canonical column name → list of accepted aliases (all lowercase)
_HEADER_ALIASES = {
    "full_name": ["name", "full_name", "fullname", "candidate_name", "candidate name"],
    "email": ["email", "email_address", "e-mail", "e_mail"],
    "phone": ["phone", "phone_number", "mobile", "cell", "telephone"],
    "current_company": ["current_company", "company", "employer", "organization"],
    "title": ["title", "job_title", "current_title", "position", "role"],
    "location": ["location", "city", "address", "loc"],
    "linkedin": ["linkedin", "linkedin_url", "linkedin url"],
    "github": ["github", "github_url", "github url"],
    "skills": ["skills", "skill_set", "technologies", "tech_stack"],
    "headline": ["headline", "summary", "bio", "about"],
    "years_experience": ["years_experience", "years_of_experience", "years experience", "years of experience"],
}


class CSVAdapter(SourceAdapter):
    source_type = "csv"
    BASE_CONFIDENCE = 0.85

    def __init__(self, file_path: str):
        self.file_path = Path(file_path)
        self.source_id = f"csv:{self.file_path.name}"

    def extract(self) -> List[RawExtraction]:
        self.failure = None
        try:
            raw_bytes = self.file_path.read_bytes()
        except OSError as exc:
            return self._fail("Could not read CSV", file=self.file_path, error=exc)

        if not raw_bytes.strip():
            self._warn("Empty file", file=str(self.file_path))
            return []

        encoding = self._detect_encoding(raw_bytes)
        try:
            text = raw_bytes.decode(encoding)
        except (LookupError, UnicodeError) as exc:
            return self._fail("CSV decoding failed", file=self.file_path, error=exc)

        return self._parse_csv(text.lstrip("\ufeff"))

    def _parse_csv(self, text: str) -> List[RawExtraction]:
        results = []
        try:
            reader = filter(None, csv.reader(io.StringIO(text, newline=""), strict=True))
            headers = next(reader, None)
            if headers is None:
                self._warn("No headers found")
                return []

            col_map = self._build_column_map(headers)
            if "full_name" not in col_map and "email" not in col_map:
                return self._fail("CSV needs a name or email column", file=self.file_path)
            self._info(
                "Parsed headers",
                mapped_columns=str(list(col_map.keys())),
            )

            for row_num, row in enumerate(reader, start=2):
                if len(row) > len(headers):
                    self._report_failure("CSV rows have extra columns", row=row_num)
                    continue
                extraction = self._parse_row(row, col_map, row_num)
                if extraction:
                    results.append(extraction)

        except csv.Error as exc:
            self._report_failure("CSV parse error", error=exc)

        self._info("Extraction complete", candidates_found=len(results))
        return results

    def _parse_row(
        self, row: list[str], col_map: dict[str, list[int]], row_num: int
    ) -> Optional[RawExtraction]:
        def get(canonical: str, normalize=None) -> Optional[str]:
            first = None
            columns = col_map.get(canonical, [])
            for index in columns:
                if index >= len(row) or not (value := row[index].strip()):
                    continue
                if len(columns) == 1 or normalize is None or normalize(value)[0]:
                    return value
                if first is None:
                    first = value
            return first

        name = get("full_name", normalize_name)
        email = get("email", normalize_email)
        phone = get("phone", normalize_phone)

        # Need at least one usable identity field to make this row useful.
        # An invalid email string by itself should not become an "unknown"
        # candidate that later fails custom required-field projections.
        if not normalize_name(name)[0] and not normalize_email(email)[0]:
            logger.debug("Row %d skipped: no name or email", row_num)
            return None

        skills_raw = []
        skills_str = get("skills")
        if skills_str:
            # Split on comma, semicolon, pipe
            import re
            skills_raw = [s.strip() for s in re.split(r"[,;|]", skills_str) if s.strip()]

        # Build experience entry from current company/title if present
        experience = []
        company = get("current_company")
        title = get("title")
        if company or title:
            experience.append({
                "company": company or "",
                "title": title or "",
                "start": None,
                "end": None,
                "is_current": True,
                "summary": None,
            })

        warnings = []
        links = {}
        linkedin = get("linkedin")
        github = get("github")
        if linkedin:
            links["linkedin"] = linkedin
        if github:
            links["github"] = github

        return RawExtraction(
            source_id=self.source_id,
            source_type=self.source_type,
            extracted_at=datetime.now(timezone.utc),
            base_confidence=self.BASE_CONFIDENCE,
            full_name=name,
            emails=[email] if email else [],
            phones=[phone] if phone else [],
            location_raw=get("location"),
            headline=get("headline"),
            years_experience=normalize_years_experience(get("years_experience")),
            skills_raw=skills_raw,
            experience=experience,
            links=links,
            warnings=warnings,
            record_key=f"{self.file_path.absolute()}:{row_num}",
        )

    def _build_column_map(self, headers: List[str]) -> dict[str, list[int]]:
        """Keep matching columns in alias order, including repeated headers."""
        normalized: dict[str, list[int]] = {}
        for index, header in enumerate(headers):
            normalized.setdefault(header.lower().strip(), []).append(index)
        col_map = {}
        for canonical, aliases in _HEADER_ALIASES.items():
            columns = [index for alias in aliases for index in normalized.get(alias, [])]
            if columns:
                col_map[canonical] = columns
        return col_map

    def _detect_encoding(self, raw_bytes: bytes) -> str:
        if raw_bytes.startswith((BOM_UTF32_BE, BOM_UTF32_LE)):
            return "utf-32"
        if raw_bytes.startswith((BOM_UTF16_BE, BOM_UTF16_LE)):
            return "utf-16"

        # Prefer UTF-8 when the bytes are valid, even when chardet is absent.
        try:
            raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
        else:
            return "utf-8-sig"
        if _CHARDET_AVAILABLE:
            detected = chardet.detect(raw_bytes)
            enc = detected.get("encoding") or "utf-8"
            logger.debug("Encoding detected: %s (confidence %.2f)", enc, detected.get("confidence", 0))
            return enc
        return "utf-8"
