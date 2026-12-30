"""Private live source mapping using Home Assistant entity permissions."""

from bisect import bisect_left
from datetime import date, datetime, timedelta, timezone
from math import ceil, floor
from time import time
import sqlite3

import voluptuous as vol
from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.components import websocket_api
from homeassistant.helpers.recorder import get_instance
from sqlalchemy.exc import SQLAlchemyError

from .. import DOMAIN
from .. import pattern_alerts
from ..analytics import midnight
from ..models import DiaryError, local_zone
from ..patterns import DAY, MIN_CASES, calculate
from ..websocket import authenticated_user
from . import config, history
from .recorder import fetch
from .runtime import RUNTIME_KEY
from .value import number, reading

IDENTIFIER = vol.Match(r"^[0-9a-f]{32}\Z")
ENTITY_ID = vol.All(str, vol.Length(max=160), vol.Match(r"^[a-z0-9_]+\.[a-z0-9_]+\Z"))
ATTRIBUTE = vol.All(str, vol.Length(max=120), vol.Strip)
UNIT = vol.All(str, vol.Length(max=48), vol.Strip)
STALE = vol.All(int, vol.Range(min=1, max=10080))
PARAMETERS = {
    vol.Required("entity_id"): ENTITY_ID,
    vol.Optional("attribute", default=""): ATTRIBUTE,
    vol.Optional("unit", default=""): UNIT,
    vol.Optional("stale_minutes", default=180): STALE,
}


def can_read(user, entity_id):
    return user.permissions.check_entity(entity_id, POLICY_READ)


def preview(hass, user, msg):
    entity_id = msg["entity_id"]
    if not can_read(user, entity_id):
        raise DiaryError("source_forbidden")
    state = hass.states.get(entity_id)
    attributes = []
    if state is not None:
        attributes = sorted(key for key, value in state.attributes.items()
                            if isinstance(key, str) and 0 < len(key) <= 120 and number(value) is not None)[:100]
    return {
        "attributes": attributes,
        "reading": reading(state, msg["attribute"], msg["unit"], msg["stale_minutes"], datetime.now(timezone.utc)),
    }


async def backfill(hass, repository, runtime, user, source, start, end):
    end = min(end, time())
    if not (0 <= start < end and end - start <= history.MAX_DAYS * 86400):
        raise DiaryError("history_period")
    if not source["enabled"]:
        raise DiaryError("history_disabled")
    if user.id in runtime.backfills:
        raise DiaryError("history_busy")
    try:
        recorder = get_instance(hass)
    except KeyError:
        raise DiaryError("history_recorder_unavailable") from None
    runtime.backfills.add(user.id)
    try:
        rows, samples, skipped = await recorder.async_add_executor_job(fetch, hass, source, start, end)
        current = await hass.auth.async_get_user(user.id)
        if runtime.closed or current is None or not current.is_active or not can_read(current, source["entity_id"]):
            raise DiaryError("source_forbidden")
        saved = await hass.async_add_executor_job(history.store_backfill, repository, user.id, source, rows)
        return {
            "saved": saved, "available_buckets": len(rows),
            "requested_buckets": ceil(end / history.HOUR) - floor(start / history.HOUR),
            "recorder_rows": samples, "skipped": skipped,
        }
    except (SQLAlchemyError, RuntimeError):
        raise DiaryError("history_recorder_unavailable") from None
    finally:
        runtime.backfills.discard(user.id)


def find_patterns(repository, user_id, source, first, last, zone):
    records, points = history.pattern_inputs(repository, user_id, source, first, last)
    units = {point["unit"] for point in points}
    if len(units) > 1:
        raise DiaryError("patterns_mixed_units")
    stats = calculate(records, {point["utc_hour"]: point["value"] for point in points}, first, last, zone)
    return stats | {"unit": next(iter(units), source["unit"]), "category": source["category"]}


def find_csv_patterns(repository, user_id, series_id, first, last, zone):
    series, records, buckets = history.csv_pattern_inputs(repository, user_id, series_id, first, last)
    return calculate(records, buckets, first, last, zone) | {
        "unit": series["unit"], "category": series["metric"], "source": series["source"],
    }


