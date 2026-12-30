"""Persist source mappings independently of diary entries."""

from time import time
from uuid import uuid4

from ..models import DiaryError

MAX_SOURCES = 32


def migrate(db):
    db.execute("""
        CREATE TABLE source_configs (
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            entity_id TEXT NOT NULL,
            attribute TEXT NOT NULL,
            category TEXT NOT NULL,
            unit TEXT NOT NULL,
            stale_minutes INTEGER NOT NULL,
            enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
            UNIQUE(profile_id, entity_id, attribute, category)
        )
    """)
    db.execute("PRAGMA user_version = 3")


def list_configs(repository, user):
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        return [dict(row) for row in db.execute("""
            SELECT id, entity_id, attribute, category, unit, stale_minutes, enabled, collect
            FROM source_configs WHERE profile_id=? ORDER BY category, id
        """, (profile,))]


def save(repository, user, config):
    with repository.transaction(write=True) as db:
        profile = repository.profile(db, user)
        key = config.get("source_id")
        previous = db.execute("SELECT * FROM source_configs WHERE profile_id=? AND id=?",
                              (profile, key)).fetchone() if key else None
        if key and previous is None:
            raise DiaryError("not_found")
        if profile is None:
            profile = uuid4().hex
            db.execute("INSERT INTO profiles VALUES (?, ?)", (profile, user))
        duplicate = db.execute("""
            SELECT 1 FROM source_configs WHERE profile_id=? AND entity_id=? AND attribute=?
            AND category=? AND id!=?
        """, (profile, config["entity_id"], config["attribute"], config["category"], key or "")).fetchone()
        if duplicate:
            raise DiaryError("source_duplicate")
        if not key:
            count = db.execute("SELECT COUNT(*) FROM source_configs WHERE profile_id=?", (profile,)).fetchone()[0]
            if count >= MAX_SOURCES:
                raise DiaryError("source_limit")
        key = key or uuid4().hex
        collect = bool(config.get("collect", False))
        changed = previous is not None and any(
            previous[field] != config[field] for field in ("entity_id", "attribute", "category", "unit")
        )
        revision = (previous["revision"] + changed) if previous else 1
        collecting = collect and config["enabled"]
        uninterrupted = previous and previous["collect"] and previous["enabled"] and not changed
        collect_since = previous["collect_since"] if collecting and uninterrupted else time() if collecting else 0
        db.execute("""
            INSERT INTO source_configs(id, profile_id, entity_id, attribute, category, unit,
                                       stale_minutes, enabled, collect, collect_since, revision)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET entity_id=excluded.entity_id, attribute=excluded.attribute,
                category=excluded.category, unit=excluded.unit, stale_minutes=excluded.stale_minutes,
                enabled=excluded.enabled, collect=excluded.collect,
                collect_since=excluded.collect_since, revision=excluded.revision
            WHERE source_configs.profile_id=excluded.profile_id
        """, (key, profile, config["entity_id"], config["attribute"], config["category"],
              config["unit"], config["stale_minutes"], config["enabled"], collect, collect_since, revision))
        return {"source_id": key}


def remove(repository, user, key):
    with repository.transaction(write=True) as db:
        profile = repository.profile(db, user)
        if not db.execute("DELETE FROM source_configs WHERE profile_id=? AND id=?", (profile, key)).rowcount:
            raise DiaryError("not_found")
    return {}
