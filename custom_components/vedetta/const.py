# SPDX-License-Identifier: GPL-3.0-only — additional terms in NOTICE
"""Names shared by the files of the integration."""

DOMAIN = "vedetta"
CONF_HOST = "host"
CONF_PORT = "port"
CONF_KEY = "key"
CONF_URL = "url"
STATIC_URL = "/vedetta_static"          # where Home Assistant serves the files of the cards
CARDS_JS = "vedetta-cards.js"           # the module that defines both cards
TIMEOUT_S = 10
CACHE_S = 5                             # several cards on one screen share one answer of the app
LINK_FILE = "link.json"        # written by Vedetta in Docker next to this integration: its address and the key (Docker discovery)
