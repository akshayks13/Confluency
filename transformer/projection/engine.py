"""
engine.py — Projection Engine.

Takes a CanonicalCandidate and a ProjectionConfig and produces
a plain dict ready for JSON serialization.

The canonical record is NEVER mutated — projection produces a new view.

Path resolution supports:
  - "field"             → candidate.field
  - "field[0]"          → candidate.field[0]
  - "field[0].subfield" → candidate.field[0].subfield
  - "field[*].subfield" → [item.subfield for item in candidate.field]
"""
from __future__ import annotations

import dataclasses
import operator
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from transformer.models.canonical import (
    CanonicalCandidate,
    ProjectionValidationError,
    format_utc,
)
from transformer.projection.config import FILTER_EXPRESSION, FieldSpec, ProjectionConfig, validate_field_specs
from transformer.projection.transformers import apply_transform

_INDEX_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9_]*)\[(\d+|\*)\]")
_COMPARISONS = {
    ">": operator.gt,
    "<": operator.lt,
    ">=": operator.ge,
    "<=": operator.le,
    "=": operator.eq,
    "==": operator.eq,
    "!=": operator.ne,
}


class ProjectionEngine:
    """
    Config-driven view layer over the canonical record.
    Zero knowledge of source-specific logic.
    """

    def __init__(self, config: ProjectionConfig):
        validate_field_specs(config.fields)
        self.config = config

    def project(self, candidate: CanonicalCandidate) -> Dict[str, Any]:
        """
        Project a canonical candidate into an output dict.
        Raises ProjectionValidationError if required fields are missing.
        """
        fields = tuple(self.config.fields)
        validate_field_specs(fields)
        if not fields:
            return self._project_full(candidate)

        # candidate_id is always emitted — it is the identity key for all downstream systems
        output: Dict[str, Any] = {"candidate_id": candidate.candidate_id}
        errors: List[str] = []
        explicit_targets = set()

        for spec in fields:
            target = spec.target or spec.source
            explicit_targets.add(target.split(".", 1)[0])
            try:
                value = self._resolve_path(candidate, spec.source)
                value = self._apply_filter(value, spec.filter)
                if spec.required and _is_missing(value):
                    errors.append(spec.source)
                    continue
                value = self._apply_transform(value, spec.transform)
                value = self._apply_missing_policy(value, spec, candidate)
            except ProjectionValidationError:
                errors.append(spec.source)
                continue

            if value is _OMIT_SENTINEL:
                continue   # omit policy

            _set_nested(output, target, value)

        if errors:
            raise ProjectionValidationError(
                f"Required fields missing in projection: {errors}"
            )

        # Optionally append provenance
        if self.config.provenance and candidate.provenance and "provenance" not in explicit_targets:
            output["provenance"] = [
                _serialize_provenance(p) for p in candidate.provenance
            ]

        # Optionally append confidence
        if self.config.confidence and "overall_confidence" not in explicit_targets:
            output["overall_confidence"] = candidate.overall_confidence

        return output

    # ------------------------------------------------------------------
    # Full canonical output (no field specs)
    # ------------------------------------------------------------------

    def _project_full(self, candidate: CanonicalCandidate) -> Dict[str, Any]:
        """Serialize the full canonical record to a dict."""
        out: Dict[str, Any] = {
            "candidate_id": candidate.candidate_id,
            "full_name": candidate.full_name,
            "emails": list(candidate.emails),
            "phones": list(candidate.phones),
            "location": _serialize_location(candidate.location),
            "links": _serialize_links(candidate.links),
            "headline": candidate.headline,
            "years_experience": candidate.years_experience,
            "skills": [_serialize_skill(s) for s in candidate.skills],
            "experience": [_serialize_experience(e) for e in candidate.experience],
            "education": [_serialize_education(e) for e in candidate.education],
        }

        if self.config.confidence:
            out["overall_confidence"] = candidate.overall_confidence

        if self.config.provenance:
            out["provenance"] = [_serialize_provenance(p) for p in candidate.provenance]

        out["sources_ingested"] = list(candidate.sources_ingested)
        out["pipeline_version"] = candidate.pipeline_version
        out["created_at"] = format_utc(candidate.created_at)

        return out

    # ------------------------------------------------------------------
    # Path resolution
    # ------------------------------------------------------------------

    def _resolve_path(self, candidate: CanonicalCandidate, path: str) -> Any:
        """
        Resolve a dot-path (with optional array indexing) against the canonical record.
        Returns None if the path resolves to nothing — never raises.
        """
        return _serialize_value(self._resolve_parts(candidate, path.split(".")))

    def _resolve_parts(self, current: Any, parts: list[str]) -> Any:
        if current is None or not parts:
            return current

        part, *rest = parts
        indexed = _INDEX_RE.fullmatch(part)
        if not indexed:
            return self._resolve_parts(_get_attr(current, part), rest)

        field, index = indexed.groups()
        items = _get_attr(current, field)
        if not isinstance(items, list):
            return None
        if index == "*":
            return [self._resolve_parts(item, rest) for item in items]
        index = index.lstrip("0") or "0"
        if len(index) > len(str(len(items))):
            return None
        position = int(index)
        return self._resolve_parts(items[position], rest) if position < len(items) else None

    # ------------------------------------------------------------------
    # Filter / Transform / Missing policy
    # ------------------------------------------------------------------

    def _apply_filter(self, value: Any, filter_spec: Optional[str]) -> Any:
        """
        Apply a filter expression to a list.
        Supports: "confidence > 0.7", "is_current = true"
        """
        if not filter_spec or not isinstance(value, list):
            return value

        match = FILTER_EXPRESSION.fullmatch(filter_spec.strip())
        if match is None:
            return value  # Config validation rejects malformed expressions.

        attr, comparator, threshold_text = match.groups()
        compare = _COMPARISONS[comparator]
        if threshold_text.lower() in ("true", "false"):
            threshold = threshold_text.lower() == "true"
        else:
            try:
                threshold = float(threshold_text)
            except ValueError:
                threshold = threshold_text

        filtered = []
        for item in value:
            item_val = _get_attr(item, attr)
            if item_val is None:
                continue
            try:
                if compare(item_val, threshold):
                    filtered.append(item)
            except TypeError:
                continue

        return filtered

    def _apply_transform(self, value: Any, transform_spec: Optional[str]) -> Any:
        if not transform_spec:
            return value
        # Serialize to dict/primitive first so transforms work on plain types
        return apply_transform(transform_spec, value)

    def _apply_missing_policy(
        self, value: Any, spec: FieldSpec, candidate: CanonicalCandidate
    ) -> Any:
        """Apply missing value policy when value is None or empty list."""
        if not _is_missing(value):
            return value

        effective_policy = spec.missing_policy or self.config.missing_value_policy

        if spec.required or effective_policy == "error":
            raise ProjectionValidationError(
                f"Required field '{spec.source}' is missing for candidate {candidate.candidate_id}"
            )
        elif effective_policy == "omit":
            return _OMIT_SENTINEL
        else:  # "null"
            return None


