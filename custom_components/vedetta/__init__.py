# SPDX-License-Identifier: GPL-3.0-only — additional terms in NOTICE
"""Vedetta for Home Assistant: the two dashboard cards (overview and radar) of the Vedetta app.

The integration only reads: the cards ask Home Assistant over its WebSocket (vedetta/cards, vedetta/check), with the login and the
permissions of Home Assistant; Home Assistant asks the app with the key of the integration. The JavaScript of the cards is served by Home
Assistant itself and loaded on every dashboard, so both cards are in the card picker with no resource to add by hand.
"vedetta/check" asks the app for one check cycle now, the same as the button "Scan now": it never commands a device."""
from __future__ import annotations

import logging
from pathlib import Path

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import VedettaAuthError, VedettaClient, VedettaError
from .config_flow import url_of
from .const import CARDS_JS, CONF_KEY, DOMAIN, LINK_FILE, STATIC_URL

_LOGGER = logging.getLogger(__name__)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
FRONTEND = Path(__file__).parent / "frontend"


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Once per start of Home Assistant: the files of the cards and the two WebSocket commands."""
    version = await hass.async_add_executor_job(_version)
    await hass.http.async_register_static_paths([StaticPathConfig(STATIC_URL, str(FRONTEND), False)])
    add_extra_js_url(hass, "%s/%s?v=%s" % (STATIC_URL, CARDS_JS, version))
    websocket_api.async_register_command(hass, ws_cards)
    websocket_api.async_register_command(hass, ws_check)
    link = await hass.async_add_executor_job(_docker_link)
    if link:
        hass.async_create_task(hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_INTEGRATION_DISCOVERY}, data=link))
    return True


def _docker_link() -> dict | None:
    """Vedetta in Docker with the configuration of Home Assistant mounted writes link.json next to this integration (its address on the LAN
    and the key): it is offered as discovered, or a configured entry follows a new address. None when there is none or it is not readable."""
    import json
    try:
        data = json.loads((Path(__file__).parent / LINK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    url, key = data.get("url"), data.get("key")
    return {"url": url, "key": key} if isinstance(url, str) and url.startswith(("http://", "https://")) and isinstance(key, str) and key else None


def _version() -> str:
    import json
    return json.loads((Path(__file__).parent / "manifest.json").read_text(encoding="utf-8")).get("version", "0")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    entry.runtime_data = VedettaClient(async_get_clientsession(hass), url_of(entry.data), entry.data[CONF_KEY])
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return True


@callback
def _client(hass: HomeAssistant) -> VedettaClient | None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry.runtime_data
    return None


def with_entities(hass: HomeAssistant, data: dict) -> dict:
    """Each device shared with Home Assistant gets the id of its tracker entity (the cards open its more-info on a tap)."""
    registry = er.async_get(hass)
    devices = []
    for d in data.get("devices") or []:
        uid = d.get("uid")
        entity_id = registry.async_get_entity_id("device_tracker", "mqtt", uid + "_tracker") if uid else None
        devices.append({**d, "entity_id": entity_id} if entity_id else d)
    return {**data, "devices": devices}


@websocket_api.websocket_command({vol.Required("type"): "vedetta/cards", vol.Optional("lang"): str})
@websocket_api.async_response
async def ws_cards(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    client = _client(hass)
    if client is None:
        connection.send_error(msg["id"], "not_configured", "Vedetta is not configured")
        return
    try:
        data = await client.cards(msg.get("lang") or hass.config.language or "")
    except VedettaAuthError:
        connection.send_error(msg["id"], "invalid_auth", "Vedetta refused the key")
        return
    except VedettaError as exc:
        connection.send_error(msg["id"], "unreachable", "Vedetta does not answer (%s)" % exc)
        return
    connection.send_result(msg["id"], with_entities(hass, data))


@websocket_api.websocket_command({vol.Required("type"): "vedetta/check"})
@websocket_api.async_response
async def ws_check(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    client = _client(hass)
    if client is None:
        connection.send_error(msg["id"], "not_configured", "Vedetta is not configured")
        return
    try:
        await client.check()
    except VedettaError as exc:
        connection.send_error(msg["id"], "unreachable", "Vedetta does not answer (%s)" % exc)
        return
    connection.send_result(msg["id"], {"ok": True})
