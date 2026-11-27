"""
config.py — Projection configuration DSL parser.

Parses YAML projection config into a ProjectionConfig object.
Validates the config at parse time — fail fast before processing any records.

Example YAML:
  version: "1.0"
  provenance: false
  confidence: true
  missing_value_policy: null   # null | omit | error
  fields:
    - source: "full_name"
      target: "candidate_name"
    - source: "emails[0]"
      target: "primary_email"
      required: true
    - source: "skills"
      target: "tech_skills"
      filter: "confidence > 0.7"
      transform: "pluck:name"
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence

try:
    import yaml
    _YAML_AVAILABLE = True
except ImportError:
    yaml = None  # type: ignore[assignment]
    _YAML_AVAILABLE = False

from transformer.models.canonical import ConfigValidationError
from transformer.projection.transformers import validate_transform_spec

logger = logging.getLogger(__name__)

MissingPolicy = Literal["null", "omit", "error"]

_VALID_MISSING_POLICIES = {"null", "omit", "error"}
_PATH_PART = r"[a-zA-Z][a-zA-Z0-9_]*(?:\[(?:[0-9]+|\*)\])?"
_SOURCE_PATH = re.compile(rf"{_PATH_PART}(?:\.{_PATH_PART})*")
FILTER_EXPRESSION = re.compile(r"([a-zA-Z][a-zA-Z0-9_]*)\s*(>=|<=|==|!=|>|<|=)\s*([^\s<>=!].*)")


@dataclass
class FieldSpec:
    source: str                              # Dot-path or array index into canonical record
    target: Optional[str] = None            # Output key name (defaults to source)
    required: bool = False                   # Override missing policy to "error"
    filter: Optional[str] = None            # Filter expression (e.g. "confidence > 0.7")
    transform: Optional[str] = None         # Transform spec (e.g. "pluck:name")
    missing_policy: Optional[MissingPolicy] = None  # Per-field override


@dataclass
class ProjectionConfig:
    version: str = "1.0"
    output_schema_name: str = "default"
    provenance: bool = True
    confidence: bool = True
    missing_value_policy: MissingPolicy = "null"
    fields: List[FieldSpec] = field(default_factory=list)

    @property
    def output_all_fields(self) -> bool:
        """If no fields specified, output the full canonical record."""
        return len(self.fields) == 0


def load_projection_config(path: str) -> ProjectionConfig:
    """Load and validate a projection config from a YAML file."""
    p = Path(path)
    if not p.exists():
        raise ConfigValidationError(f"Projection config not found: {path}")

    try:
        with open(p, "r", encoding="utf-8") as f:
            if _YAML_AVAILABLE:
                raw = yaml.safe_load(f)
            else:
                raw = _load_simple_yaml(f.read())
    except Exception as e:
        parser_name = "YAML" if _YAML_AVAILABLE else "simple YAML"
        raise ConfigValidationError(f"{parser_name} parse error in config {path}: {e}")

    if not isinstance(raw, dict):
        raise ConfigValidationError(f"Config must be a YAML mapping, got {type(raw).__name__}")

    return _parse_config(raw, source_path=str(p))


def default_projection_config() -> ProjectionConfig:
    """Return the default config — outputs all canonical fields with provenance."""
    return ProjectionConfig(
        version="1.0",
        output_schema_name="default",
        provenance=True,
        confidence=True,
        missing_value_policy="null",
        fields=[],   # Empty = output everything
    )


def _load_simple_yaml(text: str) -> Dict[str, Any]:
    """
    Parse the small YAML subset used by projection configs when PyYAML is not
    installed. Supports top-level scalars and a `fields:` list of flat maps.
    """
    result: Dict[str, Any] = {}
    current_list_key: Optional[str] = None
    current_item: Optional[Dict[str, Any]] = None

    for raw_line in text.splitlines():
        line = _strip_yaml_comment(raw_line).rstrip()
        if not line.strip():
            continue

        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()

        if indent == 0:
            current_item = None
            if stripped.endswith(":"):
                key = stripped[:-1].strip()
                result[key] = []
                current_list_key = key
                continue

            key, value = _split_yaml_pair(stripped)
            result[key] = _parse_yaml_scalar(value)
            current_list_key = None
            continue

        if current_list_key:
            if stripped.startswith("- "):
                item_text = stripped[2:].strip()
                current_item = {}
                result[current_list_key].append(current_item)
                if item_text:
                    key, value = _split_yaml_pair(item_text)
                    current_item[key] = _parse_yaml_scalar(value)
                continue

            if current_item is None:
                raise ValueError(f"nested value outside list item: {stripped}")
            key, value = _split_yaml_pair(stripped)
            current_item[key] = _parse_yaml_scalar(value)
            continue

        raise ValueError(f"unsupported indentation: {raw_line}")

    return result


def _strip_yaml_comment(line: str) -> str:
    in_quote: Optional[str] = None
    for i, char in enumerate(line):
        if char in ("'", '"'):
            if in_quote in (None, char):
                in_quote = None if in_quote == char else char
        elif char == "#" and in_quote is None:
            return line[:i]
    return line


def _split_yaml_pair(line: str) -> tuple[str, str]:
    if ":" not in line:
        raise ValueError(f"expected key/value pair: {line}")
    key, value = line.split(":", 1)
    key = key.strip()
    if not key:
        raise ValueError(f"empty key in line: {line}")
    return key, value.strip()


def _parse_yaml_scalar(value: str) -> Any:
    if value in ("", "null", "Null", "NULL", "~"):
        return None
    if value == "[]":
        return []
    if value in ("true", "True", "TRUE"):
        return True
    if value in ("false", "False", "FALSE"):
        return False
    if (
        (value.startswith('"') and value.endswith('"'))
        or (value.startswith("'") and value.endswith("'"))
    ):
        return value[1:-1]
    return value


def validate_field_specs(fields: Sequence[FieldSpec]) -> None:
    targets: set[str] = set()
    for spec in fields:
        if not isinstance(spec.source, str) or not _SOURCE_PATH.fullmatch(spec.source):
            raise ConfigValidationError(f"Invalid source path {spec.source!r}")

        target = spec.source if spec.target is None else spec.target
        if not isinstance(target, str) or not all(part.strip() for part in target.split(".")):
            raise ConfigValidationError(f"Invalid target {target!r}")

        if target.split(".", 1)[0] == "candidate_id" and (
            target != spec.source or target != "candidate_id" or spec.transform or spec.filter
        ):
            raise ConfigValidationError("candidate_id is reserved for the canonical ID")

        if any(
            target == previous or target.startswith(previous + ".") or previous.startswith(target + ".")
            for previous in targets
        ):
            raise ConfigValidationError(f"Overlapping projection target {target!r}")
        targets.add(target)

        if spec.filter is not None and (
            not isinstance(spec.filter, str) or not FILTER_EXPRESSION.fullmatch(spec.filter.strip())
        ):
            raise ConfigValidationError(f"Invalid filter {spec.filter!r} for {spec.source}")

        if spec.transform is not None:
            if not isinstance(spec.transform, str):
                raise ConfigValidationError(f"Invalid transform {spec.transform!r} for {spec.source}")
            try:
                validate_transform_spec(spec.transform)
            except ConfigValidationError as exc:
                raise ConfigValidationError(f"Invalid transform for {spec.source}: {exc}") from exc

        if spec.missing_policy is not None and spec.missing_policy not in ("null", "omit", "error"):
            raise ConfigValidationError(f"Invalid missing policy {spec.missing_policy!r} for {spec.source}")


def _parse_config(raw: Dict[str, Any], source_path: str) -> ProjectionConfig:
    missing_policy = raw.get("missing_value_policy")
    if missing_policy is None:
        missing_policy = "null"
    if not isinstance(missing_policy, str) or missing_policy not in _VALID_MISSING_POLICIES:
        raise ConfigValidationError(f"Invalid missing_value_policy {missing_policy!r}")

    def boolean(mapping: dict, key: str, default: bool) -> bool:
        value = mapping.get(key, default)
        if not isinstance(value, bool):
            raise ConfigValidationError(f"{key} must be true or false")
        return value

    raw_fields = raw.get("fields", [])
    if not isinstance(raw_fields, list):
        raise ConfigValidationError("fields must be a list")
    fields = []
    for i, spec in enumerate(raw_fields):
        if not isinstance(spec, dict) or "source" not in spec:
            raise ConfigValidationError(f"Field spec at index {i} must be a mapping with a source")
        fields.append(FieldSpec(
            source=spec["source"],
            target=spec.get("target"),
            required=boolean(spec, "required", False),
            filter=spec.get("filter"),
            transform=spec.get("transform"),
            missing_policy=spec.get("missing_policy"),
        ))

    validate_field_specs(fields)
    config = ProjectionConfig(
        version=str(raw.get("version", "1.0")),
        output_schema_name=str(raw.get("output_schema_name", "default")),
        provenance=boolean(raw, "provenance", True),
        confidence=boolean(raw, "confidence", True),
        missing_value_policy=missing_policy,
        fields=fields,
    )
    logger.info(
        "projection_config_loaded | path=%s | schema=%s | fields=%d | provenance=%s | confidence=%s",
        source_path,
        config.output_schema_name,
        len(fields),
        config.provenance,
        config.confidence,
    )
    return config
