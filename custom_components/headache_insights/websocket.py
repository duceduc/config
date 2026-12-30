"""Authenticated entry points. Owner scope comes exclusively from HA auth."""

from datetime import date, datetime, time, timedelta
from functools import partial
import sqlite3

import voluptuous as vol
from homeassistant.components import websocket_api

from . import DOMAIN
from .analytics import midnight, month_start
from .consult import SECTIONS, consult_report
from .diary_csv import export_page
from .importers.csv_rows import MAX_BYTES, MAX_ROWS
from .repository import DIARY_SEARCH_FIELDS
from .models import DETAILS, MAX_MEDICATION_EVENTS, MEDICATION_FIELDS, DiaryError, local_zone

EPISODE_SCHEMA = {
    vol.Optional("start"): vol.All(str, vol.Length(max=40)),
    vol.Optional("end"): vol.All(str, vol.Length(max=40)),
    vol.Required("status"): vol.In(("active", "closed", "unknown")),
    vol.Optional("pain"): vol.Any(None, int, float),
    vol.Optional("medication_events"): vol.All(
        [{vol.Required(key): vol.All(str, vol.Length(max=limit)) for key, limit in MEDICATION_FIELDS.items()}],
        vol.Length(max=MAX_MEDICATION_EVENTS),
    ),
    **{vol.Optional(field): vol.All(str, vol.Length(max=4000 if field == "notes" else 300)) for field in DETAILS},
}
IDENTIFIER = vol.Match(r"^[0-9a-f]{32}\Z")


async def authenticated_user(hass, connection):
    user = connection.user
    current = await hass.auth.async_get_user(user.id) if user else None
    if current is None or not current.is_active or current.system_generated:
        return None
    return current


async def dispatch(hass, connection, msg, method, *args):
    current = await authenticated_user(hass, connection)
    if current is None:
        connection.send_error(msg["id"], "unauthorized", "An active user account is required")
        return
    repository = hass.data.get(DOMAIN)
    if repository is None:
        connection.send_error(msg["id"], "not_loaded", "Headache Insights is unavailable")
        return
    try:
        result = await hass.async_add_executor_job(
            partial(method, repository, current.id, *args)
        )
    except DiaryError as err:
        connection.send_error(msg["id"], str(err), "Diary request rejected")
    except sqlite3.Error:
        connection.send_error(msg["id"], "storage_error", "Diary storage unavailable")
    else:
        if msg["type"] == f"{DOMAIN}/clear":
            from .sources.runtime import RUNTIME_KEY

            runtime = hass.data.get(RUNTIME_KEY)
            if runtime:
                await runtime.refresh()
        connection.send_result(msg["id"], result)


def read_dashboard(repository, user, msg, default_zone):
    zone = local_zone(msg.get("timezone", default_zone))
    try:
        first = date.fromisoformat(msg["from"])
        last = date.fromisoformat(msg["until"])
        all_time = msg.get("all_time", False)
        if all_time:
            first = date(1900, 1, 1)
            last = datetime.now(zone).date() + timedelta(days=1)
        if not (1900 <= first.year <= 2200 and 0 < (last - first).days and
                (all_time or (last - first).days <= 366)):
            raise ValueError
        begin = datetime.combine(first, time.min, zone).timestamp()
        end = datetime.combine(last, time.min, zone).timestamp()
    except ValueError:
        raise DiaryError("invalid_period") from None
    cursor = tuple(msg["cursor"]) if "cursor" in msg else None
    return repository.dashboard(
        user, begin, end, zone, msg.get("limit", 25), cursor, msg.get("category", ""),
        (first, last) if cursor is None and not all_time else None,
    )


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/dashboard",
    vol.Required("from"): vol.All(str, vol.Length(min=10, max=10)),
    vol.Required("until"): vol.All(str, vol.Length(min=10, max=10)),
    vol.Optional("timezone"): vol.All(str, vol.Length(max=100)),
    vol.Optional("limit"): vol.All(int, vol.Range(min=1, max=100)),
    vol.Optional("cursor"): vol.ExactSequence((vol.Coerce(float), IDENTIFIER)),
    vol.Optional("all_time"): bool,
    vol.Optional("category"): vol.All(str, vol.Length(max=300)),
})
@websocket_api.async_response
async def dashboard(hass, connection, msg):
    await dispatch(hass, connection, msg, read_dashboard, msg, hass.config.time_zone)


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/wizard_favorites"})
@websocket_api.async_response
async def wizard_favorites(hass, connection, msg):
    await dispatch(hass, connection, msg, lambda repository, user: repository.wizard_favorites(user))


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/diary_search",
    vol.Required("query"): vol.All(str, vol.Strip, vol.Length(min=1, max=120)),
    vol.Optional("field", default=""): vol.In(("", *DIARY_SEARCH_FIELDS)),
    vol.Optional("cursor"): vol.ExactSequence((vol.Coerce(float), IDENTIFIER)),
})
@websocket_api.async_response
async def diary_search(hass, connection, msg):
    cursor = tuple(msg["cursor"]) if "cursor" in msg else None
    await dispatch(hass, connection, msg, lambda repository, user, *args: repository.search_diary(user, *args),
                   msg["query"], msg["field"], cursor)