def latest_weather_period(repository, user_id, series_ids, zone, today):
    """Find the latest rolling year with comparable data for both CSV series."""
    earliest = date(1900, 1, 1)
    until = today + timedelta(days=1)
    begin, end = midnight(earliest, zone), midnight(until, zone)
    first, second = [history.csv_pattern_inputs(repository, user_id, series, begin, end)
                     for series in series_ids]
    records = first[1]
    starts = sorted(record["start"] for record in records)
    if len(starts) < MIN_CASES or not first[2] or not second[2]:
        return None

    earliest_end = max(earliest + timedelta(days=365),
                       datetime.fromtimestamp(starts[MIN_CASES - 1], zone).date() + timedelta(days=1))
    while until >= earliest_end:
        first_day = until - timedelta(days=365)
        begin, end = midnight(first_day, zone), midnight(until, zone)
        if bisect_left(starts, end) - bisect_left(starts, begin) >= MIN_CASES:
            before, after = begin - 29 * DAY, end + 29 * DAY
            window_records = [
                record for record in records if record["start"] < after
                and (record["start"] >= before or record["end"] is not None and record["end"] > before or record["status"] == "active")
            ]
            if all(calculate(window_records, points, begin, end, zone)["comparison"] is not None
                   for _, _, points in (first, second)):
                return {"from": first_day.isoformat(), "until": until.isoformat()}
        until -= timedelta(days=1)
    return None


async def patterns(hass, repository, user, msg, source=None):
    zone = await hass.async_add_executor_job(local_zone, msg.get("timezone", hass.config.time_zone))
    try:
        first, last = date.fromisoformat(msg["from"]), date.fromisoformat(msg["until"])
        today = datetime.now(zone).date()
        if not (1900 <= first.year <= 2200 and 0 < (last - first).days <= 366 and first <= today):
            raise ValueError
        last = min(last, today + timedelta(days=1))
    except ValueError:
        raise DiaryError("invalid_period") from None
    outcome = await hass.async_add_executor_job(
        find_patterns if source is not None else find_csv_patterns,
        repository, user.id, source if source is not None else msg["series_id"],
        midnight(first, zone), midnight(last, zone), zone,
    )
    current = await hass.auth.async_get_user(user.id)
    if current is None or not current.is_active or (
        source is not None and not can_read(current, source["entity_id"])
    ):
        raise DiaryError("source_forbidden")
    return outcome


async def check_alert(hass, repository, user):
    settings = await hass.async_add_executor_job(
        pattern_alerts.load, repository, user.id, hass.config.time_zone,
    )
    empty = {"enabled": settings["enabled"], "notice": None}
    if not settings["enabled"]:
        return empty
    zone = await hass.async_add_executor_job(local_zone, settings["zone"])
    now = datetime.now(zone)
    if pattern_alerts.quiet(settings, now) or (
        settings["last_sent"] is not None and now.timestamp() - settings["last_sent"] < DAY
    ):
        return empty
    try:
        source = await hass.async_add_executor_job(history.get_source, repository, user.id, settings["source_id"])
        if not source["enabled"] or not can_read(user, source["entity_id"]):
            return empty
        state = hass.states.get(source["entity_id"])
        live = reading(state, source["attribute"], source["unit"], min(source["stale_minutes"], 60), now)
        if live["status"] != "ok":
            return empty
        result = await hass.async_add_executor_job(
            pattern_alerts.evaluate, repository, user.id, source, now.timestamp() - 365 * DAY, now.timestamp(), zone,
        )
    except DiaryError:
        return empty
    if result is None:
        return empty
    current = await hass.auth.async_get_user(user.id)
    now = datetime.now(zone)
    if current is None or not current.is_active or not can_read(current, source["entity_id"]) or pattern_alerts.quiet(settings, now):
        return empty
    state = hass.states.get(source["entity_id"])
    live = reading(state, source["attribute"], source["unit"], min(source["stale_minutes"], 60), now)
    if live["status"] != "ok" or (live["unit"] or "") != result["unit"]:
        return empty
    threshold = result.pop("threshold")
    if result["direction"] == "higher" and live["value"] <= threshold:
        return empty
    if result["direction"] == "lower" and live["value"] >= threshold:
        return empty
    if await hass.async_add_executor_job(pattern_alerts.claim, repository, user.id, settings, source, now.timestamp()):
        return {"enabled": True, "notice": result}
    return empty


