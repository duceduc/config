"""Headache Insights Home Assistant integration."""

import json
from pathlib import Path
from urllib.parse import urlencode

from aiohttp.web import Response

from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv
from homeassistant.loader import async_get_integration

from .models import DiaryError
from .repository import Repository

DOMAIN = "headache_insights"
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
CARD_URL = "/headache_insights/headache_insights.js"


class CardLoaderView(HomeAssistantView):
    """Serve a fresh module URL for the installed integration version."""

    url = "/headache_insights/loader.js"
    extra_urls = ["/headache_insights/card.js"]
    name = "headache_insights:card_loader"
    requires_auth = False

    def __init__(self, version: str) -> None:
        bundle = f"{CARD_URL}?{urlencode({'v': version})}"
        self.module = f"import {json.dumps(bundle)};\n"

    async def get(self, request) -> Response:
        return Response(
            text=self.module,
            content_type="text/javascript",
            headers={"Cache-Control": "no-store"},
        )


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    from .websocket import register_commands

    integration = await async_get_integration(hass, DOMAIN)
    hass.http.register_view(CardLoaderView(integration.manifest["version"]))
    register_commands(hass)
    await hass.http.async_register_static_paths([
        StaticPathConfig(CARD_URL, str(Path(__file__).parent / "www" / "headache_insights.js"), False)
    ])
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .sources.runtime import RUNTIME_KEY, SourceRuntime

    repository = Repository(hass.config.path(".storage", "headache_insights.sqlite3"))
    try:
        await hass.async_add_executor_job(repository.initialize)
    except DiaryError as err:
        raise ConfigEntryError("Headache Insights storage could not be opened") from err
    runtime = SourceRuntime(hass, repository)
    await runtime.refresh()
    hass.data[DOMAIN] = repository
    hass.data[RUNTIME_KEY] = runtime
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    from .sources.runtime import RUNTIME_KEY

    runtime = hass.data.pop(RUNTIME_KEY, None)
    if runtime:
        runtime.close()
    hass.data.pop(DOMAIN, None)
    return True
