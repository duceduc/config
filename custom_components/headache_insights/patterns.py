"""Exploratory comparisons of recorded onsets and matched reference windows."""

from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from statistics import median, quantiles

HOUR = 3600
DAY = 24 * HOUR
MIN_HOURS = 20
MIN_CASES = 20
MIN_REFERENCES = 40
HOLDOUT_CASES = 5
HOLDOUT_REFERENCES = 10


def local_match(anchor, days, zone):
    target = anchor + timedelta(days=days)
    options = {
        timestamp for fold in (0, 1)
        if datetime.fromtimestamp(timestamp := target.replace(fold=fold).timestamp(), zone)
        .replace(tzinfo=None) == target.replace(tzinfo=None)
    }
    return next(iter(options)) if len(options) == 1 else None


def window_value(anchor, buckets):
    end = int(anchor // HOUR) * HOUR
    values = [buckets[hour] for hour in range(end - DAY, end, HOUR) if hour in buckets]
    return median(values) if len(values) >= MIN_HOURS else None


def summarize(values):
    lower, _, upper = quantiles(values, n=4, method="inclusive")
    return {"median": median(values), "q1": lower, "q3": upper}


def clean_reference(anchor, intervals, starts):
    # Exclude an attack or its 24-hour aftermath anywhere in the lookback,
    # and keep the anchor at least 24 hours before the next recorded onset.
    end = int(anchor // HOUR) * HOUR
    index = bisect_left(starts, anchor + DAY) - 1
    return index < 0 or intervals[index][1] <= end - DAY


def calculate(records, buckets, first, last, zone, now=None):
    now = now or datetime.now(timezone.utc).timestamp()
    starts = sorted(record["start"] for record in records)
    midpoint = first + (last - first) / 2
    intersecting = sorted((record["start"], record["end"] if record["end"] is not None
                           else now if record["status"] == "active" else record["start"])
                          for record in records)
    intervals = []
    furthest = 0
    for start, end in intersecting:
        furthest = max(furthest, end + DAY)
        intervals.append((start, furthest))

    cases = [[], []]
    references = [[], []]
    covered = eligible = 0
    previously_used = []
    cluster_previous = None
    local_day = None
    if not starts:
        return result(eligible, covered, cases, references)
    # References stay within the diary's recorded span and the same time half.
    diary_first, diary_last = starts[0], starts[-1]
    for start in starts:
        day = datetime.fromtimestamp(start, zone)
        same_cluster = cluster_previous is not None and start - cluster_previous < DAY
        cluster_previous = start
        if same_cluster or day.date() == local_day:
            local_day = day.date()
            continue
        local_day = day.date()
        if not first <= start < last:
            continue
        half = int(start >= midpoint)
        lo, hi = (first, midpoint) if half == 0 else (midpoint, last)
        if int(start // HOUR) * HOUR - DAY < lo:
            continue
        eligible += 1
        value = window_value(start, buckets)
        if value is None:
            continue
        covered += 1
        candidates = []
        for distance in (7, -7, 14, -14, 21, -21, 28, -28):
            control = local_match(day, distance, zone)
            if control is None or not max(lo + DAY, diary_first + DAY) <= control < min(hi, diary_last):
                continue
            if (not clean_reference(control, intervals, starts) or
                    any(abs(other - control) < DAY for other in previously_used + candidates)):
                continue
            control_value = window_value(control, buckets)
            if control_value is None:
                continue
            candidates.append(control)
            if len(candidates) == 3:
                break
        if len(candidates) >= 2:
            cases[half].append(value)
            references[half].extend(window_value(control, buckets) for control in candidates)
            previously_used.extend(candidates)
    return result(eligible, covered, cases, references)


def result(eligible, covered, cases, references):
    onset = cases[0] + cases[1]
    reference = references[0] + references[1]
    output = {"eligible": eligible, "covered": covered, "cases": len(onset), "references": len(reference),
              "comparison": None, "halves": None}
    if len(onset) < MIN_CASES or len(reference) < MIN_REFERENCES:
        return output
    output["comparison"] = {"cases": summarize(onset), "references": summarize(reference),
                            "difference": median(onset) - median(reference)}
    if min(map(len, cases)) >= HOLDOUT_CASES and min(map(len, references)) >= HOLDOUT_REFERENCES:
        output["halves"] = [
            {"cases": len(a), "references": len(b), "difference": median(a) - median(b),
             "case_median": median(a), "reference_median": median(b)}
            for a, b in zip(cases, references)
        ]
    return output