async def handle(action, hass, repository, user, msg):
    if action == "search":
        query = msg["query"].casefold()
        results = []
        for state in hass.states.async_all():
            if not can_read(user, state.entity_id):
                continue
            name = state.name if isinstance(state.name, str) else state.entity_id
            if len(state.entity_id) > 160 or (query not in state.entity_id and query not in name.casefold()):
                continue
            results.append({"id": state.entity_id, "name": name[:120]})
        results.sort(key=lambda item: item["id"])
        return {"entities": results[:50], "more": len(results) > 50}
    if action == "preview":
        return preview(hass, user, msg)
    if action == "list":
        sources = await hass.async_add_executor_job(config.list_configs, repository, user.id)
        now = datetime.now(timezone.utc)
        for source in sources:
            if source["enabled"] and can_read(user, source["entity_id"]):
                source["reading"] = reading(hass.states.get(source["entity_id"]), source["attribute"],
                                            source["unit"], source["stale_minutes"], now)
            else:
                status = "forbidden" if source["enabled"] else "disabled"
                source["reading"] = {"status": status, "value": None, "unit": None, "reported_at": None}
        return sources
    if action == "pattern_alert_settings":
        settings = await hass.async_add_executor_job(pattern_alerts.load, repository, user.id, hass.config.time_zone)
        return {key: settings[key] for key in ("enabled", "source_id", "zone", "quiet_from", "quiet_until")}
    if action == "pattern_alert_save":
        zone = await hass.async_add_executor_job(local_zone, msg.get("timezone", hass.config.time_zone))
        if msg["enabled"]:
            if "source_id" not in msg:
                raise DiaryError("alert_source_required")
            source = await hass.async_add_executor_job(history.get_source, repository, user.id, msg["source_id"])
            if not source["enabled"] or not can_read(user, source["entity_id"]):
                raise DiaryError("source_forbidden")
        return await hass.async_add_executor_job(pattern_alerts.save, repository, user.id, msg | {"zone": zone.key})
    if action == "pattern_alert_check":
        return await check_alert(hass, repository, user)
    if action == "csv_pattern_series":
        return await hass.async_add_executor_job(history.csv_pattern_series, repository, user.id)
    if action == "weather_latest_period":
        zone = await hass.async_add_executor_job(local_zone, msg.get("timezone", hass.config.time_zone))
        return await hass.async_add_executor_job(
            latest_weather_period, repository, user.id, msg["series_ids"], zone, datetime.now(zone).date()
        )
    if action == "csv_patterns":
        return await patterns(hass, repository, user, msg)
    runtime = hass.data[RUNTIME_KEY]
    if action in ("history", "backfill", "patterns"):
        source = await hass.async_add_executor_job(history.get_source, repository, user.id, msg["source_id"])
        if not can_read(user, source["entity_id"]):
            raise DiaryError("source_forbidden")
        if action == "patterns":
            return await patterns(hass, repository, user, msg, source)
        if action == "backfill":
            return await backfill(hass, repository, runtime, user, source, msg["start"], msg["end"])
        result = await hass.async_add_executor_job(history.history_rows, repository, user.id, source)
        return {key: [row for row in rows if can_read(user, row["entity_id"])]
                for key, rows in result.items()}
    if action in ("delete", "history_clear"):
        remove = config.remove if action == "delete" else history.clear
        result = await hass.async_add_executor_job(remove, repository, user.id, msg["source_id"])
        await runtime.refresh()
        return result
    readable = can_read(user, msg["entity_id"])
    if not readable or hass.states.get(msg["entity_id"]) is None:
        owned = await hass.async_add_executor_job(config.list_configs, repository, user.id)
        existing = any(
            source["id"] == msg.get("source_id") and source["entity_id"] == msg["entity_id"]
            and source["attribute"] == msg["attribute"] for source in owned
        )
        if not readable and (msg["enabled"] or not existing):
            raise DiaryError("source_forbidden")
        if not existing:
            raise DiaryError("source_missing")
    if msg["enabled"]:
        result = preview(hass, user, msg)["reading"]
        if result["status"] in ("non_numeric", "unit_mismatch"):
            raise DiaryError("source_" + result["status"])
        msg = msg | {"unit": msg["unit"] or result["unit"] or ""}
    result = await hass.async_add_executor_job(config.save, repository, user.id, msg)
    await runtime.refresh()
    return result