# ---------------------------------------------------------------------------
# Sentinel for "omit this field"
# ---------------------------------------------------------------------------

class _OmitSentinel:
    pass

_OMIT_SENTINEL = _OmitSentinel()


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------

def _get_attr(obj: Any, name: str) -> Any:
    """Resolve data fields without exposing methods or other attributes."""
    if isinstance(obj, dict):
        return obj.get(name)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        if any(field.name == name for field in dataclasses.fields(obj)):
            return getattr(obj, name)
    return None


def _is_missing(value: Any) -> bool:
    if isinstance(value, list):
        return all(_is_missing(item) for item in value)
    return value is None or value in ("", {})


def _serialize_value(val: Any) -> Any:
    """Convert dataclass instances to dicts for output."""
    if val is None:
        return None
    if dataclasses.is_dataclass(val) and not isinstance(val, type):
        return _serialize_dataclass(val)
    if isinstance(val, list):
        return [_serialize_value(v) for v in val]
    if isinstance(val, dict):
        return {key: _serialize_value(value) for key, value in val.items()}
    if isinstance(val, datetime):
        return format_utc(val)
    return val


def _serialize_dataclass(obj: Any) -> Dict[str, Any]:
    """Shallow serialize a dataclass to a dict, skipping private fields."""
    result = {}
    for f in dataclasses.fields(obj):
        if f.name.startswith("_"):
            continue
        result[f.name] = _serialize_value(getattr(obj, f.name))
    return result


def _set_nested(d: dict, path: str, value: Any) -> None:
    """Set a value at a dot-path in a dict, creating intermediate dicts."""
    parts = path.split(".", 1)
    if len(parts) == 1:
        d[path] = value
    else:
        if parts[0] not in d or not isinstance(d[parts[0]], dict):
            d[parts[0]] = {}
        _set_nested(d[parts[0]], parts[1], value)


def _serialize_location(loc) -> Optional[Dict]:
    if not loc or loc.is_empty():
        return None
    return {"city": loc.city, "region": loc.region, "country": loc.country}


def _serialize_links(links) -> Dict:
    if not links:
        return {}
    return {
        "linkedin": links.linkedin,
        "github": links.github,
        "portfolio": links.portfolio,
        "other": list(links.other),
    }


def _serialize_skill(skill) -> Dict:
    return {
        "name": skill.name,
        "confidence": skill.confidence,
        "sources": list(skill.sources),
        "aliases_seen": list(skill.aliases_seen),
    }


def _serialize_experience(exp) -> Dict:
    return {
        "company": exp.company,
        "title": exp.title,
        "start": exp.start,
        "end": exp.end,
        "is_current": exp.is_current,
        "summary": exp.summary,
    }


def _serialize_education(edu) -> Dict:
    return {
        "institution": edu.institution,
        "degree": edu.degree,
        "field": edu.field_of_study,
        "end_year": edu.end_year,
    }


def _serialize_provenance(prov) -> Dict:
    return {
        "field": prov.field,
        "source": prov.source,
        "method": prov.method,
        "raw_value": prov.raw_value,
        "normalized_value": str(prov.normalized_value) if prov.normalized_value is not None else None,
        "confidence": prov.confidence,
        "extracted_at": format_utc(prov.extracted_at),
        "conflict": prov.conflict,
        "conflict_resolution": prov.conflict_resolution,
    }
