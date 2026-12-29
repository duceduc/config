"""Cycle tracking: periods, flow, bleeding between periods, ovulation tests and cervical
mucus, kept as records.

A single value can't represent them honestly, so they get no sensor and no statistic. The
ledger keeps the records instead, by uuid, for as many days as it keeps the sessions.
`cycle_records` returns them for the action `life_dashboard.get_cycle`, so that cards,
templates and scripts can work out a cycle day or a phase themselves.

Sexual activity is not kept: it says nothing about the cycle, and nothing is kept just in
case.

The ledger keeps what is in `Ledger.cycle`:

records: payload key -> identity -> the record: its time, or a period's start and end, in
seconds since the epoch, its values, the app that wrote it (source), the moment of the
payload it came with (at), and for a flow day or a period that an iPhone sent it (iphone).
gone: payload key -> identity -> at of the deletion, so a payload made before it cannot
bring the record back, even when it arrives after the deletion.

An iPhone has no record for a period: the app builds one from the flow days it reads
around a change, and names it after the first (`_built_uuid`). So one period can come under
several uuids and in parts, and when a flow day is deleted the phone names that day only.
The ledger keeps what the phone said, and `_periods` works out the periods from the flow
days when they are read; `_distrust` takes the end from a kept period that lost a day.

Nothing here imports from Home Assistant.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, tzinfo
from typing import Any, Final
from uuid import UUID

from .payload import SOURCE_HEALTHKIT_IOS, is_own_record, parse_instant

UNKNOWN: Final = "unknown"

PERIOD: Final = "menstruation_period"
FLOW: Final = "menstruation_flow"

_DAY: Final = 86_400.0
#: Flow days further apart than this are two periods, as in the iPhone app.
_PERIOD_GAP: Final = 2 * _DAY
#: Later than any real moment, and still one a datetime holds in every time zone.
_FAR: Final = 250_000_000_000.0
#: Marks a flow day and a period that an iPhone sent. Never returned.
_IPHONE: Final = "iphone"


@dataclass(frozen=True)
class CycleKind:
    """One kind of cycle record: its payload key, its list in the response and its values."""

    key: str
    listed: str
    #: Field -> the values it can have, as the apps send them. Anything else is unknown.
    values: dict[str, frozenset[str]]
    #: A period has a start and an end; the others have a time.
    interval: bool = False


CYCLE_KINDS: Final[tuple[CycleKind, ...]] = (
    CycleKind(PERIOD, "periods", {}, interval=True),
    CycleKind(
        FLOW,
        "flow",
        {"flow": frozenset({"light", "medium", "heavy", UNKNOWN})},
    ),
    CycleKind("intermenstrual_bleeding", "intermenstrual_bleeding", {}),
    CycleKind(
        "ovulation_test",
        "ovulation_tests",
        {"result": frozenset({"positive", "high", "negative", "inconclusive", UNKNOWN})},
    ),
    CycleKind(
        "cervical_mucus",
        "cervical_mucus",
        {
            "appearance": frozenset(
                {"dry", "sticky", "creamy", "watery", "egg_white", "unusual", UNKNOWN}
            ),
            "sensation": frozenset({"light", "medium", "heavy", UNKNOWN}),
        },
    ),
)

_KINDS: Final[dict[str, CycleKind]] = {kind.key: kind for kind in CYCLE_KINDS}


def _moment(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if 0 <= value < _FAR else None


def _instant(value: Any) -> datetime | None:
    try:
        return parse_instant(value)
    except ValueError:
        return None


def _value(raw: Any, allowed: frozenset[str]) -> str:
    """A value the apps send, or unknown: no other text of a payload is ever kept."""
    if not isinstance(raw, str):
        return UNKNOWN
    value = raw.strip().lower()
    return value if value in allowed else UNKNOWN


def _seconds(moment: datetime) -> float:
    return round(moment.timestamp(), 3)


def _read(kind: CycleKind, record: Any) -> tuple[str, dict[str, Any]] | None:
    """A record's identity and row, or None when it cannot be read.

    A record without a uuid is stored under its times and values, which identify it well
    enough for the only case that matters: the same batch arriving again.
    """
    if not isinstance(record, dict) or is_own_record(record):
        return None
    row: dict[str, Any]
    if kind.interval:
        start = _instant(record.get("start_time"))
        end = _instant(record.get("end_time"))
        if start is None or end is None or end < start:
            return None
        row = {"start": _seconds(start), "end": _seconds(end)}
        fallback = f"{start.isoformat()}/{end.isoformat()}"
    else:
        moment = _instant(record.get("time"))
        if moment is None:
            return None
        row = {"time": _seconds(moment)}
        row |= {name: _value(record.get(name), allowed) for name, allowed in kind.values.items()}
        fallback = ":".join([moment.isoformat(), *(row[name] for name in kind.values)])
    source = record.get("source")
    if isinstance(source, str) and source:
        row["source"] = source
    if not _readable(kind, row):
        # A time from before 1970, which can't be given back in every time zone.
        return None
    uuid = record.get("uuid")
    return (uuid if isinstance(uuid, str) and uuid else fallback), row


def _readable(kind: CycleKind, row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    if kind.interval:
        start = _moment(row.get("start"))
        end = _moment(row.get("end"))
        if start is None or end is None or end < start:
            return False
    elif _moment(row.get("time")) is None:
        return False
    if "at" in row and _moment(row["at"]) is None:
        return False
    texts = {name: row.get(name) for name in kind.values} | {"source": row.get("source", "")}
    return all(isinstance(text, str) for text in texts.values()) and all(
        texts[name] in allowed for name, allowed in kind.values.items()
    )


def clean_cycle(raw: Any) -> dict[str, Any]:
    """Return the cycle records loaded from the file, without the rows that cannot be read.

    A broken row is skipped, so that it does not make every later payload fail.
    """
    if not isinstance(raw, dict):
        return {}
    records = raw.get("records") if isinstance(raw.get("records"), dict) else {}
    gone = raw.get("gone") if isinstance(raw.get("gone"), dict) else {}
    store: dict[str, Any] = {"records": {}, "gone": {}}
    for key, kind in _KINDS.items():
        rows = records.get(key)
        kept = {
            identity: dict(row)
            for identity, row in (rows.items() if isinstance(rows, dict) else ())
            if _readable(kind, row)
        }
        if kept:
            store["records"][key] = kept
        deletions = gone.get(key)
        moments = {
            identity: float(at)
            for identity, at in (deletions.items() if isinstance(deletions, dict) else ())
            if _moment(at) is not None
        }
        if moments:
            store["gone"][key] = moments
    return store


def has_cycle_records(store: dict[str, Any]) -> bool:
    """Whether there is anything to write: a record, or a deletion to remember."""
    return any(any(part.values()) for part in store.values() if isinstance(part, dict))


def _newer_than(row: dict[str, Any] | None, at: float | None) -> bool:
    """Whether a kept record came with a payload made after the moment `at`."""
    return row is not None and at is not None and row.get("at") is not None and row["at"] > at


def _same(known: dict[str, Any] | None, row: dict[str, Any]) -> bool:
    """Whether a kept record says the same as one without its `at`."""
    return known is not None and {k: v for k, v in known.items() if k != "at"} == row


def _seen_again(known: dict[str, Any], at: float | None) -> None:
    """What is kept holds at `at`, so an older payload that arrives late, such as a deletion
    from before that, doesn't change it."""
    if at is not None:
        known["at"] = max(known.get("at", at), at)


