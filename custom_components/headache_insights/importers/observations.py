"""Normalize and persist private, externally supplied historical measurements."""

from datetime import datetime, timezone
from decimal import InvalidOperation
from math import isfinite
import re

from ..models import DiaryError, local_zone
from .csv_rows import decimal, header_key, timestamp

TARGET = "observations"
MAX_MEASUREMENTS = 4000
TIME_FIELDS = ("start", "start_time", "start_offset")
FIELDS = (*TIME_FIELDS, "metric", "value", "unit", "source", "quality")
ALIASES = {
    "start": ("timestamp", "datetime", "time", "measuredat", "tijdstip", "datumtijd", "date", "datum"),
    "start_time": ("clock", "tijd", "clocktime"),
    "start_offset": ("utcoffset", "offset"),
    "metric": ("metric", "category", "meetcategorie", "measurement"),
    "value": ("value", "waarde", "reading"),
    "unit": ("unit", "eenheid", "unitofmeasurement"),
    "source": ("source", "bron", "provider"),
    "quality": ("quality", "kwaliteit"),
}


def suggest(headers, layout):
    names = [header_key(header) for header in headers]
    mapping = {}
    for field in FIELDS if layout == "long" else (*TIME_FIELDS, "source", "quality"):
        matches = [index for index, name in enumerate(names) if name in ALIASES[field]]
        if len(matches) == 1:
            mapping[field] = matches[0]
    return mapping


def migrate(db):
    db.execute("""
        CREATE TABLE csv_observations (
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            source TEXT NOT NULL, source_key TEXT NOT NULL,
            metric TEXT NOT NULL, metric_key TEXT NOT NULL,
            measured_at REAL NOT NULL, imported_at REAL NOT NULL,
            timezone TEXT NOT NULL, offset_minutes INTEGER NOT NULL,
            value REAL, unit TEXT NOT NULL, quality TEXT NOT NULL,
            batch_id TEXT NOT NULL, version INTEGER NOT NULL,
            UNIQUE(profile_id, source_key, metric_key, measured_at)
        )
    """)
    db.execute("CREATE INDEX csv_observation_time ON csv_observations(profile_id, measured_at DESC)")
    db.execute("PRAGMA user_version = 5")


def validate(rules, headers, mapping):
    layout = rules.get("layout", "long")
    defaults = rules.get("observation_defaults", {})
    allowed = FIELDS if layout == "long" else (*TIME_FIELDS, "source", "quality")
    if any(field not in allowed or type(index) is not int for field, index in mapping.items()):
        raise DiaryError("csv_mapping_column")
    if "source" not in mapping and not defaults.get("source", "").strip():
        raise DiaryError("measurement_source_required")
    if layout == "long":
        if "value" not in mapping:
            raise DiaryError("measurement_columns_required")
        for field in ("metric", "unit"):
            if field not in mapping and not defaults.get(field, "").strip():
                raise DiaryError("measurement_columns_required")
        return [mapping["value"]]
    columns = rules.get("wide_columns", [])
    indices = [item["column"] for item in columns]
    categories = [item["metric"].strip().casefold() for item in columns]
    if (not indices or len(set(indices)) != len(indices) or len(set(categories)) != len(categories)
            or any(not 0 <= index < len(headers) or index in mapping.values() for index in indices)
            or not all(item["metric"].strip() and item["unit"].strip() for item in columns)):
        raise DiaryError("measurement_wide_columns")
    return indices


def value_of(raw, separator):
    if not raw:
        return None
    try:
        # Scientific notation also appears in sensor and laboratory CSV exports.
        match = re.fullmatch(r"(.{1,24})[eE]([+-]?[0-9]{1,3})", raw)
        value = decimal(match[1], separator).scaleb(int(match[2])) if match else decimal(raw, separator)
        result = float(value)
        if not isfinite(result) or (value and not result):
            raise ValueError
        return result
    except (ValueError, InvalidOperation, OverflowError):
        raise DiaryError("measurement_invalid_value") from None


