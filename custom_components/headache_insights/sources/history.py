"""Private hourly observations. Call storage functions in an executor."""

from datetime import datetime, timezone
from math import floor
from time import time

from ..models import DiaryError
from .value import reading

HOUR = 3600
MAX_DAYS = 31
MAX_RECORDER_ROWS = 50_000


def migrate(db):
    db.execute("ALTER TABLE source_configs ADD COLUMN collect INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE source_configs ADD COLUMN collect_since REAL NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE source_configs ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
    db.execute("""
        CREATE TABLE source_observations (
            source_id TEXT NOT NULL REFERENCES source_configs(id) ON DELETE CASCADE,
            revision INTEGER NOT NULL,
            utc_hour INTEGER NOT NULL,
            reported_at REAL NOT NULL,
            received_at REAL NOT NULL,
            value REAL NOT NULL,
            unit TEXT NOT NULL,
            provenance TEXT NOT NULL CHECK(provenance IN ('live', 'recorder')),
            entity_id TEXT NOT NULL,
            attribute TEXT NOT NULL,
            category TEXT NOT NULL,
            PRIMARY KEY(source_id, revision, utc_hour)
        )
    """)
    db.execute("PRAGMA user_version = 4")


def get_source(repository, user, source_id):
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        row = db.execute("SELECT * FROM source_configs WHERE profile_id=? AND id=?",
                         (profile, source_id)).fetchone()
        if row is None:
            raise DiaryError("not_found")
        return dict(row)


def collection_configs(repository):
    with repository.transaction() as db:
        return [dict(row) for row in db.execute("""
            SELECT source_configs.*, profiles.ha_user_id
            FROM source_configs JOIN profiles ON profiles.id=source_configs.profile_id
            WHERE enabled=1 AND collect=1
        """)]


def observation(state, source, provenance, reported, received):
    value = reading(state, source["attribute"], source["unit"], source["stale_minutes"],
                    datetime.fromtimestamp(received, timezone.utc))
    # Historical rows are naturally old. Freshness describes the live display only.
    if value["status"] not in ("ok", "stale"):
        return None
    return (floor(reported / HOUR) * HOUR, reported, received, value["value"],
            value["unit"] or "", provenance)


def insert(db, source, rows):
    changes = db.total_changes
    db.executemany("""
        INSERT INTO source_observations (
            source_id, revision, utc_hour, reported_at, received_at, value, unit, provenance,
            entity_id, attribute, category
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_id, revision, utc_hour) DO UPDATE SET
            reported_at=excluded.reported_at, received_at=excluded.received_at,
            value=excluded.value, unit=excluded.unit, provenance=excluded.provenance
        WHERE excluded.reported_at > source_observations.reported_at OR
              (excluded.reported_at = source_observations.reported_at
               AND excluded.provenance='live' AND source_observations.provenance='recorder')
    """, [(source["id"], source["revision"], *row, source["entity_id"],
           source["attribute"], source["category"]) for row in rows])
    return db.total_changes - changes


def store_live(repository, updates):
    with repository.transaction(write=True) as db:
        for source, rows in updates:
            current = db.execute("""
                SELECT collect_since FROM source_configs
                WHERE id=? AND profile_id=? AND revision=? AND enabled=1 AND collect=1
            """, (source["id"], source["profile_id"], source["revision"])).fetchone()
            if current is not None:
                insert(db, source, [row for row in rows if row[1] >= current["collect_since"]])


def store_backfill(repository, user, source, rows):
    with repository.transaction(write=True) as db:
        profile = repository.profile(db, user)
        current = db.execute("""
            SELECT 1 FROM source_configs WHERE id=? AND profile_id=? AND revision=? AND enabled=1
        """, (source["id"], profile, source["revision"])).fetchone()
        if current is None:
            raise DiaryError("history_source_changed")
        return insert(db, source, rows)


def history_rows(repository, user, source):
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        current = db.execute("SELECT revision FROM source_configs WHERE id=? AND profile_id=?",
                             (source["id"], profile)).fetchone()
        if current is None or current["revision"] != source["revision"]:
            raise DiaryError("history_source_changed")
        # Previous mappings remain inspectable by the owner if their HA entity is still readable.
        groups = [dict(row) for row in db.execute("""
            SELECT revision, entity_id, attribute, category, unit, COUNT(*) AS buckets,
                   MIN(reported_at) AS first, MAX(reported_at) AS last
            FROM source_observations WHERE source_id=?
            GROUP BY revision, entity_id, attribute, category, unit
            ORDER BY revision DESC LIMIT 50
        """, (source["id"],))]
        recent = [dict(row) for row in db.execute("""
            SELECT revision, entity_id, category, attribute, reported_at, received_at,
                   utc_hour, value, unit, provenance
            FROM source_observations WHERE source_id=?
            ORDER BY reported_at DESC, revision DESC LIMIT 100
        """, (source["id"],))]
        return {"groups": groups, "rows": recent}


def clear(repository, user, source_id):
    with repository.transaction(write=True) as db:
        profile = repository.profile(db, user)
        updated = db.execute("""
            UPDATE source_configs SET revision=revision+1, collect_since=?
            WHERE id=? AND profile_id=?
        """, (time(), source_id, profile))
        if not updated.rowcount:
            raise DiaryError("not_found")
        return {"deleted": db.execute("DELETE FROM source_observations WHERE source_id=?",
                                      (source_id,)).rowcount}


def pattern_inputs(repository, user, source, first, last):
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        current = db.execute("SELECT revision, entity_id FROM source_configs WHERE profile_id=? AND id=?",
                             (profile, source["id"])).fetchone()
        if current is None or current["revision"] != source["revision"]:
            raise DiaryError("history_source_changed")
        points = db.execute("""
            SELECT utc_hour, value, unit FROM source_observations
            WHERE source_id=? AND revision=? AND utc_hour>=? AND utc_hour<?
        """, (source["id"], source["revision"], first - HOUR, last)).fetchall()
        return pattern_episodes(db, profile, first, last), points


def pattern_episodes(db, profile, first, last):
    before, after = first - 29 * 86400, last + 29 * 86400
    return db.execute("""
        SELECT start, end, status FROM episodes WHERE profile_id=? AND start<?
        AND (start>=? OR end>? OR status='active')
    """, (profile, after, before, before)).fetchall()


def csv_pattern_series(repository, user):
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        return [dict(row) for row in db.execute("""
            SELECT MIN(id) AS id, MIN(source) AS source, MIN(metric) AS category, unit
            FROM csv_observations WHERE profile_id=?
            GROUP BY source_key, metric_key, unit ORDER BY category, source, unit
        """, (profile,))]


def csv_pattern_inputs(repository, user, series_id, first, last):
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        series = db.execute("""
            SELECT source_key, metric_key, source, metric, unit FROM csv_observations
            WHERE profile_id=? AND id=?
        """, (profile, series_id)).fetchone()
        if series is None:
            raise DiaryError("not_found")
        points = db.execute("""
            SELECT measured_at, value FROM csv_observations
            WHERE profile_id=? AND source_key=? AND metric_key=? AND unit=?
            AND measured_at>=? AND measured_at<? AND value IS NOT NULL
            ORDER BY measured_at
        """, (profile, series["source_key"], series["metric_key"], series["unit"], first - HOUR, last))
        buckets = {int(point["measured_at"] // HOUR) * HOUR: point["value"] for point in points}
        return series, pattern_episodes(db, profile, first, last), buckets