def apply_cycle(
    store: dict[str, Any], data: dict[str, Any], *, at: float | None, now: datetime
) -> bool:
    """Fold one payload's cycle records and deletions into the kept ones, by identity.

    `at` is the moment the payload was made (`sleep.payload_moment`), the order that says
    which of two versions is newer: a payload can wait in the app's outbox and arrive after
    a newer one. Without it, what arrives last wins. `now` is when the payload arrived. A
    payload can't be made after that, so a phone whose clock runs ahead counts as `now`;
    otherwise nothing it sends with the right time could change those records any more.

    Deletions come first, as for the nights: an older Android app sends one uuid as both a
    record and a deletion, and the record has to survive that. A deletion is remembered
    also for a record that isn't kept, so a record sent before it that arrives after it
    stays deleted. A uuid that was deleted can arrive again later as a record, from a
    payload made after the deletion; it is kept again. Returns whether anything changed.
    """
    records: dict[str, dict[str, dict[str, Any]]] = store.setdefault("records", {})
    gone: dict[str, dict[str, float]] = store.setdefault("gone", {})
    arrived = now.timestamp()
    if at is not None:
        at = min(at, arrived)
    iphone = data.get("source") == SOURCE_HEALTHKIT_IOS
    changed = False
    # An iPhone's flow days that are gone, with the moment of the deletion: those this payload
    # deletes, and those it still has but that were deleted after it was made.
    lost: dict[float, float | None] = {}
    refused: dict[float, float | None] = {}

    deleted = data.get("deleted_records")
    for entry in deleted if isinstance(deleted, list) else ():
        if not isinstance(entry, dict):
            continue
        key, uuid = entry.get("type"), entry.get("uuid")
        if not isinstance(key, str) or key not in _KINDS or not isinstance(uuid, str) or not uuid:
            continue
        names = [(key, uuid)]
        if iphone and key == FLOW:
            # The app never names a period as deleted. The one that began on this day is
            # outdated too, and an older payload must not bring it back.
            names.append((PERIOD, _built_uuid(uuid)))
        for part, name in names:
            known = records.get(part, {})
            if _newer_than(known.get(name), at):
                # Written again after this deletion was made.
                break
            if (row := known.pop(name, None)) is not None:
                changed = True
                if iphone and part == FLOW:
                    lost[row["time"]] = at
            if at is not None and gone.get(part, {}).get(name, -math.inf) < at:
                gone.setdefault(part, {})[name] = at
                changed = True

    # The periods last: an iPhone's kept ones are checked against the flow days first.
    for kind in sorted(CYCLE_KINDS, key=lambda kind: kind.interval):
        key = kind.key
        if kind.interval:
            changed |= _distrust(store, lost)
        incoming = data.get(key)
        for record in incoming if isinstance(incoming, list) else ():
            item = _read(kind, record)
            if item is None or _last_moment(kind, item[1]) > arrived + _DAY:
                # Unreadable, or dated after tomorrow: a typo or a wrong clock.
                continue
            identity, row = item
            if iphone and key in (FLOW, PERIOD):
                if key == PERIOD and identity != record.get("uuid"):
                    # From an app before 1.5.0, and nothing would ever replace or delete it.
                    # The flow days say enough.
                    continue
                row[_IPHONE] = True
            known = records.get(key, {}).get(identity)
            if at is not None:
                deleted_at = gone.get(key, {}).get(identity, -math.inf)
                if deleted_at > at:
                    if iphone and key == FLOW:
                        refused[row["time"]] = deleted_at
                    continue
                if _newer_than(known, at):
                    # An older version of the record, or the same one.
                    continue
            if _same(known, row):
                _seen_again(known, at)
                continue
            if at is not None:
                row["at"] = at
            records.setdefault(key, {})[identity] = row
            gone.get(key, {}).pop(identity, None)
            changed = True

    changed |= _distrust(store, refused)
    _tidy(store)
    return changed


