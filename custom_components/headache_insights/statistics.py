"""Descriptive metrics for local calendar windows and UTC intervals."""

from datetime import datetime, timedelta, timezone
from statistics import mean, median


def summarize(records, begin, end, zone):
    starts = [record for record in records if begin <= record["start"] < end]
    closed = [record for record in starts if record["end"] is not None]
    pain = [record["pain"] for record in starts if record["pain"] is not None]
    duration = [record["end"] - record["start"] for record in closed]
    intervals = []
    days = set()
    for record in records:
        left = max(begin, record["start"])
        right = min(end, record["end"]) if record["end"] is not None else left
        if right > left:
            intervals.append((left, right))
            first = datetime.fromtimestamp(left, zone).date()
            last = (datetime.fromtimestamp(right, timezone.utc) - timedelta(microseconds=1)).astimezone(zone).date()
            days.update(first + timedelta(days=i) for i in range((last - first).days + 1))
        elif begin <= record["start"] < end:
            days.add(datetime.fromtimestamp(record["start"], zone).date())
    gross = sum(right - left for left, right in intervals)
    merged = []
    for left, right in sorted(intervals):
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(right, merged[-1][1])
        else:
            merged.append([left, right])
    return {
        "starts": len(starts),
        "days": len(days),
        "records": len(records),
        "closed": len(closed),
        "unknown_duration": sum(record["status"] == "unknown" for record in starts),
        "active": sum(record["status"] == "active" for record in starts),
        "duration_gross": gross if intervals or closed else None,
        "duration_unique": sum(right - left for left, right in merged) if intervals or closed else None,
        "duration_mean": mean(duration) if duration else None,
        "duration_median": median(duration) if duration else None,
        "pain_mean": mean(pain) if pain else None,
        "pain_median": median(pain) if pain else None,
        "pain_n": len(pain),
        "last_start": max((record["start"] for record in starts), default=None),
    }
