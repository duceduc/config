"""Screen time per time slot: when the phone was in use, for the last weeks.

The day sensors say how long, not when. An app that sends `slots` with a screen time day
(payload.slots) says when, per quarter of an hour and per app, and this module keeps
those for KEPT_DAYS days in one store per entry, pruned on every write. A card that sets
the evening next to the night reads them from one sensor, so it does not depend on how
many days the recorder keeps.

The state of that sensor has to stay small, so it does not carry everything the store
holds. The last FULL_DAYS days are in it whole, with the apps of every slot. Of the days
before those only what such a card still reads: the slots in the BEFORE_NIGHT hours
before each main night the sleep ledger knows, as totals without apps. The attributes
are kept out of the recorder (sensor.py); the store is what remembers.

The store keeps:

slot_minutes: how long a slot is. Days of another length cannot be read together, so a
phone that starts sending another one starts again.
days: "YYYY-MM-DD" -> at (the moment of the payload, so a late one cannot put an older
version of a day back) and slots, each [start in seconds since the epoch, minutes,
{package: minutes}].
names: package -> label, for the packages in the kept slots.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .payload import (
    DEFAULT_SLOT_MINUTES,
    KEY_SCREEN_TIME_TIMELINE,
    SOURCE_SCREEN_TIME,
    SensorUpdate,
    app_table,
    fallback_name,
    is_fallback_label,
    parse_instant,
    screen_time_days,
    slot_minutes,
    slots,
)
from .sleep import main_session

STORAGE_VERSION = 1
SAVE_DELAY_SECONDS = 5

#: Days before today whose slots are kept.
KEPT_DAYS: Final = 31
#: The newest days, today included, that the sensor carries whole.
FULL_DAYS: Final = 8
#: What the sensor carries of an older day: this long before each main night.
BEFORE_NIGHT: Final = timedelta(hours=3)


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.timeline")


async def async_remove_store(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the store with the entry: it says when the phone was used, and for what."""
    await _store(hass, entry.entry_id).async_remove()


def _readable_slot(row: Any) -> bool:
    return (
        isinstance(row, list)
        and len(row) == 3
        and all(isinstance(value, int | float) for value in row[:2])
        and isinstance(row[2], dict)
        and all(
            isinstance(package, str) and isinstance(minutes, int | float)
            for package, minutes in row[2].items()
        )
    )


def _readable_day(iso: Any, day: Any) -> bool:
    try:
        date.fromisoformat(iso)
    except (TypeError, ValueError):
        return False
    return (
        isinstance(day, dict)
        and isinstance(day.get("at"), int | float)
        and isinstance(day.get("slots"), list)
        and all(_readable_slot(row) for row in day["slots"])
    )


def _local(moment: float, tz: tzinfo) -> str:
    return datetime.fromtimestamp(moment, UTC).astimezone(tz).isoformat(timespec="seconds")


def _night_starts(sleep: dict[str, Any], *, since: date) -> list[float]:
    """When the main night of every wake date from a day on began."""
    first = since.isoformat()
    days = {
        row["day"]
        for row in sleep.get("nights", {}).values()
        if row.get("asleep") and row["day"] >= first
    }
    return [main[1]["start"] for day in days if (main := main_session(sleep, day)) is not None]


def _before_a_night(start: float, length: float, nights: list[float]) -> bool:
    """Whether a slot reaches into the hours before one of the nights."""
    reach = BEFORE_NIGHT.total_seconds()
    return any(night - reach < start + length and start < night for night in nights)