def _built_uuid(first: str) -> str:
    """The uuid the iPhone app gives the period that begins with the flow day `first`."""
    raw = bytearray(hashlib.sha256(f"menstruation-period:{first}".encode()).digest()[:16])
    raw[6] = raw[6] & 0x0F | 0x50
    raw[8] = raw[8] & 0x3F | 0x80
    return str(UUID(bytes=bytes(raw))).upper()


def _distrust(store: dict[str, Any], lost: dict[float, float | None]) -> bool:
    """Take the end from an iPhone's kept periods that have a lost flow day in them, unless
    the app built them after that deletion. Returns whether a period changed.

    With its first day held, the flow days tell the rest (`_periods`). Without it, the option
    was turned on halfway: days are missing from the flow, so the period only gets shorter
    when the lost day was its last, and no further than the days left allow.
    """
    records = store["records"]
    held = {row["time"] for row in records.get(FLOW, {}).values() if _IPHONE in row}
    periods = [row for row in records.get(PERIOD, {}).values() if _IPHONE in row]
    changed = False
    # A day that was logged again is not lost.
    for day in sorted(lost.keys() - held):
        for row in periods:
            start, end = row["start"], row["end"]
            if not start <= day <= end or _newer_than(row, lost[day]):
                continue
            if start in held:
                end = start
            elif end - day <= _DAY and not any(day < other <= end for other in held):
                # The end can be up to a day after the start of the last flow day.
                before = [other for other in held if start <= other < day]
                end = max(before, default=max(start, day - _DAY))
            else:
                continue
            row["end"] = end
            # So an older payload doesn't put the end back.
            _seen_again(row, lost[day])
            changed = True
    return changed


