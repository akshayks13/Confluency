"""
schema_validator.py — Output schema validation.

Validates the projected output dict against the canonical output schema.
Uses jsonschema for validation. Semantic checks are separate (cross-field).
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from math import isfinite
from typing import Any, Dict, List, Optional, Tuple

try:
    import jsonschema
    _JSONSCHEMA_AVAILABLE = True
except ImportError:
    _JSONSCHEMA_AVAILABLE = False

logger = logging.getLogger(__name__)
_E164_PATTERN = r"^\+[1-9][0-9]{6,14}(?![\s\S])"


def _is_json_number(value: Any) -> bool:
    return type(value) is int or (type(value) is float and isfinite(value))


if _JSONSCHEMA_AVAILABLE:
    _json_types = jsonschema.Draft7Validator.TYPE_CHECKER.redefine(
        "number", lambda checker, value: _is_json_number(value)
    )
    _JsonValidator = jsonschema.validators.extend(jsonschema.Draft7Validator, type_checker=_json_types)


# JSON Schema for the default canonical output
_DEFAULT_OUTPUT_SCHEMA = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "CandidateProfile",
    "type": "object",
    "required": ["candidate_id"],
    "properties": {
        "candidate_id": {"type": "string", "minLength": 1},
        "full_name": {"type": ["string", "null"]},
        "emails": {
            "type": "array",
            "items": {"type": "string", "pattern": "^[^@]+@[^@]+\\.[^@]+$"}
        },
        "phones": {
            "type": "array",
            "items": {"type": "string", "pattern": _E164_PATTERN}
        },
        "location": {
            "type": ["object", "null"],
            "properties": {
                "city": {"type": ["string", "null"]},
                "region": {"type": ["string", "null"]},
                "country": {"type": ["string", "null"], "maxLength": 2},
            },
        },
        "headline": {"type": ["string", "null"]},
        "years_experience": {"type": ["number", "null"]},
        "skills": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "confidence"],
                "properties": {
                    "name": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "sources": {"type": "array", "items": {"type": "string"}},
                }
            }
        },
        "experience": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["company", "title"],
                "properties": {
                    "company": {"type": "string"},
                    "title": {"type": "string"},
                    "start": {"type": ["string", "null"]},
                    "end": {"type": ["string", "null"]},
                    "is_current": {"type": "boolean"},
                    "summary": {"type": ["string", "null"]},
                }
            }
        },
        "education": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["institution"],
                "properties": {
                    "institution": {"type": "string"},
                    "degree": {"type": ["string", "null"]},
                    "field": {"type": ["string", "null"]},
                    "end_year": {"type": ["integer", "null"]},
                }
            }
        },
        "overall_confidence": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
        },
        "provenance": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["field", "source", "method"],
                "properties": {
                    "field": {"type": "string"},
                    "source": {"type": "string"},
                    "method": {"type": "string"},
                    "confidence": {"type": "number"},
                    "conflict": {"type": "boolean"},
                }
            }
        },
        "pipeline_version": {"type": "string"},
        "sources_ingested": {"type": "array", "items": {"type": "string"}},
    },
    "additionalProperties": True,
}


def validate_output(
    output: Dict[str, Any],
    schema: Dict[str, Any] = None,
) -> Tuple[bool, List[str]]:
    """
    Validate an output dict against the JSON schema.
    Returns (is_valid, [error_messages]).
    Never raises — returns errors as a list.
    """
    if not isinstance(output, dict):
        return False, ["[(root)] output must be an object"]
    effective_schema = _DEFAULT_OUTPUT_SCHEMA if schema is None else schema
    if not _JSONSCHEMA_AVAILABLE:
        if schema is not None:
            return False, ["[(schema)] Custom schema validation requires jsonschema"]
        messages = _check_default_schema(output, effective_schema)
        return not messages, messages

    if schema is not None:
        try:
            jsonschema.Draft7Validator.check_schema(effective_schema)
        except jsonschema.exceptions.SchemaError as exc:
            return False, [f"[(schema)] {exc.message}"]

    validator = _JsonValidator(effective_schema)
    errors = sorted(validator.iter_errors(output), key=lambda e: tuple(map(str, e.path)))

    messages = []
    for error in errors:
        path = ".".join(str(p) for p in error.path) or "(root)"
        messages.append(f"[{path}] {error.message}")
        logger.warning("schema_validation_error | path=%s | message=%s", path, error.message)

    if messages:
        logger.error(
            "schema_validation_failed | candidate_id=%s | error_count=%d",
            output.get("candidate_id", "unknown"),
            len(messages),
        )
    else:
        logger.debug("schema_validation_passed | candidate_id=%s", output.get("candidate_id"))

    return len(messages) == 0, messages


# Only the keywords in the built-in schema are needed for the fallback.
_SCHEMA_TYPES = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "null": lambda value: value is None,
    "boolean": lambda value: type(value) is bool,
    "number": _is_json_number,
    "integer": lambda value: type(value) is int or (type(value) is float and value.is_integer()),
}


def _check_default_schema(value: Any, schema: dict, path: str = "") -> list[str]:
    label = path or "(root)"
    types = schema["type"]
    accepted = [types] if isinstance(types, str) else types
    if not any(_SCHEMA_TYPES[kind](value) for kind in accepted):
        return [f"[{label}] Expected {' or '.join(accepted)}"]

    messages = []
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                messages.append(f"[{path + '.' if path else ''}{key}] Required field")
        for key, rule in schema.get("properties", {}).items():
            if key in value:
                nested_path = f"{path}.{key}" if path else key
                messages.extend(_check_default_schema(value[key], rule, nested_path))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            messages.extend(_check_default_schema(item, schema["items"], f"{path}.{index}"))
    elif isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", len(value)):
            messages.append(f"[{label}] Invalid string length")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            messages.append(f"[{label}] Invalid format")
    elif type(value) in (int, float):
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            messages.append(f"[{label}] Value outside the allowed range")
    return messages


def semantic_validate(output: Dict[str, Any]) -> List[str]:
    """
    Cross-field semantic checks that JSON schema cannot express.
    Returns list of warning strings (not errors — we never discard valid data).
    """
    warnings = []

    # Experience date order check
    for exp in _array(output, "experience"):
        if not isinstance(exp, dict):
            continue
        start = exp.get("start")
        end = exp.get("end")
        if isinstance(start, str) and isinstance(end, str) and start[:len(end)] > end[:len(start)]:
            warnings.append(
                f"Invalid date range for {exp.get('company')}: start={start} > end={end}"
            )

    # Education future year check
    current_year = datetime.now(timezone.utc).year
    for edu in _array(output, "education"):
        if not isinstance(edu, dict):
            continue
        end_year = edu.get("end_year")
        if type(end_year) is int and end_year > current_year + 10:
            warnings.append(
                f"Suspicious future education year {end_year} at {edu.get('institution')}"
            )

    # Phone format check (belt-and-suspenders over schema)
    for phone in _array(output, "phones"):
        if isinstance(phone, str) and not re.fullmatch(_E164_PATTERN, phone):
            warnings.append(f"Phone not in E.164 format: {phone}")

    return warnings


def _array(output: Dict[str, Any], field: str) -> list:
    value = output.get(field)
    return value if isinstance(value, list) else []