def normalize(cells, column, mapping, rules, zone, now):
    def read(index):
        if index is None:
            return ""
        raw = cells[index]
        return "" if raw.casefold() in rules["missing"] else raw

    defaults = rules.get("observation_defaults", {})
    def get(field):
        return read(mapping.get(field)) or defaults.get(field, "").strip()

    measured = timestamp(get("start"), get("start_time"), get("start_offset"), rules, zone)
    if measured > now:
        raise DiaryError("measurement_future")
    wide = next((item for item in rules.get("wide_columns", []) if item["column"] == column), None)
    if rules.get("layout") == "wide" and wide:
        metric, unit = wide["metric"].strip(), wide["unit"].strip()
    else:
        metric, unit = get("metric"), get("unit")
    source, quality = get("source"), get("quality")
    if not source or not metric or not unit or max(len(source), len(metric)) > 80 or len(unit) > 48 or len(quality) > 80:
        raise DiaryError("measurement_metadata")
    return {
        "source": source, "source_key": source.casefold(), "metric": metric, "metric_key": metric.casefold(),
        "measured_at": measured.timestamp(), "timezone": zone.key,
        "offset_minutes": int(measured.utcoffset().total_seconds() / 60),
        "value": value_of(read(column), rules["decimal"]), "unit": unit, "quality": quality,
    }


def identity(record):
    return record["source_key"], record["metric_key"], record["measured_at"]


def content(record):
    return record["value"], record["unit"], record["quality"]


def classify(db, profile, rows):
    seen = {}
    for row in rows:
        record = row.get("observation")
        if record is None:
            continue
        key = identity(record)
        if key in seen:
            if content(seen[key]) == content(record):
                row.update(status="duplicate", reason="csv_in_file_duplicate")
            else:
                row.update(status="conflict", reason="measurement_in_file_conflict", choices=["skip"])
            continue
        seen[key] = record
        previous = db.execute("""
            SELECT * FROM csv_observations WHERE profile_id=? AND source_key=? AND metric_key=? AND measured_at=?
        """, (profile, *key)).fetchone()
        if previous is None:
            row["status"] = "new"
        elif content(previous) == content(record):
            row.update(status="duplicate", reason="csv_existing_duplicate")
        else:
            row.update(status="conflict", reason="measurement_existing_conflict",
                       choices=["skip", "update"], previous_observation=dict(previous))


def write(db, profile, record_id, version, record):
    db.execute("""
        INSERT INTO csv_observations (
            id, profile_id, source, source_key, metric, metric_key, measured_at, imported_at,
            timezone, offset_minutes, value, unit, quality, batch_id, version
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET source=excluded.source, metric=excluded.metric,
            imported_at=excluded.imported_at, timezone=excluded.timezone,
            offset_minutes=excluded.offset_minutes, value=excluded.value, unit=excluded.unit,
            quality=excluded.quality, batch_id=excluded.batch_id, version=excluded.version
        WHERE csv_observations.profile_id=excluded.profile_id
    """, (record_id, profile, record["source"], record["source_key"], record["metric"], record["metric_key"],
          record["measured_at"], record["imported_at"], record["timezone"], record["offset_minutes"],
          record["value"], record["unit"], record["quality"], record["batch_id"], version))


PUBLIC = ("source", "metric", "measured_at", "timezone", "offset_minutes", "value", "unit", "quality")


def public_view(record):
    return {field: record[field] for field in PUBLIC}


def list_recent(repository, user, _msg, _zone):
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        groups = [dict(row) for row in db.execute("""
            SELECT MIN(source) AS source, MIN(metric) AS metric, unit,
                   COUNT(*) AS count, COUNT(value) AS known,
                   MIN(measured_at) AS first, MAX(measured_at) AS last
            FROM csv_observations WHERE profile_id=?
            GROUP BY source_key, metric_key, unit ORDER BY last DESC LIMIT 50
        """, (profile,))]
        rows = [public_view(row) for row in db.execute("""
            SELECT source, metric, measured_at, timezone, offset_minutes, value, unit, quality
            FROM csv_observations WHERE profile_id=? ORDER BY measured_at DESC, id LIMIT 100
        """, (profile,))]
    return {"groups": groups, "rows": rows}
