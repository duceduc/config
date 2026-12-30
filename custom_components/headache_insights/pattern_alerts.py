"""Opt-in dashboard alerts, private to the diary account."""

from datetime import datetime
from uuid import uuid4

from .models import DiaryError
from .patterns import DAY, calculate, window_value
from .sources.history import pattern_inputs

QUIET_FROM = 22 * 60
QUIET_UNTIL = 7 * 60


def migrate(db):
    db.execute("""
        CREATE TABLE pattern_alerts (
            profile_id TEXT PRIMARY KEY REFERENCES profiles(id) ON DELETE CASCADE,
            source_id TEXT REFERENCES source_configs(id) ON DELETE SET NULL,
            enabled INTEGER NOT NULL,
            zone TEXT NOT NULL,
            quiet_from INTEGER NOT NULL,
            quiet_until INTEGER NOT NULL,
            last_sent REAL,
            revision TEXT NOT NULL
        )
    """)
    db.execute("PRAGMA user_version = 6")


def load(repository, user, default_zone):
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        row = db.execute("SELECT * FROM pattern_alerts WHERE profile_id=?", (profile,)).fetchone()
        if row:
            return dict(row) | {"enabled": bool(row["enabled"] and row["source_id"])}
    return {"enabled": False, "source_id": None, "zone": default_zone,
            "quiet_from": QUIET_FROM, "quiet_until": QUIET_UNTIL, "last_sent": None}


def save(repository, user, config):
    with repository.transaction(write=True) as db:
        profile = repository.profile(db, user)
        source_id = config.get("source_id")
        if source_id and not db.execute("SELECT 1 FROM source_configs WHERE profile_id=? AND id=?",
                                       (profile, source_id)).fetchone():
            raise DiaryError("not_found")
        if profile is None:
            if not config["enabled"]:
                return {}
            raise DiaryError("not_found")
        db.execute("""
            INSERT INTO pattern_alerts(profile_id, source_id, enabled, zone, quiet_from, quiet_until, revision)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id) DO UPDATE SET source_id=excluded.source_id, enabled=excluded.enabled,
                zone=excluded.zone, quiet_from=excluded.quiet_from, quiet_until=excluded.quiet_until,
                revision=excluded.revision
        """, (profile, source_id, config["enabled"], config["zone"], config["quiet_from"],
              config["quiet_until"], uuid4().hex))
    return {}


def quiet(settings, now: datetime):
    start, end = settings["quiet_from"], settings["quiet_until"]
    minute = now.hour * 60 + now.minute
    return (start <= minute < end) if start <= end else (minute >= start or minute < end)


def condition(stats, latest):
    halves = stats["halves"]
    if latest is None or halves is None or stats["comparison"] is None:
        return None
    directions = [part["difference"] for part in halves]
    combined = stats["comparison"]["difference"]
    if all(value > 0 for value in directions) and combined > 0:
        threshold = max(part["case_median"] / 2 + part["reference_median"] / 2 for part in halves)
        return ("higher", threshold) if latest > threshold else None
    if all(value < 0 for value in directions) and combined < 0:
        threshold = min(part["case_median"] / 2 + part["reference_median"] / 2 for part in halves)
        return ("lower", threshold) if latest < threshold else None
    return None


def evaluate(repository, user, source, first, last, zone):
    records, points = pattern_inputs(repository, user, source, first, last)
    units = {point["unit"] for point in points}
    if len(units) != 1:
        return None
    buckets = {point["utc_hour"]: point["value"] for point in points}
    latest = window_value(last, buckets)
    if latest is None:
        return None
    stats = calculate(records, buckets, first, last, zone, now=last)
    match = condition(stats, latest)
    if match is None:
        return None
    direction, threshold = match
    return {"direction": direction, "threshold": threshold, "unit": next(iter(units)),
            "category": source["category"], "cases": stats["cases"], "references": stats["references"]}


def claim(repository, user, settings, source, now):
    with repository.transaction(write=True) as db:
        profile = repository.profile(db, user)
        updated = db.execute("""
            UPDATE pattern_alerts SET last_sent=?
            WHERE profile_id=? AND enabled=1 AND source_id=? AND revision=?
            AND (last_sent IS NULL OR last_sent<=?)
            AND EXISTS (SELECT 1 FROM source_configs WHERE id=? AND profile_id=?
                        AND revision=? AND enabled=1)
        """, (now, profile, source["id"], settings["revision"], now - DAY, source["id"],
              profile, source["revision"]))
        return updated.rowcount == 1
