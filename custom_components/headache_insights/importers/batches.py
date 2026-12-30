"""Owner-scoped import previews, atomic batches, and compensating undo."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import re
from uuid import uuid4

from ..diary_csv import PRESET
from ..models import DETAILS, DiaryError, local_zone
from . import observations
from .csv_rows import MAX_BYTES, TAG_FIELDS, decode, fingerprint, inspect_csv, normalize, suggested_mapping

DUTCH_STAMP = re.compile(r"[0-9]{1,2}-[0-9]{1,2}-[0-9]{2} [0-9]{1,2}:[0-9]{2}")
MIGRAINE_DURATION = re.compile(r"[0-9]+\s*[hm]", re.IGNORECASE)

DEFAULTS = {
    "encoding": "utf-8-sig", "preset": "generic", "date_format": "iso", "dst": "reject",
    "duration_unit": "minutes", "decimal": ".", "pain_scale": 10, "missing": [],
    "tag_separator": "",
}


def migrate(db):
    db.execute("""
        CREATE TABLE import_batches (
            id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            created REAL NOT NULL, file_hash TEXT NOT NULL, request_hash TEXT NOT NULL,
            rules TEXT NOT NULL, result TEXT NOT NULL, undo TEXT NOT NULL,
            undone INTEGER NOT NULL DEFAULT 0
        )
    """)
    db.execute("CREATE INDEX import_requests ON import_batches(profile_id, request_hash, undone)")
    db.execute("""
        CREATE TABLE import_records (
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            content_hash TEXT NOT NULL, source_key TEXT, episode_id TEXT NOT NULL,
            batch_id TEXT NOT NULL REFERENCES import_batches(id) ON DELETE CASCADE,
            PRIMARY KEY(profile_id, content_hash, episode_id, batch_id)
        )
    """)
    db.execute("CREATE INDEX import_source ON import_records(profile_id, source_key)")
    db.execute("""
        CREATE TABLE import_mappings (
            profile_id TEXT NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
            name TEXT NOT NULL, signature TEXT NOT NULL, rules TEXT NOT NULL,
            PRIMARY KEY(profile_id, name)
        )
    """)
    db.execute("PRAGMA user_version = 2")


def ensure_profile(db, repository, user):
    profile = repository.profile(db, user)
    if profile is None:
        profile = uuid4().hex
        db.execute("INSERT INTO profiles VALUES (?, ?)", (profile, user))
    return profile


def input_csv(msg):
    rules = DEFAULTS | msg["rules"]
    text, file_hash = decode(msg["file"], rules["encoding"])
    sensor = rules.get("target") == observations.TARGET
    layout = rules.get("layout", "long")
    mapper = (lambda headers: observations.suggest(headers, layout)) if sensor else suggested_mapping
    detected, rows = inspect_csv(
        text, rules.get("delimiter"), rules.get("header"), rules.get("data_start"),
        "generic" if sensor else rules["preset"], mapper,
    )
    if detected["migraine_export"]:
        canonical = detected["mapping"]
        timestamp_column = canonical["start"]
        duration_column = canonical["duration"]
        date_format = detected["date_format"]
        if date_format == "dmy_dash_short" and any(
            timestamp_column < len(cells) and DUTCH_STAMP.fullmatch(cells[timestamp_column])
            for _, cells in rows
        ):
            rules["date_format"] = date_format
        if any(duration_column < len(cells) and MIGRAINE_DURATION.match(cells[duration_column])
               for _, cells in rows):
            rules["duration_unit"] = "hours_minutes"
        if rules["preset"] != "migraine_buddy" and rules.get("mapping"):
            rules["mapping"] = canonical | rules["mapping"]
        rules["preset"] = "migraine_buddy"
    return rules, file_hash, detected, rows


def inspect(repository, user, msg, _zone):
    rules, _, detected, _ = input_csv(msg)
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        detected["saved"] = [
            row["name"] for row in db.execute(
                "SELECT name, rules FROM import_mappings WHERE profile_id=? AND signature=? ORDER BY name",
                (profile, detected["signature"]),
            ) if same_mapping_target(rules, json.loads(row["rules"]))
        ]
    return detected


def same_mapping_target(left, right):
    target = left.get("target", "episodes")
    return target == right.get("target", "episodes") and (
        target != observations.TARGET or left.get("layout", "long") == right.get("layout", "long")
    )


def read_mapping(repository, user, msg, _zone):
    with repository.transaction() as db:
        row = db.execute(
            "SELECT signature, rules FROM import_mappings WHERE profile_id=? AND name=?",
            (repository.profile(db, user), msg["name"]),
        ).fetchone()
        if row is None:
            raise DiaryError("not_found")
        return {"signature": row["signature"], "rules": json.loads(row["rules"])}


def delete_mapping(repository, user, msg, _zone):
    with repository.transaction(write=True) as db:
        db.execute("DELETE FROM import_mappings WHERE profile_id=? AND name=?",
                   (repository.profile(db, user), msg["name"]))
    return {}


def list_mappings(repository, user, _msg, _zone):
    with repository.transaction() as db:
        return [
            {"name": row["name"], "signature": row["signature"],
             "target": rules.get("target", "episodes"), "layout": rules.get("layout", "long")}
            for row in db.execute(
            "SELECT name, signature, rules FROM import_mappings WHERE profile_id=? ORDER BY name",
            (repository.profile(db, user),),
        ) if (rules := json.loads(row["rules"])) is not None]


def save_mapping(repository, user, msg, default_zone):
    rules, _, detected, _ = input_csv(msg)
    mapping = validate_mapping(rules, detected)
    rules = frozen_rules(rules, detected, default_zone, mapping)
    with repository.transaction(write=True) as db:
        profile = ensure_profile(db, repository, user)
        db.execute("""
            INSERT INTO import_mappings VALUES (?, ?, ?, ?)
            ON CONFLICT(profile_id, name) DO UPDATE SET signature=excluded.signature, rules=excluded.rules
        """, (profile, msg["name"], detected["signature"], json.dumps(rules)))
    return {}


def validate_mapping(rules, detected):
    mapping = rules.get("mapping", {})
    width = len(detected["headers"])
    if "start" not in mapping:
        raise DiaryError("csv_mapping_start")
    for field, selected in mapping.items():
        indices = selected if isinstance(selected, list) else [selected]
        if (isinstance(selected, list) and field not in TAG_FIELDS
                or not all(0 <= index < width for index in indices)):
            raise DiaryError("csv_mapping_column")
    if rules.get("target") == observations.TARGET:
        observations.validate(rules, detected["headers"], mapping)
    if rules.get("signature", detected["signature"]) != detected["signature"]:
        raise DiaryError("csv_headers_changed")
    return mapping


def frozen_rules(rules, detected, default_zone, mapping):
    return rules | {
        "mapping": mapping, "timezone": local_zone(rules.get("timezone", default_zone)).key,
        "delimiter": detected["delimiter"], "header": detected["header"],
        "data_start": detected["data_start"], "signature": detected["signature"],
        "missing": sorted({item.casefold() for item in rules["missing"]}),
        "category_aliases": {key.strip().casefold(): value.strip() for key, value in rules.get("category_aliases", {}).items()},
    }


def content_key(record):
    keys = ("start", "end", "status", "pain", *DETAILS)
    values = [record[key] for key in keys]
    if record.get("medication_events"):
        values.append(record["medication_events"])
    return fingerprint(values)


def plausible(record, current):
    start, end = record["start"], record["end"]
    left, right = current["start"], current["end"]
    if current["status"] == "active":
        right = float("inf")
    return abs(start - left) <= 300 or (
        (end is None or left < end) and (right is None or start < right)
        and (end is not None or right is not None)
        and (end is not None or left <= start)
        and (right is not None or start <= left)
    )


def stage(db, repository, user, profile, msg, default_zone):
    rules, file_hash, detected, rows = input_csv(msg)
    mapping = validate_mapping(rules, detected)
    rules = frozen_rules(rules, detected, default_zone, mapping)
    if detected["preset"] == PRESET:
        rules = rules | {
            "preset": PRESET, "source": PRESET, "date_format": "iso", "decimal": ".",
            "pain_scale": 10, "missing": [], "tag_separator": "",
        }
    zone = local_zone(rules["timezone"])
    now = datetime.now(timezone.utc)
    if not rows:
        raise DiaryError("csv_empty")
    parsed = []
    corrections = msg.get("corrections", {})
    if sum(len(value.encode("utf-8", errors="surrogatepass"))
           for edit in corrections.values() for value in edit.values()) > MAX_BYTES:
        raise DiaryError("csv_limits")
    selected = {
        index for value in mapping.values()
        for index in (value if isinstance(value, list) else [value])
    }
    sensor = rules.get("target") == observations.TARGET
    columns = observations.validate(rules, detected["headers"], mapping) if sensor else [None]
    if sensor and len(columns) * len(rows) > observations.MAX_MEASUREMENTS:
        raise DiaryError("measurement_limit")
    for line, cells in rows:
        adjusted = list(cells)
        reason = "csv_row_width" if len(cells) != len(detected["headers"]) else None
        for column, value in corrections.get(str(line), {}).items():
            index = int(column)
            if index >= len(cells):
                reason = "csv_mapping_column"
                break
            adjusted[index] = value
        for column in columns:
            indices = selected | {column} if sensor else selected
            row = {
                "row": line,
                "original": {str(index): cells[index][:160] for index in sorted(indices) if index < len(cells)},
            }
            if sensor:
                row.update(key=f"{line}:{column}", column=column)
            try:
                if reason:
                    raise DiaryError(reason)
                if sensor:
                    row["observation"] = observations.normalize(adjusted, column, mapping, rules, zone, now)
                else:
                    record, external_id = normalize(adjusted, mapping, rules, zone, now)
                    row.update(
                        record=record, content=content_key(record),
                        source=fingerprint([rules.get("source", rules["preset"]), external_id]) if external_id else None,
                    )
            except DiaryError as err:
                row.update(status="invalid", reason=str(err))
            parsed.append(row)

    if sensor:
        observations.classify(db, profile, parsed)
    else:
        classify_episodes(db, repository, profile, parsed)
    token = fingerprint([1, user, profile, file_hash, rules, corrections, parsed])
    return file_hash, rules, parsed, token


def classify_episodes(db, repository, profile, parsed):
    valid = [item["record"] for item in parsed if "record" in item]
    existing = {}
    if valid:
        first = min(item["start"] for item in valid) - 300
        last = max(item["end"] if item["end"] is not None else item["start"] for item in valid) + 300
        existing = {
            row["id"]: repository.record(row)
            for row in db.execute("""
                SELECT * FROM episodes WHERE profile_id=? AND start<=?
                AND (start>=? OR end>=? OR status='active')
            """, (profile, last, first, first))
        }

    contents = defaultdict(set)
    sources = defaultdict(set)
    # Use indexed lookups for the incoming fingerprints and record IDs only.
    for row in parsed:
        if "record" not in row:
            continue
        for match in db.execute("""
            SELECT content_hash, source_key, episode_id FROM import_records
            WHERE profile_id=? AND (content_hash=? OR source_key=?)
        """, (profile, row["content"], row["source"])):
            if match["content_hash"] == row["content"]:
                contents[row["content"]].add(match["episode_id"])
            if row["source"] and match["source_key"] == row["source"]:
                sources[row["source"]].add(match["episode_id"])
            candidate = match["episode_id"]
            if candidate not in existing:
                saved = db.execute("SELECT * FROM episodes WHERE profile_id=? AND id=?",
                                   (profile, candidate)).fetchone()
                if saved is not None:
                    existing[candidate] = repository.record(saved)

    for key, record in existing.items():
        contents[content_key(record)].add(key)

    seen_contents = set()
    seen_sources = set()
    earlier = []
    for row in parsed:
        if "record" not in row:
            continue
        exact = contents[row["content"]]
        linked = sources[row["source"]] if row["source"] else set()
        if row["content"] in seen_contents:
            row.update(status="duplicate", reason="csv_in_file_duplicate")
        elif row["source"] and row["source"] in seen_sources:
            row.update(status="conflict", reason="csv_in_file_source", choices=["skip"])
        elif exact & existing.keys():
            row.update(status="duplicate", reason="csv_existing_duplicate")
        elif (exact or linked) and not (exact | linked) & existing.keys():
            row.update(status="removed", reason="csv_previously_deleted", choices=["skip", "new"])
        else:
            candidates = (linked & existing.keys()) or {
                key for key, record in existing.items() if plausible(row["record"], record)
            }
            if candidates or any(plausible(row["record"], record) for record in earlier):
                row.update(status="conflict", reason="csv_possible_match", choices=["skip", "new"])
                if len(candidates) == 1:
                    candidate = existing[next(iter(candidates))]
                    if candidate["status"] != "active":
                        row["target"] = candidate
                        row["choices"].append("update")
            else:
                row["status"] = "new"
        seen_contents.add(row["content"])
        if row["source"]:
            seen_sources.add(row["source"])
        earlier.append(row["record"])



def preview(repository, user, msg, default_zone):
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        _, _, rows, token = stage(db, repository, user, profile, msg, default_zone)
    public = []
    for row in rows:
        item = {key: row[key] for key in (
            "row", "key", "column", "status", "reason", "record", "observation", "target", "choices", "original"
        ) if key in row}
        if "previous_observation" in row:
            item["previous_observation"] = observations.public_view(row["previous_observation"])
        if "observation" in row:
            item["observation"] = observations.public_view(row["observation"])
        public.append(item)
    return {"token": token, "counts": dict(Counter(row["status"] for row in rows)), "rows": public}


def write_record(db, profile, episode_id, version, record):
    detail = {key: value for key, value in record.items()
              if key not in ("id", "start", "end", "status", "version")}
    db.execute("""
        INSERT INTO episodes(id, profile_id, start, end, status, version, data) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET start=excluded.start, end=excluded.end,
            status=excluded.status, version=excluded.version, data=excluded.data
        WHERE episodes.profile_id=excluded.profile_id
    """, (episode_id, profile, record["start"], record["end"], record["status"], version,
          json.dumps(detail, ensure_ascii=False)))


def commit(repository, user, msg, default_zone):
    decisions = msg.get("decisions", {})
    request = fingerprint([msg["token"], msg["file"], msg["rules"], msg.get("corrections", {}), decisions])
    with repository.transaction(write=True) as db:
        profile = repository.profile(db, user)
        previous = db.execute("""
            SELECT result FROM import_batches WHERE profile_id=? AND request_hash=? AND undone=0
        """, (profile, request)).fetchone()
        if previous is not None:
            return json.loads(previous["result"])
        file_hash, rules, rows, token = stage(db, repository, user, profile, msg, default_zone)
        if token != msg["token"]:
            raise DiaryError("csv_preview_changed")
        batch_id = uuid4().hex
        result = {"batch_id": None, "created": 0, "updated": 0, "skipped": 0}
        undo = []
        sensor = rules.get("target") == observations.TARGET
        if sensor:
            result["target"] = observations.TARGET
        imported_at = datetime.now(timezone.utc).timestamp()
        updates = set()
        records = []
        for row in rows:
            choice = decisions.get(row.get("key", str(row["row"])), "new" if row["status"] == "new" else "skip")
            if choice == "skip":
                result["skipped"] += 1
                continue
            if choice not in row.get("choices", ["new"] if row["status"] == "new" else []):
                raise DiaryError("csv_invalid_decision")
            profile = profile or ensure_profile(db, repository, user)
            before = row.get("previous_observation" if sensor else "target") if choice == "update" else None
            if before and before["id"] in updates:
                raise DiaryError("csv_multiple_updates")
            if before:
                updates.add(before["id"])
            episode_id = before["id"] if before else uuid4().hex
            version = before["version"] + 1 if before else 1
            if sensor:
                record = row["observation"] | {"batch_id": batch_id, "imported_at": imported_at}
                observations.write(db, profile, episode_id, version, record)
            else:
                record = row["record"]
                if before:
                    record = before | record | {
                        field: before[field] for field in DETAILS + ("pain",)
                        if field not in rules["mapping"]
                    }
                write_record(db, profile, episode_id, version, record)
                records.append((profile, row["content"], row["source"], episode_id, batch_id))
            undo.append({"id": episode_id, "version": version, "before": before})
            result["updated" if before else "created"] += 1
        if undo:
            result["batch_id"] = batch_id
            db.execute("""
                INSERT INTO import_batches(id, profile_id, created, file_hash, request_hash, rules, result, undo)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (batch_id, profile, datetime.now(timezone.utc).timestamp(), file_hash, request,
                  json.dumps({"version": 1, **rules}), json.dumps(result), json.dumps(undo)))
            db.executemany("INSERT INTO import_records VALUES (?, ?, ?, ?, ?)", records)
        return result


