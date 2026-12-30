"""Generate an owner-scoped printable summary for a selected period."""

from collections import Counter
import re

from .statistics import summarize

SECTIONS = ("days", "duration", "pain", "medication", "notes")


def medication_usage(records):
    labels = {}
    counts = Counter()
    noted = Counter()
    for record in records:
        for intake in record.get("medication_events", ()):
            label = intake["name"]
            key = label.casefold()
            labels.setdefault(key, label)
            counts[key] += 1
        names = {}
        for part in re.split(r"[,\n]", record["medication"]):
            label = part.strip()
            key = label.casefold()
            if key and key not in {"geen medicatie", "no medication"}:
                names.setdefault(key, label)
        for key, label in names.items():
            labels.setdefault(key, label)
        noted.update(names.keys())
    return [{"name": labels[key], "intakes": counts[key], "attacks": noted[key]} for key in sorted(labels)]


def consult_report(repository, user, begin, end, zone, include):
    records = repository.period_rows(user, begin, end)
    starts = [record for record in records if begin <= record["start"] < end]
    stats = summarize(records, begin, end, zone)
    report = {}
    if "days" in include:
        report["days"] = {"days": stats["days"], "starts": stats["starts"]}
    if "duration" in include:
        report["duration"] = {key: stats[key] for key in
                              ("duration_unique", "duration_mean", "closed", "unknown_duration", "active")}
    if "pain" in include:
        report["pain"] = {key: stats[key] for key in ("pain_mean", "pain_median", "pain_n")}
    if "medication" in include:
        report["medication"] = medication_usage(starts)
    if "notes" in include:
        report["notes"] = [{"start": record["start"], "text": record["notes"]}
                           for record in starts if record["notes"].strip()]
    return report