def _periods(store: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The periods with their identity. Android's are records of their own. An iPhone's are
    worked out from its flow days and the periods the app sent, by the app's own rule: what
    is at most 48 hours apart is one period."""
    records = store.get("records", {})
    kept = records.get(PERIOD, {})
    # Of two apps that log one day, the app goes by the lowest uuid.
    days = [row for _, row in sorted(records.get(FLOW, {}).items()) if _IPHONE in row]
    parts = [{**row, "start": row["time"], "end": row["time"]} for row in days]
    # After the flow days: a period has the source of its first day, when that is held.
    parts += [dict(row) for row in kept.values() if _IPHONE in row]
    joined: list[dict[str, Any]] = []
    for part in sorted(parts, key=lambda part: part["start"]):
        if joined and part["start"] - joined[-1]["end"] <= _PERIOD_GAP:
            joined[-1]["end"] = max(joined[-1]["end"], part["end"])
        else:
            joined.append(part)
    return [(identity, row) for identity, row in kept.items() if _IPHONE not in row] + [
        ("", row) for row in joined
    ]


def _tidy(store: dict[str, Any]) -> None:
    """Leave no empty kind behind, so a ledger without records writes nothing."""
    for part in ("records", "gone"):
        kinds = store.get(part, {})
        for key in [key for key, rows in kinds.items() if not rows]:
            del kinds[key]


def _last_moment(kind: CycleKind, row: dict[str, Any]) -> float:
    return row["end"] if kind.interval else row["time"]


def prune_cycle(store: dict[str, Any], *, before: date, tz: tzinfo) -> bool:
    """Drop the records that ended before the local day `before`, and the deletions
    remembered from before it. Return whether anything was dropped."""
    boundary = datetime.combine(before, time.min, tzinfo=tz).timestamp()
    dropped = False
    for key, rows in store.get("records", {}).items():
        kind = _KINDS[key]
        for identity in [i for i, row in rows.items() if _last_moment(kind, row) < boundary]:
            del rows[identity]
            dropped = True
    for moments in store.get("gone", {}).values():
        for identity in [i for i, at in moments.items() if at < boundary]:
            del moments[identity]
            dropped = True
    _tidy(store)
    return dropped


def _local(moment: float, tz: tzinfo) -> str:
    return datetime.fromtimestamp(moment, UTC).astimezone(tz).isoformat(timespec="seconds")


def _day(moment: float, tz: tzinfo) -> date:
    return datetime.fromtimestamp(moment, UTC).astimezone(tz).date()


def _entry(kind: CycleKind, row: dict[str, Any], tz: tzinfo) -> dict[str, Any]:
    """A record as the action returns it, in the local time zone; no source when the phone
    didn't say."""
    if kind.interval:
        entry = {"start": _local(row["start"], tz), "end": _local(row["end"], tz)}
    else:
        entry = {"time": _local(row["time"], tz)}
        entry |= {name: row[name] for name in kind.values}
    if "source" in row:
        entry["source"] = row["source"]
    return entry


def cycle_records(
    store: dict[str, Any],
    *,
    tz: tzinfo,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """The kept records as data: one list per kind, oldest first, each there also when empty.

    A record is in a list when its local day lies in the window, both ends included; a
    period when any day from its start to its end does, so one that began before the window
    can be in it. A period that is still going ends on the last day the phone sent.
    """
    listed: dict[str, list[dict[str, Any]]] = {}
    for key, kind in _KINDS.items():
        rows = []
        kept = store.get("records", {}).get(key, {}).items()
        for identity, row in _periods(store) if kind.interval else kept:
            first = _day(row["start"] if kind.interval else row["time"], tz)
            last = _day(_last_moment(kind, row), tz)
            if (start is not None and last < start) or (end is not None and first > end):
                continue
            rows.append((row["start"] if kind.interval else row["time"], identity, row))
        listed[kind.listed] = [_entry(kind, row, tz) for *_, row in sorted(rows)]
    return listed


__all__ = [
    "CYCLE_KINDS",
    "CycleKind",
    "apply_cycle",
    "clean_cycle",
    "cycle_records",
    "has_cycle_records",
    "prune_cycle",
]