def list_batches(repository, user, _msg, _zone):
    with repository.transaction() as db:
        return [{"created_at": row["created"], **json.loads(row["result"])}
                for row in db.execute("""
                    SELECT created, result FROM import_batches
                    WHERE profile_id=? AND undone=0 ORDER BY created DESC LIMIT 50
                """, (repository.profile(db, user),))]


def rollback(repository, user, msg, _zone):
    with repository.transaction(write=True) as db:
        profile = repository.profile(db, user)
        batch = db.execute("""
            SELECT id, undo, undone, result FROM import_batches WHERE profile_id=? AND id=?
        """, (profile, msg["batch_id"])).fetchone()
        if batch is None:
            raise DiaryError("not_found")
        if batch["undone"]:
            return {"undone": 0, "conflicts": []}
        changes = json.loads(batch["undo"])
        sensor = json.loads(batch["result"]).get("target") == observations.TARGET
        version_sql = (
            "SELECT version FROM csv_observations WHERE profile_id=? AND id=?" if sensor
            else "SELECT version FROM episodes WHERE profile_id=? AND id=?"
        )
        delete_sql = (
            "DELETE FROM csv_observations WHERE profile_id=? AND id=?" if sensor
            else "DELETE FROM episodes WHERE profile_id=? AND id=?"
        )
        writer = observations.write if sensor else write_record
        conflicts = []
        for change in changes:
            row = db.execute(version_sql,
                             (profile, change["id"])).fetchone()
            if row is None or row["version"] != change["version"]:
                conflicts.append(change["id"])
        if conflicts:
            return {"undone": 0, "conflicts": conflicts}
        for change in changes:
            if change["before"]:
                writer(db, profile, change["id"], change["version"] + 1, change["before"])
            else:
                db.execute(delete_sql, (profile, change["id"]))
        db.execute("DELETE FROM import_records WHERE profile_id=? AND batch_id=?", (profile, batch["id"]))
        db.execute("UPDATE import_batches SET undone=1, undo='[]' WHERE profile_id=? AND id=?", (profile, batch["id"]))
        return {"undone": len(changes), "conflicts": []}
