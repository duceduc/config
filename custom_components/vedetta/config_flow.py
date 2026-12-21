# SPDX-License-Identifier: GPL-3.0-only — additional terms in NOTICE
"""How Vedetta is added to Home Assistant.

- With the app (Supervisor): the app announces itself (discovery "vedetta": address, port, key); Home Assistant shows Vedetta among the
  discovered integrations and the person only confirms. A new announcement (another port after a restart of the app) updates the entry.
- Vedetta in Docker with the configuration of Home Assistant mounted: it writes link.json next to this integration, read at the start of
  Home Assistant (__init__.py): Vedetta is offered as discovered and the person only confirms; a new address updates the entry.
- Vedetta in Docker without that: the person writes its address and the key set in VEDETTA_INTEGRATION_KEY.
Before an entry is made the app is asked once: a wrong key or an address that does not answer is said in the form."""
from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import VedettaAuthError, VedettaClient, VedettaError
from .const import CONF_HOST, CONF_KEY, CONF_PORT, CONF_URL, DOMAIN

try:
    from homeassistant.helpers.service_info.hassio import HassioServiceInfo
except ImportError:          # Home Assistant before 2025.1
    from homeassistant.components.hassio import HassioServiceInfo


def url_of(data: dict) -> str:
    """The address of the app in an entry: written by hand (Docker) or made from the announcement."""
    return data.get(CONF_URL) or "http://%s:%s" % (data[CONF_HOST], data[CONF_PORT])


class VedettaConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._found: dict[str, Any] = {}
        self._addon = "Vedetta"

    async def _try(self, url: str, key: str) -> str | None:
        """None when the app answers with this key, else the error of the form."""
        try:
            await VedettaClient(async_get_clientsession(self.hass), url, key).cards()
        except VedettaAuthError:
            return "invalid_auth"
        except VedettaError:
            return "cannot_connect"
        return None

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> ConfigFlowResult:
        config = discovery_info.config or {}
        self._found = {CONF_HOST: config.get("host"), CONF_PORT: config.get("port"), CONF_KEY: config.get("key")}
        self._addon = discovery_info.name or "Vedetta"
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured(updates=self._found)
        self.context["title_placeholders"] = {"name": self._addon}
        return await self.async_step_hassio_confirm()

    async def async_step_hassio_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            error = await self._try(url_of(self._found), self._found[CONF_KEY] or "")
            if error is None:
                return self.async_create_entry(title=self._addon, data=self._found)
            errors["base"] = error
        return self.async_show_form(step_id="hassio_confirm", description_placeholders={"addon": self._addon}, errors=errors)

    async def async_step_integration_discovery(self, discovery_info: dict[str, Any]) -> ConfigFlowResult:
        self._found = {CONF_URL: discovery_info[CONF_URL], CONF_KEY: discovery_info[CONF_KEY]}
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured(updates=self._found)
        self.context["title_placeholders"] = {"name": "Vedetta"}
        return await self.async_step_docker_confirm()

    async def async_step_docker_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            error = await self._try(self._found[CONF_URL], self._found[CONF_KEY])
            if error is None:
                return self.async_create_entry(title="Vedetta", data=self._found)
            errors["base"] = error
        return self.async_show_form(step_id="docker_confirm", description_placeholders={"url": self._found[CONF_URL]}, errors=errors)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        errors: dict[str, str] = {}
        if user_input is not None:
            url = user_input[CONF_URL].strip().rstrip("/")
            if not url.startswith(("http://", "https://")):
                url = "http://" + url
            error = await self._try(url, user_input[CONF_KEY].strip())
            if error is None:
                return self.async_create_entry(title="Vedetta", data={CONF_URL: url, CONF_KEY: user_input[CONF_KEY].strip()})
            errors["base"] = error
        schema = vol.Schema({vol.Required(CONF_URL, default=(user_input or {}).get(CONF_URL, "")): str, vol.Required(CONF_KEY): str})
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)