class Timeline:
    """The slots of one phone, and the sensor update that shows them."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._store = _store(hass, entry.entry_id)
        self.slot_minutes: float | int = DEFAULT_SLOT_MINUTES
        self.days: dict[str, dict[str, Any]] = {}
        self.names: dict[str, str] = {}
        #: What the store holds, or is about to, so a sync that changes none of it
        #: skips the write.
        self._saved: dict[str, Any] | None = None

    async def async_load(self) -> None:
        self._read(await self._store.async_load() or {})
        self._saved = self._to_dict()

    def _read(self, stored: dict[str, Any]) -> None:
        length = stored.get("slot_minutes")
        if isinstance(length, int | float) and not isinstance(length, bool) and length > 0:
            self.slot_minutes = length
        days = stored.get("days")
        if isinstance(days, dict):
            self.days = {iso: day for iso, day in days.items() if _readable_day(iso, day)}
        names = stored.get("names")
        if isinstance(names, dict):
            self.names = {
                package: name
                for package, name in names.items()
                if isinstance(package, str) and isinstance(name, str)
            }

    async def async_flush(self) -> None:
        self._saved = self._to_dict()
        await self._store.async_save(self._saved)

    @callback
    def _async_save(self) -> None:
        """Write the store a moment from now, unless nothing in it changed."""
        snapshot = self._to_dict()
        if snapshot == self._saved:
            return
        self._saved = snapshot
        self._store.async_delay_save(self._to_dict, SAVE_DELAY_SECONDS)

    def _to_dict(self) -> dict[str, Any]:
        return {
            "slot_minutes": self.slot_minutes,
            "days": {
                iso: {"at": day["at"], "slots": [[*row[:2], dict(row[2])] for row in day["slots"]]}
                for iso, day in self.days.items()
            },
            "names": dict(self.names),
        }

    @callback
    def async_take(self, data: dict[str, Any], *, now: datetime, tz: tzinfo) -> bool:
        """Keep the slots of a screen time payload. Returns whether it carried any.

        A day replaces what was kept of it, since every sync sends its days recomputed,
        unless what is kept came from a later payload. A day without `slots` leaves what
        is kept alone. Then the days out of reach are let go.
        """
        if data.get("source") != SOURCE_SCREEN_TIME or data.get("test") is True:
            return False
        entries = screen_time_days(data)
        incoming = {
            day: (slot_minutes(entry), rows)
            for day, entry in entries.items()
            if (rows := slots(entry)) is not None
        }
        if not incoming:
            return False

        try:
            at = parse_instant(data.get("timestamp")).timestamp()
        except ValueError:
            at = now.timestamp()
        today = now.astimezone(tz).date()
        first = today - timedelta(days=KEPT_DAYS)
        length = incoming[max(incoming)][0]
        if length != self.slot_minutes:
            self.days = {}
            self.slot_minutes = length

        for day, (day_length, rows) in incoming.items():
            # A phone can be a day ahead of Home Assistant's time zone, never more.
            if day_length != length or not first <= day <= today + timedelta(days=1):
                continue
            held = self.days.get(day.isoformat())
            if held is not None and held["at"] > at:
                continue
            self.days[day.isoformat()] = {
                "at": at,
                "slots": [[_seconds(slot.start), slot.minutes, dict(slot.apps)] for slot in rows],
            }

        self._prune(first)
        self._name(entries)
        self._async_save()
        return True

    def _prune(self, first: date) -> None:
        cutoff = first.isoformat()
        self.days = {iso: day for iso, day in self.days.items() if iso >= cutoff}

    def _name(self, entries: dict[date, dict[str, Any]]) -> None:
        """Take the labels of the payload's apps, and keep only those of kept packages.

        A slot names a package only. Its label is the one the days of the payload give
        that app, and the stand-in for an app uninstalled since never replaces a real
        one that is still kept.
        """
        packages = {
            package for day in self.days.values() for row in day["slots"] for package in row[2]
        }
        for package, row in app_table(entries, max(entries)).items():
            label = row["name"]
            if package not in packages or label == package:
                continue
            if package not in self.names or not is_fallback_label(package, label):
                self.names[package] = label
        self.names = {package: name for package, name in self.names.items() if package in packages}

    def update(self, sleep: dict[str, Any], *, now: datetime, tz: tzinfo) -> SensorUpdate | None:
        """The timeline sensor as of now, or None for a phone that never sent a slot.

        `since` is where the slots start: the start of the oldest day kept, so a card
        reads an evening after it without slots as no use, and one before it as unknown.
        """
        today = now.astimezone(tz).date()
        first = (today - timedelta(days=KEPT_DAYS)).isoformat()
        whole = (today - timedelta(days=FULL_DAYS - 1)).isoformat()
        kept = {iso: self.days[iso] for iso in sorted(self.days) if iso >= first}
        if not kept:
            return None

        nights = _night_starts(sleep, since=today - timedelta(days=KEPT_DAYS))
        length = self.slot_minutes * 60
        listed: list[tuple[float, dict[str, Any]]] = []
        for iso, day in kept.items():
            for start, minutes, apps in day["slots"]:
                row: dict[str, Any] = {"start": _local(start, tz), "minutes": minutes}
                if iso < whole:
                    if not _before_a_night(start, length, nights):
                        continue
                elif apps:
                    row["apps"] = [
                        {
                            "package": package,
                            "name": self.names.get(package) or fallback_name(package),
                            "minutes": amount,
                        }
                        for package, amount in sorted(
                            apps.items(), key=lambda item: (-item[1], item[0])
                        )
                    ]
                listed.append((start, row))
        listed.sort(key=lambda item: item[0])

        every = [row[0] for day in kept.values() for row in day["slots"]]
        oldest = datetime.combine(date.fromisoformat(min(kept)), time.min, tzinfo=tz)
        since = min([oldest.timestamp(), *every])
        newest = datetime.fromtimestamp(max(every), UTC) if every else None
        return SensorUpdate(
            key=KEY_SCREEN_TIME_TIMELINE,
            value=newest,
            measured_at=newest or datetime.fromtimestamp(since, UTC),
            attributes={
                "slot_minutes": self.slot_minutes,
                "since": _local(since, tz),
                "slots": [row for _, row in listed],
            },
        )


def _seconds(moment: datetime) -> float | int:
    """An instant in seconds since the epoch, whole when it is, which a slot's start is."""
    seconds = moment.timestamp()
    return int(seconds) if seconds == int(seconds) else seconds
