"""
transformers.py — Pluggable transform registry.

Each transform is a pure function registered by name.
Adding a new transform = adding a function + @register() decorator.
Zero changes to the projection engine.

Transform spec format: "name:arg1:arg2" (colon-separated)
"""
from __future__ import annotations

import re
from functools import lru_cache
from math import inf, isfinite
from typing import Any, Callable, Dict

from transformer.models.canonical import ConfigValidationError

_REGISTRY: Dict[str, Callable] = {}
_NUMBER = r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)"
_RANGE = re.compile(rf"\[\s*({_NUMBER})\s*,\s*({_NUMBER})?\s*\]\s*=\s*(.+)")


def register(name: str):
    """Decorator to register a transform function by name."""
    def decorator(fn: Callable) -> Callable:
        _REGISTRY[name] = fn
        return fn
    return decorator


def validate_transform_spec(transform_spec: str) -> None:
    name, _, args = transform_spec.partition(":")
    name = name.strip()
    if name not in _REGISTRY:
        raise ConfigValidationError(f"Unknown transform: {name!r}")
    if name == "map_range":
        _parse_ranges(args)
    elif name in ("round", "truncate"):
        try:
            int(args)
        except ValueError as exc:
            raise ConfigValidationError(f"{name} requires an integer argument") from exc


def apply_transform(transform_spec: str, value: Any) -> Any:
    """
    Apply a named transform to a value.
    Raises ConfigValidationError for unknown transforms.
    """
    if not transform_spec:
        return value
    parts = transform_spec.split(":", 1)
    name = parts[0].strip()
    args_str = parts[1] if len(parts) > 1 else ""

    if name not in _REGISTRY:
        raise ConfigValidationError(f"Unknown transform: '{name}'")

    return _REGISTRY[name](value, args_str)


# ---------------------------------------------------------------------------
# Built-in transforms
# ---------------------------------------------------------------------------

@register("pluck")
def pluck(value: Any, args: str) -> Any:
    """
    Extract a field from each item in a list.
    transform: "pluck:name"  →  [item["name"] for item in value]
    """
    field_name = args.strip()
    if not field_name:
        return value
    if isinstance(value, list):
        return [
            item.get(field_name) if isinstance(item, dict) else getattr(item, field_name, None)
            for item in value
        ]
    return value


@register("round")
def round_value(value: Any, args: str) -> Any:
    """
    Round a float to N decimal places.
    transform: "round:2"
    """
    try:
        decimals = int(args.strip())
        return round(float(value), decimals)
    except (ValueError, TypeError):
        return value


@register("upper")
def upper(value: Any, _args: str) -> Any:
    return str(value).upper() if value is not None else None


@register("lower")
def lower(value: Any, _args: str) -> Any:
    return str(value).lower() if value is not None else None


@register("truncate")
def truncate(value: Any, args: str) -> Any:
    """
    Truncate a string to N characters.
    transform: "truncate:100"
    """
    if value is None:
        return None
    try:
        n = int(args.strip())
        return str(value)[:n]
    except (ValueError, TypeError):
        return value


@register("join")
def join(value: Any, args: str) -> Any:
    """
    Join a list into a string with a separator.
    transform: "join:, "
    """
    sep = args if args else ", "
    if isinstance(value, list):
        return sep.join(str(v) for v in value if v is not None)
    return value


@register("first")
def first(value: Any, args: str) -> Any:
    """Return the first element of a list or one field from that element."""
    if isinstance(value, list):
        item = value[0] if value else None
        field = args.strip()
        if field:
            return item.get(field) if isinstance(item, dict) else None
        return item
    return value


@register("count")
def count(value: Any, _args: str) -> Any:
    """Return the length of a list."""
    if isinstance(value, list):
        return len(value)
    return 0 if value is None else 1


@register("bool_from_path")
def bool_from_path(value: Any, _args: str) -> bool:
    """Convert a value to boolean (truthy check)."""
    return bool(value)


@register("map_range")
def map_range(value: Any, args: str) -> Any:
    """
    Map a numeric value to a label based on ranges.
    transform: "map_range:[0,2]=Junior,[2,5]=Mid,[5,10]=Senior,[10,]=Staff"
    """
    ranges = _parse_ranges(args)
    try:
        num = float(value)
    except (ValueError, TypeError, OverflowError):
        return value

    for low, high, label in ranges:
        if low <= num < high:
            return label
    return str(value)


@lru_cache(maxsize=64)
def _parse_ranges(args: str) -> tuple[tuple[float, float, str], ...]:
    # Separator commas precede another range, while bound commas are inside brackets.
    ranges = []
    for spec in re.split(r",\s*(?=\[)", args):
        match = _RANGE.fullmatch(spec.strip())
        if match is None:
            raise ConfigValidationError(f"Invalid range rule: {spec!r}")
        low, high, label = match.groups()
        lower = float(low)
        upper = float(high) if high else inf
        if not isfinite(lower) or (high and not isfinite(upper)) or lower >= upper:
            raise ConfigValidationError(f"Invalid bounds in range rule: {spec!r}")
        ranges.append((lower, upper, label.strip()))
    return tuple(ranges)
