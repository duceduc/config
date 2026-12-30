"""Validation and timestamp normalization for the diary."""

from datetime import datetime, timezone
from math import isfinite
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class DiaryError(Exception):
    """A safe, machine-readable diary error."""


DETAILS = (
    "category", "location", "symptoms", "prodrome", "factors", "impact",
    "medication", "relief", "notes",
)


def local_zone(name):
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        raise DiaryError("invalid_timezone") from None


def instant(value, zone=None):
    """Accept an explicit offset, or an unambiguous local wall time."""
    try:
        if "T" not in value or len(value) > 40:
            raise ValueError
        parsed = datetime.fromisoformat(value)
        if not 1900 <= parsed.year <= 2200:
            raise ValueError
        if parsed.tzinfo is None:
            if zone is None:
                raise ValueError
            candidates = {
                candidate.astimezone(timezone.utc)
                for fold in (0, 1)
                if (candidate := parsed.replace(tzinfo=zone, fold=fold))
                .astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) == parsed
            }
            if len(candidates) != 1:
                raise DiaryError("ambiguous_local_time")
            parsed = parsed.replace(tzinfo=zone)
        return parsed
    except (OverflowError, ValueError):
        raise DiaryError("invalid_time") from None


MAX_MEDICATION_EVENTS = 10
MEDICATION_FIELDS = {"name": 80, "dose": 24, "unit": 24, "time": 40}


def medication_events(value, zone, now):
    if not isinstance(value, list) or len(value) > MAX_MEDICATION_EVENTS:
        raise DiaryError("invalid_medication_event")
    result = []
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != MEDICATION_FIELDS.keys() or any(
            not isinstance(entry[key], str) or not entry[key].strip() or len(entry[key]) > limit
            for key, limit in MEDICATION_FIELDS.items()
        ):
            raise DiaryError("invalid_medication_event")
        taken = instant(entry["time"], zone)
        if taken > now:
            raise DiaryError("invalid_medication_event")
        result.append({**{key: entry[key].strip() for key in ("name", "dose", "unit")},
                       "time": taken.isoformat()})
    if len(json.dumps(result, ensure_ascii=False)) > 4000:
        raise DiaryError("invalid_medication_event")
    return result


def episode(payload, zone, now):
    start = instant(payload.get("start", now.astimezone(zone).isoformat()), zone)
    end_input = payload.get("end")
    end = instant(end_input, zone) if end_input else None
    status = payload["status"]
    if (status == "closed") != (end is not None) or (
        end is not None and end < start
    ) or start > now or (end is not None and end > now):
        raise DiaryError("invalid_interval")
    pain = payload.get("pain")
    if pain is not None and (not isfinite(pain) or not 0 <= pain <= 10):
        raise DiaryError("invalid_pain")
    events = medication_events(payload.get("medication_events", []), zone, now)
    return {
        **({"medication_events": events} if events else {}),
        "start": start.timestamp(),
        "end": end.timestamp() if end is not None else None,
        "status": status,
        "timezone": zone.key,
        "offset_minutes": int(start.utcoffset().total_seconds() / 60),
        "end_offset_minutes": int(end.utcoffset().total_seconds() / 60) if end is not None else None,
        "pain": pain,
        **{field: payload.get(field, "").strip() for field in DETAILS},
    }
