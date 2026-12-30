"""Open UTF-8 CSV format for private diary transfers."""

import csv
from datetime import datetime, timedelta, timezone
import io
import json

from .models import DETAILS

PRESET = "headache_insights_v1"
LEGACY_HEADERS = (PRESET, "record_id", "start", "end", "timezone", "status", "pain", *DETAILS)
HEADERS = (*LEGACY_HEADERS, "medication_events")


def mapping(headers):
    return {header: index for index, header in enumerate(headers) if header not in (PRESET, "status")}


def spreadsheet_text(value):
    """Prefix dangerous spreadsheet input and escape literal leading apostrophes."""
    if value.startswith(("'", "\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + value
    return value


def restore_text(value):
    if value.startswith("'") and spreadsheet_text(value[1:]) == value:
        return value[1:]
    return value


def iso_time(seconds, offset):
    if seconds is None:
        return ""
    return datetime.fromtimestamp(seconds, timezone(timedelta(minutes=offset or 0))).isoformat()


def row_text(values):
    out = io.StringIO(newline="")
    csv.writer(out).writerow(values)
    return out.getvalue()


def export_page(repository, user, cursor, max_bytes, max_rows):
    header = row_text(HEADERS)
    lines = [header]
    used = len(header.encode("utf-8"))
    count = 0
    last_id = None
    more = False
    with repository.transaction() as db:
        profile = repository.profile(db, user)
        rows = db.execute("""
            SELECT * FROM episodes WHERE profile_id=? AND id>?
            ORDER BY id LIMIT ?
        """, (profile, cursor or "", max_rows + 1))
        for row in rows:
            record = repository.record(row)
            values = (
                1, record["id"],
                iso_time(record["start"], record["offset_minutes"]),
                iso_time(record["end"], record.get("end_offset_minutes")),
                record["timezone"], record["status"], record["pain"],
                *(spreadsheet_text(record[field]) for field in DETAILS),
                json.dumps(record["medication_events"], ensure_ascii=False) if record.get("medication_events") else "",
            )
            line = row_text(values)
            size = len(line.encode("utf-8"))
            if count == max_rows or used + size > max_bytes:
                more = True
                break
            lines.append(line)
            used += size
            count += 1
            last_id = record["id"]
    return {"csv": "".join(lines), "count": count, "cursor": last_id if more else None}
