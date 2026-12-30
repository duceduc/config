"""Personal reports for completed local calendar months."""

from collections import Counter
import re

from .analytics import Window, difference, midnight, month_start, period_records
from .statistics import summarize

CALCULATION_VERSION = 1
GROUPS = ("category", "factors", "symptoms", "impact", "medication", "relief")


def distribution(episodes, field):
    counts = Counter()
    labels = {}
    filled = 0
    for episode in episodes:
        raw = episode[field]
        values = [raw] if field == "category" else re.split(r"[,\n]", raw)
        unique = {}
        for value in values:
            label = value.strip()
            if label:
                unique.setdefault(label.casefold(), label)
        if unique:
            filled += 1
        counts.update(unique.keys())
        for key, label in unique.items():
            labels.setdefault(key, label)
    leaders = sorted(counts, key=lambda key: (-counts[key], key))
    return {
        "filled": filled,
        "total": len(episodes),
        "distinct": len(counts),
        "items": [{"label": labels[key], "count": counts[key]} for key in leaders[:5]],
    }


def month_windows(month):
    return [Window(month_start(month, offset), month_start(month, offset + 1)) for offset in (0, -1, -12)]


def report(month, windows, records, zone):
    summaries = []
    selected = []
    for index, window in enumerate(windows):
        first, end = midnight(window.start, zone), midnight(window.end, zone)
        matching = period_records(records, first, end)
        if index == 0:
            selected = [episode for episode in matching if first <= episode["start"] < end]
        summaries.append({
            "month": window.start.strftime("%Y-%m"),
            "calendar_days": (window.end - window.start).days,
            **summarize(matching, first, end, zone),
        })
    return {
        "month": month.strftime("%Y-%m"),
        "timezone": zone.key,
        "calculation_version": CALCULATION_VERSION,
        "periods": summaries,
        "changes": [difference(summaries[0], baseline) for baseline in summaries[1:]],
        "groups": {field: distribution(selected, field) for field in GROUPS},
    }
