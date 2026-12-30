"""Set up one local diary integration through the admin UI."""

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow

from . import DOMAIN


class HeadacheInsightsFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        self._async_abort_entries_match()
        if user_input is not None and user_input["acknowledged"]:
            return self.async_create_entry(title="Headache Insights", data={})
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required("acknowledged", default=False): bool}),
            errors={"base": "acknowledgment_required"} if user_input else {},
        )
