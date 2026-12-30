"""Track configured HA publications and batch writes to private SQLite."""

from collections import defaultdict
import logging
import sqlite3

from homeassistant.auth.permissions.const import POLICY_READ
from homeassistant.core import callback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_state_report_event,
)

from . import history

RUNTIME_KEY = "headache_insights_source_runtime"
_LOGGER = logging.getLogger(__name__)


class SourceRuntime:
    def __init__(self, hass, repository):
        self.hass = hass
        self.repository = repository
        self.sources = {}
        self.pending = {}
        self.listeners = []
        self.backfills = set()
        self.timer = None
        self.flushing = False
        self.closed = False
        self.refresh_id = 0
        self.storage_error = False

    async def refresh(self):
        self.refresh_id += 1
        refresh_id = self.refresh_id
        configs = await self.hass.async_add_executor_job(history.collection_configs, self.repository)
        if self.closed or refresh_id != self.refresh_id:
            return
        sources = defaultdict(list)
        for config in configs:
            sources[config["entity_id"]].append(config)
        if sources.keys() != self.sources.keys():
            for unsubscribe in self.listeners:
                unsubscribe()
            self.listeners = [
                track(self.hass, list(sources), self.on_state)
                for track in (async_track_state_change_event, async_track_state_report_event)
            ] if sources else []
        self.sources = sources

    @callback
    def on_state(self, event):
        state = event.data.get("new_state")
        if state is None:
            return
        reported = event.data.get("last_reported", state.last_updated).timestamp()
        received = event.time_fired.timestamp()
        for source in self.sources.get(state.entity_id, ()):
            if reported < source["collect_since"]:
                continue
            row = history.observation(state, source, "live", reported, received)
            if row is not None:
                key = (source["id"], source["revision"], row[0])
                previous = self.pending.get(key)
                if previous is None or row[1] >= previous[1][1]:
                    self.pending[key] = (source, row)
        self.schedule()

    @callback
    def schedule(self):
        if self.pending and not self.closed and not self.timer and not self.flushing:
            self.timer = async_call_later(self.hass, 1, self.flush)

    async def flush(self, _now):
        self.timer = None
        self.flushing = True
        pending, self.pending = self.pending, {}
        try:
            users = {}
            rows = defaultdict(list)
            for key, (source, row) in pending.items():
                user_id = source["ha_user_id"]
                if user_id not in users:
                    users[user_id] = await self.hass.auth.async_get_user(user_id)
                user = users[user_id]
                if user and user.is_active and not user.system_generated and user.permissions.check_entity(
                    source["entity_id"], POLICY_READ
                ):
                    rows[key[:2]].append((source, row))
            if rows and not self.closed:
                updates = [(items[0][0], [item[1] for item in items]) for items in rows.values()]
                await self.hass.async_add_executor_job(history.store_live, self.repository, updates)
                self.storage_error = False
        except sqlite3.Error:
            if not self.storage_error:
                _LOGGER.warning("Headache Insights could not store source observations")
                self.storage_error = True
        finally:
            self.flushing = False
            self.schedule()

    @callback
    def close(self):
        self.closed = True
        if self.timer:
            self.timer()
        for unsubscribe in self.listeners:
            unsubscribe()
        self.pending.clear()
