"""Validate numeric HA states without turning missing readings into zero."""

from datetime import datetime
import math


def number(raw):
    if type(raw) not in (str, int, float) or (isinstance(raw, str) and len(raw) > 80):
        return None
    try:
        value = float(raw)
    except (ValueError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def reading(state, attribute, expected_unit, stale_minutes, now: datetime):
    result = {"status": "missing", "value": None, "unit": expected_unit or None, "reported_at": None}
    if state is None:
        return result
    reported = state.last_reported
    result["reported_at"] = reported.isoformat()
    raw_unit = state.attributes.get(f"{attribute}_unit" if attribute else "unit_of_measurement")
    actual_unit = raw_unit.strip() if isinstance(raw_unit, str) and len(raw_unit) <= 48 else ""
    result["unit"] = actual_unit or expected_unit or None
    if state.state in ("unknown", "unavailable"):
        result["status"] = state.state
        return result
    raw = state.attributes.get(attribute) if attribute else state.state
    if raw is None:
        return result
    value = number(raw)
    if value is None:
        result["status"] = "non_numeric"
    elif actual_unit and expected_unit and actual_unit != expected_unit:
        result["status"] = "unit_mismatch"
        result["expected_unit"] = expected_unit
    else:
        age_seconds = (now - reported).total_seconds()
        status = "stale" if age_seconds > stale_minutes * 60 else "ok"
        result.update(status=status, value=value, fresh_for=max(0, stale_minutes * 60 - age_seconds))
    return result
