"""Calendar windows and descriptive period comparisons."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .statistics import summarize

DAY = timedelta(days=1)


@dataclass(frozen=True)
class Window:
    start: date
    end: date
    partial: bool = False


def month_start(day, offset=0):
    year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return date(year, month + 1, 1)


def windows(first, last, today):
    end = min(last, today + DAY)
    if first >= end:
        return [], []
    selected = Window(first, end, last > today)
    days = end - first
    try:
        year_start = first.replace(year=first.year - 1)
    except ValueError:  # February 29
        year_start = first.replace(year=first.year - 1, day=28)
    periods = [selected, Window(first - days, first), Window(year_start, year_start + days)]
    anchor = end - DAY
    months = []
    for offset in range(-11, 1):
        start = month_start(anchor, offset)
        next_month = month_start(anchor, offset + 1)
        months.append(Window(start, min(next_month, end), end < next_month or today < next_month))
    return months, periods


def midnight(day, zone):
    return datetime.combine(day, time.min, zone).timestamp()


def period_records(records, begin, end):
    return [
        record for record in records
        if record["start"] < end
        and (record["start"] >= begin or (record["end"] is not None and record["end"] > begin))
    ]


def describe(window, records, zone):
    begin, end = midnight(window.start, zone), midnight(window.end, zone)
    stats = summarize(period_records(records, begin, end), begin, end, zone)
    return {
        "from": window.start.isoformat(),
        "through": (window.end - DAY).isoformat(),
        "partial": window.partial,
        **{key: stats[key] for key in ("records", "starts", "days", "duration_unique", "pain_mean", "pain_n")},
    }


def difference(selected, comparison):
    if not selected["records"] or not comparison["records"]:
        return None
    absolute = selected["starts"] - comparison["starts"]
    baseline = comparison["starts"]
    return {"starts": absolute, "percent": absolute / baseline * 100 if baseline else None}
