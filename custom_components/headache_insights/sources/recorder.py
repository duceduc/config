"""Read real stored HA state reports through the optional Recorder component."""

from datetime import datetime, timedelta, timezone
from time import time

from ..models import DiaryError
from .history import MAX_RECORDER_ROWS, observation


def fetch(hass, source, start, end):
    from homeassistant.components.recorder.history import get_significant_states

    entity = source["entity_id"]
    received = time()
    samples = skipped = 0
    buckets = {}
    cursor = datetime.fromtimestamp(start, timezone.utc)
    until = datetime.fromtimestamp(end, timezone.utc)
    while cursor < until:
        boundary = min(cursor + timedelta(days=1), until)
        # Recorder's start boundary is exclusive. Offset by one microsecond
        # and recheck the requested half-open range against the actual row.
        states = get_significant_states(
            hass, cursor - timedelta(microseconds=1), boundary, entity_ids=[entity],
            include_start_time_state=False, significant_changes_only=False,
        ).get(entity, ())
        samples += len(states)
        if samples > MAX_RECORDER_ROWS:
            raise DiaryError("history_too_many_rows")
        for state in states:
            reported = state.last_updated.timestamp()
            if not start <= reported < end:
                continue
            row = observation(state, source, "recorder", reported, received)
            if row is None:
                skipped += 1
                continue
            existing = buckets.get(row[0])
            if existing is None or row[1] >= existing[1]:
                buckets[row[0]] = row
        cursor = boundary
    return list(buckets.values()), samples, skipped