def command(action, schema):
    @websocket_api.websocket_command({
        vol.Required("type"): f"{DOMAIN}/sources_{action}",
        **schema,
    })
    @websocket_api.async_response
    async def execute(hass, connection, msg):
        user = await authenticated_user(hass, connection)
        if user is None:
            connection.send_error(msg["id"], "unauthorized", "An active user account is required")
            return
        repository = hass.data.get(DOMAIN)
        if repository is None:
            connection.send_error(msg["id"], "not_loaded", "Headache Insights is unavailable")
            return
        try:
            result = await handle(action, hass, repository, user, msg)
        except DiaryError as err:
            connection.send_error(msg["id"], str(err), "Source request rejected")
        except sqlite3.Error:
            connection.send_error(msg["id"], "storage_error", "Source storage unavailable")
        else:
            connection.send_result(msg["id"], result)
    return execute

PERIOD = {
    vol.Required("from"): vol.Match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z"),
    vol.Required("until"): vol.Match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z"),
    vol.Optional("timezone"): vol.All(str, vol.Length(max=100)),
}



def register(hass):
    for action, schema in (
        ("search", {vol.Optional("query", default=""): vol.All(str, vol.Length(max=160), vol.Strip)}),
        ("preview", PARAMETERS),
        ("list", {}),
        ("save", PARAMETERS | {
            vol.Optional("source_id"): IDENTIFIER,
            vol.Required("category"): vol.All(str, vol.Strip, vol.Length(min=1, max=80)),
            vol.Optional("enabled", default=True): bool,
            vol.Optional("collect", default=False): bool,
        }),
        ("delete", {vol.Required("source_id"): IDENTIFIER}),
        ("history", {vol.Required("source_id"): IDENTIFIER}),
        ("patterns", PERIOD | {vol.Required("source_id"): IDENTIFIER}),
        ("csv_patterns", PERIOD | {vol.Required("series_id"): IDENTIFIER}),
        ("weather_latest_period", {
            vol.Required("series_ids"): vol.All([IDENTIFIER], vol.Length(min=2, max=2), vol.Unique()),
            vol.Optional("timezone"): vol.All(str, vol.Length(max=100)),
        }),
        ("csv_pattern_series", {}),
        ("pattern_alert_settings", {}),
        ("pattern_alert_save", {
            vol.Required("enabled"): bool,
            vol.Optional("source_id"): IDENTIFIER,
            vol.Optional("timezone"): vol.All(str, vol.Length(max=100)),
            vol.Optional("quiet_from", default=pattern_alerts.QUIET_FROM): vol.All(int, vol.Range(min=0, max=1439)),
            vol.Optional("quiet_until", default=pattern_alerts.QUIET_UNTIL): vol.All(int, vol.Range(min=0, max=1439)),
        }),
        ("pattern_alert_check", {}),
        ("history_clear", {vol.Required("source_id"): IDENTIFIER, vol.Required("confirmed"): vol.Equal(True)}),
        ("backfill", {
            vol.Required("source_id"): IDENTIFIER, vol.Required("confirmed"): vol.Equal(True),
            vol.Required("start"): vol.Any(int, float), vol.Required("end"): vol.Any(int, float),
        }),
    ):
        websocket_api.async_register_command(hass, command(action, schema))
