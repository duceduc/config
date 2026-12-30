"""WebSocket schemas for the private CSV wizard."""

import voluptuous as vol

from ..diary_csv import PRESET
from . import batches, observations
from .csv_rows import DATE_FORMATS, DELIMITERS, ENCODINGS, FIELDS, MAX_BYTES, MAX_CELL, MAX_COLUMNS, MAX_ROWS


def text(limit, minimum=0):
    return vol.All(str, vol.Length(min=minimum, max=limit))


def integer(minimum, maximum):
    return vol.All(int, vol.Range(min=minimum, max=maximum))


COLUMN = integer(0, MAX_COLUMNS - 1)
PROFILE_NAME = vol.All(text(60, 1), vol.Strip, vol.Length(min=1))
ROW_KEY = vol.Match(r"^[1-9][0-9]{0,3}\Z")
DECISION_KEY = vol.Match(r"^[1-9][0-9]{0,3}(?::(?:0|[1-9][0-9]?))?\Z")
COLUMN_KEY = vol.Match(r"^(0|[1-9][0-9]?)\Z")
DIGEST = vol.Match(r"^[a-f0-9]{64}\Z")
FILE = {
    vol.Required("file"): text(((MAX_BYTES + 2) // 3) * 4, 4),
    vol.Required("rules"): {
        vol.Optional("target"): vol.In(("episodes", observations.TARGET)),
        vol.Optional("layout"): vol.In(("long", "wide")),
        vol.Optional("wide_columns"): vol.All([{
            vol.Required("column"): integer(-1, MAX_COLUMNS - 1),
            vol.Required("metric"): text(80),
            vol.Required("unit"): text(48),
        }], vol.Length(max=8)),
        vol.Optional("observation_defaults"): {
            vol.Optional("source"): text(80),
            vol.Optional("metric"): text(80),
            vol.Optional("unit"): text(48),
        },
        vol.Optional("encoding"): vol.In(ENCODINGS),
        vol.Optional("delimiter"): vol.In(DELIMITERS),
        vol.Optional("header"): integer(1, MAX_ROWS + 50),
        vol.Optional("data_start"): integer(2, MAX_ROWS + 51),
        vol.Optional("preset"): vol.In(("generic", "migraine_buddy", PRESET)),
        vol.Optional("date_format"): vol.In(DATE_FORMATS),
        vol.Optional("duration_unit"): vol.In(("minutes", "hours", "hh:mm", "hours_minutes")),
        vol.Optional("timezone"): text(100, 1),
        vol.Optional("decimal"): vol.In((".", ",")),
        vol.Optional("dst"): vol.In(("reject", "earlier", "later")),
        vol.Optional("tag_separator"): text(8),
        vol.Optional("pain_scale"): integer(1, 100),
        vol.Optional("missing"): vol.All([text(64)], vol.Length(max=20)),
        vol.Optional("source"): text(80, 1),
        vol.Optional("category_aliases"): vol.All({text(120, 1): text(120, 1)}, vol.Length(max=20)),
        vol.Optional("signature"): DIGEST,
        vol.Optional("mapping"): {vol.In(set(FIELDS) | set(observations.FIELDS)): vol.Any(COLUMN, vol.All([COLUMN], vol.Length(min=1, max=8)))},
    },
}
STAGE = {
    **FILE,
    vol.Optional("corrections"): vol.All(
        {ROW_KEY: vol.All({COLUMN_KEY: text(MAX_CELL)}, vol.Length(max=16))},
        vol.Length(max=50),
    ),
}
NAME = {vol.Required("name"): PROFILE_NAME}
COMMANDS = {
    "import_observations": (observations.list_recent, {}),
    "import_inspect": (batches.inspect, FILE),
    "import_preview": (batches.preview, STAGE),
    "import_commit": (batches.commit, {
        **STAGE, vol.Required("token"): DIGEST,
        vol.Required("confirmed"): vol.Equal(True),
        vol.Optional("decisions"): vol.All(
            {DECISION_KEY: vol.In(("skip", "new", "update"))}, vol.Length(max=observations.MAX_MEASUREMENTS),
        ),
    }),
    "import_batches": (batches.list_batches, {}),
    "import_rollback": (batches.rollback, {
        vol.Required("batch_id"): vol.Match(r"^[a-f0-9]{32}\Z"),
        vol.Required("confirmed"): vol.Equal(True),
    }),
    "import_mapping_list": (batches.list_mappings, {}),
    "import_mapping_read": (batches.read_mapping, NAME),
    "import_mapping_save": (batches.save_mapping, FILE | NAME),
    "import_mapping_delete": (batches.delete_mapping, NAME),
}
