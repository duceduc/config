"""Private, transactional SQLite diary. Run calls in an executor."""

from contextlib import contextmanager
from datetime import datetime, timezone
from collections import Counter
import json
import re
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from .analytics import describe, difference, midnight, period_records, windows
from .models import DiaryError, episode, local_zone
from .monthly import month_windows, report
from .statistics import summarize


DIARY_SEARCH_FIELDS = ("medication", "symptoms", "location", "notes")

class Repository:
    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def transaction(self, write=False):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")
            db.execute("PRAGMA temp_store = MEMORY")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def initialize(self):
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self.transaction(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.execute("""
                    CREATE TABLE profiles (
                        id TEXT PRIMARY KEY, ha_user_id TEXT UNIQUE NOT NULL
                    )
                """)
                db.execute("""
                    CREATE TABLE episodes (
                        id TEXT PRIMARY KEY,
                        profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                        start REAL NOT NULL, end REAL, status TEXT NOT NULL,
                        version INTEGER NOT NULL, data TEXT NOT NULL
                    )
                """)
                db.execute("CREATE INDEX episode_start ON episodes(profile_id, start, id)")
                db.execute("PRAGMA user_version = 1")
                version = 1
            if version == 1:
                from .importers.batches import migrate
                migrate(db)
                version = 2
            if version == 2:
                from .sources.config import migrate as migrate_sources
                migrate_sources(db)
                version = 3
            if version == 3:
                from .sources.history import migrate as migrate_observations
                migrate_observations(db)
                version = 4
            if version == 4:
                from .importers.observations import migrate as migrate_csv_observations
                migrate_csv_observations(db)
                version = 5
            if version == 5:
                from .pattern_alerts import migrate as migrate_alerts
                migrate_alerts(db)
            elif version != 6:
                raise DiaryError("unsupported_storage_version")
            if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise DiaryError("storage_error")

    @staticmethod
    def profile(db, user):
        row = db.execute("SELECT id FROM profiles WHERE ha_user_id = ?", (user,)).fetchone()
        return row["id"] if row else None

    @staticmethod
    def record(row):
        return {
            **json.loads(row["data"]),
            **{key: row[key] for key in ("id", "start", "end", "status", "version")},
        }

    def period_rows(self, user, begin, end, include_active=False):
        with self.transaction() as db:
            profile = self.profile(db, user)
            rows = db.execute("""
                SELECT * FROM episodes WHERE profile_id = ?
                AND (start < ? AND (start >= ? OR end > ?) OR (? AND status = 'active'))
                ORDER BY start DESC, id DESC
            """, (profile, end, begin, begin, include_active)).fetchall()
        return [self.record(row) for row in rows]

    def calendar_days(self, user, first, last, zone, category):
        """Summarize attack starts and recorded pain by local day for one user."""
        days = {}
        with self.transaction() as db:
            profile = self.profile(db, user)
            rows = db.execute("""
                SELECT start, data FROM episodes WHERE profile_id = ?
                AND start >= ? AND start < ?
            """, (profile, midnight(first, zone), midnight(last, zone)))
            for row in rows:
                record = json.loads(row["data"])
                if category and record["category"] != category:
                    continue
                key = datetime.fromtimestamp(row["start"], zone).date().isoformat()
                day = days.setdefault(key, {"count": 0, "max_pain": None})
                day["count"] += 1
                pain = record.get("pain")
                if pain is not None and (day["max_pain"] is None or pain > day["max_pain"]):
                    day["max_pain"] = pain
        return days

    def search_diary(self, user, query, field, cursor, limit=25):
        """Search the authenticated owner's saved episodes, newest first."""
        needle = query.strip().casefold()
        fields = (field,) if field else DIARY_SEARCH_FIELDS
        total = 0
        matches = []
        snippets = {}
        if not needle:
            raise DiaryError("invalid_search")
        with self.transaction() as db:
            profile = self.profile(db, user)
            rows = db.execute("""
                SELECT id, start, end, status, version, data FROM episodes
                WHERE profile_id=? ORDER BY start DESC, id DESC
            """, (profile,))
            for row in rows:
                record = self.record(row)
                for key in fields:
                    text = record[key]
                    if key == "medication":
                        intakes = [" ".join((item["name"], item["dose"], item["unit"]))
                                   for item in record.get("medication_events", ())]
                        text = " · ".join(filter(None, (text, *intakes)))
                    offset = text.casefold().find(needle)
                    if offset < 0:
                        continue
                    total += 1
                    order = (record["start"], record["id"])
                    if (cursor is None or order < cursor) and len(matches) <= limit:
                        matches.append(record)
                        if len(matches) <= limit:
                            left, right = max(0, offset - 45), offset + len(needle) + 60
                            snippets[record["id"]] = {
                                "field": key, "text": ("…" if left else "") + text[left:right] +
                                ("…" if right < len(text) else ""),
                            }
                    break
        return {"episodes": matches[:limit], "total": total, "more": len(matches) > limit, "snippets": snippets}

    def wizard_favorites(self, user):
        """Rank selections by the number of the user's attacks containing them."""
        from .monthly import distribution

        with self.transaction() as db:
            profile = self.profile(db, user)
            episodes = [json.loads(row["data"]) for row in db.execute(
                "SELECT data FROM episodes WHERE profile_id=? ORDER BY start DESC, id DESC",
                (profile,),
            )]
        favorites = {
            field: [item["label"] for item in distribution(episodes, field)["items"]]
            for field in ("symptoms", "relief")
        }
        counts = Counter()
        medication = {}
        for episode in episodes:
            used = set()
            choices = [(name, False) for name in re.split(r"[,\n]", episode["medication"])]
            choices.extend((entry["name"], True) for entry in episode.get("medication_events", ()))
            for value, intake in choices:
                name = value.strip()
                key = name.casefold()
                if not key or key in {"geen medicatie", "no medication"}:
                    continue
                used.add(key)
                if key not in medication or (intake and not medication[key]["intake"]):
                    medication[key] = {"name": name, "intake": intake}
            counts.update(used)
        ranked = sorted(counts, key=lambda key: (-counts[key], key))
        return {**favorites, "medication": [medication[key] for key in ranked[:5]]}

    def monthly_report(self, user, month, zone):
        windows = month_windows(month)
        begin = midnight(windows[-1].start, zone)
        end = midnight(windows[0].end, zone)
        records = self.period_rows(user, begin, end)
        return report(month, windows, records, zone)

    def dashboard(self, user, begin, end, zone, limit, cursor, category, dates=None):
        months, comparisons = windows(*dates, datetime.now(zone).date()) if dates else ([], [])
        query_start, query_end = begin, end
        if months:
            query_start = min(begin, midnight(min(item.start for item in months + comparisons), zone))
            query_end = max(end, midnight(max(item.end for item in months + comparisons), zone))
        records = self.period_rows(user, query_start, query_end, include_active=True)
        active = [record for record in records if record["status"] == "active"]
        filtered = [record for record in records if not category or record["category"] == category]
        period = period_records(filtered, begin, end)
        page = [
            record for record in period
            if cursor is None or (record["start"], record["id"]) < cursor
        ][:limit + 1]
        result = {
            "active": active,
            "episodes": page[:limit],
            "more": len(page) > limit,
            "stats": summarize(period, begin, end, zone),
        }
        if dates:
            details = [describe(window, filtered, zone) for window in comparisons]
            result["analysis"] = {
                "months": [describe(window, filtered, zone) for window in months],
                "periods": details,
                "changes": [difference(details[0], reference) for reference in details[1:]],
            }
        return result

    def mutate(self, user, action, msg, timezone_name, now=None):
        now = now or datetime.now(timezone.utc)
        zone = local_zone(timezone_name)
        with self.transaction(write=True) as db:
            profile = self.profile(db, user)
            if action == "clear":
                db.execute("DELETE FROM profiles WHERE id = ?", (profile,))
                return {}
            record_id = msg.get("episode_id")
            prior = None
            if action in ("edit", "stop", "delete"):
                row = db.execute(
                    "SELECT * FROM episodes WHERE profile_id = ? AND id = ?",
                    (profile, record_id),
                ).fetchone()
                if row is None:
                    raise DiaryError("not_found")
                prior = self.record(row)
                if prior["version"] != msg["version"]:
                    raise DiaryError("version_conflict")
                if action == "delete":
                    db.execute("DELETE FROM episodes WHERE profile_id = ? AND id = ?", (profile, record_id))
                    return {}
            if profile is None:
                profile = uuid4().hex
                db.execute("INSERT INTO profiles VALUES (?, ?)", (profile, user))
            if action == "stop":
                if prior["status"] != "active":
                    raise DiaryError("not_active")
                data = {
                    **prior, "status": "closed", "end": now.timestamp(),
                    "end_offset_minutes": int(now.astimezone(zone).utcoffset().total_seconds() / 60),
                }
            else:
                payload = dict(msg.get("episode", {}))
                if action == "start":
                    payload["status"] = "active"
                elif action == "add" and payload["status"] == "active":
                    raise DiaryError("invalid_status")
                elif action == "edit" and payload["status"] == "active" and prior["status"] != "active":
                    raise DiaryError("invalid_status")
                if prior and "medication_events" not in payload and "medication_events" in prior:
                    payload["medication_events"] = prior["medication_events"]
                data = episode(payload, zone, now)
                if prior and data["start"] == prior["start"]:
                    data["timezone"] = prior["timezone"]
                    data["offset_minutes"] = prior["offset_minutes"]
                if prior and data["end"] == prior["end"]:
                    data["end_offset_minutes"] = prior["end_offset_minutes"]
            if data["end"] is not None and data["end"] < data["start"]:
                raise DiaryError("invalid_interval")
            other = db.execute("""
                SELECT 1 FROM episodes WHERE profile_id = ? AND id != ?
                AND status = 'active' LIMIT 1
            """, (profile, record_id or "")).fetchone()
            if data["status"] == "active" and other:
                raise DiaryError("already_active")
            if not msg.get("allow_overlap", False):
                overlaps = db.execute("""
                    SELECT 1 FROM episodes WHERE profile_id = ? AND id != ?
                    AND start <= ?
                    AND COALESCE(end, CASE WHEN status = 'active' THEN ? ELSE start END) >= ?
                    LIMIT 1
                """, (
                    profile, record_id or "",
                    data["end"] if data["end"] is not None else
                    now.timestamp() if data["status"] == "active" else data["start"],
                    now.timestamp(), data["start"],
                )).fetchone()
                if overlaps:
                    raise DiaryError("overlap")
            data.pop("id", None)
            data.pop("version", None)
            record_id = record_id or uuid4().hex
            version = prior["version"] + 1 if prior else 1
            values = (
                data.pop("start"), data.pop("end"), data.pop("status"), version,
                json.dumps(data, ensure_ascii=False), profile, record_id,
            )
            if prior:
                db.execute("""
                    UPDATE episodes SET start=?, end=?, status=?, version=?, data=?
                    WHERE profile_id=? AND id=?
                """, values)
            else:
                db.execute("""
                    INSERT INTO episodes(start,end,status,version,data,profile_id,id)
                    VALUES (?,?,?,?,?,?,?)
                """, values)
            return {"id": record_id, "version": version}