def read_calendar(repository, user, msg, default_zone):
    zone = local_zone(msg.get("timezone", default_zone))
    try:
        first = date.fromisoformat(msg["month"] + "-01")
        if not 1900 <= first.year <= 2200:
            raise ValueError
    except ValueError:
        raise DiaryError("invalid_period") from None
    return repository.calendar_days(user, first, month_start(first, 1), zone, msg.get("category", ""))


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/calendar",
    vol.Required("month"): vol.Match(r"^[0-9]{4}-[0-9]{2}\Z"),
    vol.Optional("timezone"): vol.All(str, vol.Length(max=100)),
    vol.Optional("category"): vol.All(str, vol.Length(max=300)),
})
@websocket_api.async_response
async def calendar(hass, connection, msg):
    await dispatch(hass, connection, msg, read_calendar, msg, hass.config.time_zone)


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/export_csv",
    vol.Optional("cursor"): IDENTIFIER,
})
@websocket_api.async_response
async def export_csv(hass, connection, msg):
    await dispatch(hass, connection, msg, export_page, msg.get("cursor"), MAX_BYTES, MAX_ROWS)


def read_monthly_report(repository, user, msg, default_zone):
    zone = local_zone(msg.get("timezone", default_zone))
    latest = month_start(datetime.now(zone).date(), -1)
    if "month" not in msg:
        month = latest
    else:
        try:
            month = date.fromisoformat(msg["month"] + "-01")
        except ValueError:
            raise DiaryError("invalid_report_month") from None
        if month.year < 1900 or month > latest:
            raise DiaryError("invalid_report_month")
    return repository.monthly_report(user, month, zone)


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/monthly_report",
    vol.Optional("month"): vol.Match(r"^[0-9]{4}-[0-9]{2}\Z"),
    vol.Optional("timezone"): vol.All(str, vol.Length(max=100)),
})
@websocket_api.async_response
async def monthly_report(hass, connection, msg):
    await dispatch(hass, connection, msg, read_monthly_report, msg, hass.config.time_zone)


def read_consult_report(repository, user, msg, default_zone):
    zone = local_zone(msg.get("timezone", default_zone))
    try:
        first = date.fromisoformat(msg["from"])
        last = date.fromisoformat(msg["until"])
        if not (1900 <= first.year <= 2200 and 0 < (last - first).days <= 366):
            raise ValueError
    except ValueError:
        raise DiaryError("invalid_period") from None
    return consult_report(repository, user, midnight(first, zone), midnight(last, zone), zone, msg["include"])


@websocket_api.websocket_command({
    vol.Required("type"): f"{DOMAIN}/consult_report",
    vol.Required("from"): vol.All(str, vol.Length(min=10, max=10)),
    vol.Required("until"): vol.All(str, vol.Length(min=10, max=10)),
    vol.Required("include"): vol.All([vol.In(SECTIONS)], vol.Length(min=1, max=len(SECTIONS)), vol.Unique()),
    vol.Optional("timezone"): vol.All(str, vol.Length(max=100)),
})
@websocket_api.async_response
async def consult(hass, connection, msg):
    await dispatch(hass, connection, msg, read_consult_report, msg, hass.config.time_zone)


def register_commands(hass):
    from .importers.api import COMMANDS
    from .sources.api import register as register_sources

    register_sources(hass)

    for name, (handler, schema) in COMMANDS.items():
        websocket_api.async_register_command(hass, import_command(name, handler, schema))
    websocket_api.async_register_command(hass, dashboard)
    websocket_api.async_register_command(hass, calendar)
    websocket_api.async_register_command(hass, wizard_favorites)
    websocket_api.async_register_command(hass, diary_search)
    websocket_api.async_register_command(hass, monthly_report)
    websocket_api.async_register_command(hass, consult)
    websocket_api.async_register_command(hass, export_csv)
    for action in ("start", "add", "edit", "stop", "delete", "clear"):
        schema = {
            vol.Required("type"): f"{DOMAIN}/{action}",
        }
        if action in ("start", "add", "edit", "stop"):
            schema.update({
                vol.Optional("allow_overlap"): bool,
                vol.Optional("timezone"): vol.All(str, vol.Length(max=100)),
            })
        if action in ("edit", "stop", "delete"):
            schema.update({
                vol.Required("episode_id"): IDENTIFIER,
                vol.Required("version"): vol.All(int, vol.Range(min=1)),
            })
        if action == "start":
            schema[vol.Optional("episode")] = {
                key: value for key, value in EPISODE_SCHEMA.items()
                if key.schema not in ("status", "end")
            }
        if action in ("add", "edit"):
            schema[vol.Required("episode")] = {
                **{key: value for key, value in EPISODE_SCHEMA.items() if key.schema != "start"},
                vol.Required("start"): vol.All(str, vol.Length(max=40)),
            }
        websocket_api.async_register_command(hass, mutation_command(action, schema))


def mutation_command(action, schema):
    @websocket_api.websocket_command(schema)
    @websocket_api.async_response
    async def mutate(hass, connection, msg):
        await dispatch(
            hass, connection, msg, write_diary, action,
            msg, msg.get("timezone", hass.config.time_zone),
        )

    return mutate


def write_diary(repository, user, action, msg, zone):
    return repository.mutate(user, action, msg, zone)


def import_command(name, handler, schema):
    @websocket_api.websocket_command({
        vol.Required("type"): f"{DOMAIN}/{name}",
        **schema,
    })
    @websocket_api.async_response
    async def command(hass, connection, msg):
        await dispatch(hass, connection, msg, handler, msg, hass.config.time_zone)

    return command
