"""Bounded CSV reading and explicit normalization for attack imports."""

import base64
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
import re
import unicodedata

from .. import diary_csv
from ..models import DETAILS, DiaryError, episode, instant, local_zone

MAX_BYTES = 192 * 1024
MAX_ROWS = 1000
MAX_COLUMNS = 64
MAX_CELL = 4000
FIELDS = ("start", "start_time", "start_offset", "end", "end_time", "end_offset",
          "duration", "pain", "record_id", "timezone", "medication_events", *DETAILS)
TAG_FIELDS = ("location", "symptoms", "prodrome", "factors", "impact", "medication", "relief")
DELIMITERS = (",", ";", "\t")
ENCODINGS = ("utf-8-sig", "cp1252", "iso-8859-1")
DATE_FORMATS = {
    "iso": "", "dmy_dash_short": "%d-%m-%y %H:%M", "dmy_slash": "%d/%m/%Y %H:%M",
    "dmy_dash": "%d-%m-%Y %H:%M", "mdy_slash": "%m/%d/%Y %H:%M",
    "mdy_slash_short": "%m/%d/%y %H:%M", "mdy_ampm": "%m/%d/%Y %I:%M %p",
}


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def header_key(header):
    return re.sub(r"[^a-z0-9#]", "", unicodedata.normalize("NFKD", header).casefold())


ALIASES = {
    "start": ("start", "start date", "start time", "started", "begonnen", "begintijd", "startdatum", "attack start"),
    "end": ("end", "end date", "ended", "geëindigd", "geeindigd", "eindtijd", "attack end"),
    "duration": ("duration", "duur", "attack duration"),
    "start_offset": ("start UTC offset", "start UTC offset in minutes", "start offset", "started UTC offset", "begin UTC offset", "start timezone UTC offset", "begonnen UTC offset", "start UTC-verschuiving", "UTC-offset begintijd"),
    "end_offset": ("end UTC offset", "end UTC offset in minutes", "end offset", "ended UTC offset", "einde UTC offset", "end timezone UTC offset", "geëindigd UTC offset", "UTC-offset eindtijd"),
    "category": ("type", "category", "attack type", "aanvalstype", "type aanval", "headache type"),
    "pain": ("pain", "pijn", "pijnscore", "pain score", "pain intensity", "intensity", "pijnintensiteit", "pain level", "pijnniveau"),
    "location": ("location", "pain location", "pijnlocatie", "pijnlocaties"),
    "symptoms": ("symptoms", "symptomen"),
    "prodrome": ("prodrome", "voorafgaande verschijnselen", "aura"),
    "factors": ("suspected triggers", "triggers", "vermoedelijke triggers", "mogelijke triggers"),
    "impact": ("impact", "activities", "activiteit", "activiteiten"),
    "medication": ("medication", "medications", "medicatie"),
    "relief": ("relief", "relief methods", "verlichting", "verlichtingsmethoden"),
    "notes": ("notes", "note", "notitie", "notities", "opmerkingen"),
    "record_id": ("record id", "attack id", "episode id"),
}


def suggested_mapping(headers):
    normalized = [
        re.sub(r"(utc(?:time)?offset)(?:in)?(?:mins?|minutes?)$", r"\1", header_key(value))
        for value in headers
    ]
    mapping = {}
    for field, names in ALIASES.items():
        matches = [index for index, value in enumerate(normalized)
                   if value in {header_key(name) for name in names}]
        if len(matches) == 1:
            mapping[field] = matches[0]
    return mapping


MIGRAINE_GROUPS = {
    "location": ("Aanval locatie", "Pijnposities", "Attack location", "Pain positions"),
    "symptoms": ("Meest hinderlijke symptoom", "Most bothersome symptom"),
    "prodrome": ("Voorgevoelige Symptomen", "Premonitory symptoms"),
    "factors": ("Potentiële triggers", "Potential triggers"),
    "impact": ("Beïnvloede activiteiten", "Affected activities"),
    "medication": (
        "Nuttige medicatie", "Enigszins nuttige medicatie", "Nutteloze medicatie", "Onzekere medicatie",
        "Helpful medications", "Somewhat helpful medications", "Unhelpful medications", "Unsure medications",
    ),
    "relief": (
        "Nuttige niet-medicamenteuze verlichtingsmethoden", "Enigszins nuttige niet-medicamenteuze verlichtingsmethoden",
        "Nutteloze niet-medicamenteuze verlichtingsmethoden", "Onzekere niet-medicamenteuze verlichtingsmethoden",
        "Helpful non-medication relief methods", "Somewhat helpful non-medication relief methods",
        "Unhelpful non-medication relief methods", "Unsure non-medication relief methods",
    ),
}


def migraine_mapping(headers, mapping):
    keys = [header_key(header) for header in headers]
    mapping = dict(mapping)
    for field, names in MIGRAINE_GROUPS.items():
        recognized = {header_key(name) for name in names + ALIASES[field]}
        indices = [index for index, key in enumerate(keys) if key in recognized]
        if indices:
            mapping[field] = indices[0] if len(indices) == 1 else indices[:8]
    categories = [index for index, key in enumerate(keys) if key in ("aanvalstypen", "attacktypes")]
    if len(categories) == 1:
        mapping["category"] = categories[0]
    return mapping


def decode(encoded, encoding):
    try:
        raw = base64.b64decode(encoded, validate=True)
        if not raw or len(raw) > MAX_BYTES:
            raise DiaryError("csv_size")
        text = raw.decode(encoding).removeprefix("\ufeff")
    except (ValueError, UnicodeError):
        raise DiaryError("csv_encoding") from None
    if "\x00" in text:
        raise DiaryError("csv_encoding")
    return text, hashlib.sha256(raw).hexdigest()


def read_rows(text, delimiter):
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    records = []
    try:
        for index, cells in enumerate(reader, 1):
            if index > MAX_ROWS + 50 or len(cells) > MAX_COLUMNS or any(len(cell) > MAX_CELL + 1 for cell in cells):
                raise DiaryError("csv_limits")
            if any(cell.strip() for cell in cells):
                records.append((index, [cell.strip() for cell in cells]))
    except csv.Error:
        raise DiaryError("csv_malformed") from None
    return records


def inspect_csv(text, delimiter=None, header=None, data_start=None, preset="generic", mapper=suggested_mapping):
    candidates = []
    for option in (delimiter,) if delimiter else DELIMITERS:
        try:
            rows = read_rows(text, option)
        except DiaryError:
            if delimiter:
                raise
            continue
        for line, cells in rows[:25] if header is None else rows:
            if header is not None and line != header:
                continue
            mapping = mapper(cells)
            similarity = sum(len(other) == len(cells) for _, other in rows[:25])
            score = (int("start" in mapping), len(mapping), int(len(cells) > 1), similarity, -line)
            candidates.append((score, option, line, cells, mapping, rows))
    if not candidates:
        raise DiaryError("csv_header")
    _, delimiter, header, headers, mapping, rows = max(candidates, key=lambda match: match[0])
    data_start = data_start if data_start is not None else header + 1
    if data_start <= header:
        raise DiaryError("csv_data_start")
    data = [(line, cells) for line, cells in rows if line >= data_start]
    if len(data) > MAX_ROWS:
        raise DiaryError("csv_limits")
    fmt = "iso"
    migraine_export = False
    if mapper is suggested_mapping and tuple(headers) in (diary_csv.HEADERS, diary_csv.LEGACY_HEADERS):
        preset = diary_csv.PRESET
        mapping = diary_csv.mapping(headers)
    elif preset == diary_csv.PRESET:
        raise DiaryError("csv_open_headers")
    elif mapper is suggested_mapping:
        keys = set(map(header_key, headers))
        dutch = {"begonnen", "duur"} <= keys
        english = "duration" in mapping and bool(keys & {"started", "attackstart", "attacktype", "attacktypes"})
        # The index and offset headers distinguish the app export from generic spreadsheets.
        offset_columns = "start_offset" in mapping and "end_offset" in mapping
        migraine_export = "#" in keys and offset_columns and (dutch or english)
        if migraine_export or (preset == "migraine_buddy" and (dutch or english)):
            preset = "migraine_buddy"
            fmt = "dmy_dash_short" if dutch else "mdy_slash"
            mapping = migraine_mapping(headers, mapping)
        elif preset == "migraine_buddy":
            preset = "generic"
    return {
        "delimiter": delimiter, "header": header, "data_start": data_start, "headers": headers,
        "signature": fingerprint(headers), "mapping": mapping, "date_format": fmt, "preset": preset,
        "migraine_export": migraine_export,
        "sample": [{"row": line, "cells": [cell[:160] for cell in cells]} for line, cells in data[:5]],
    }, data


def utc_offset(offset):
    if re.fullmatch(r"[+-]?[0-9]{1,4}", offset):
        minutes = int(offset)
    elif re.fullmatch(r"[+-][0-9]{2}:[0-5][0-9]", offset):
        minutes = (int(offset[1:3]) * 60 + int(offset[4:])) * (-1 if offset[0] == "-" else 1)
    else:
        raise DiaryError("csv_invalid_offset")
    if abs(minutes) > 14 * 60:
        raise DiaryError("csv_invalid_offset")
    return timezone(timedelta(minutes=minutes))


def timestamp(raw, clock, offset, rules, zone):
    if not raw:
        raise DiaryError("csv_missing_start")
    value = f"{raw} {clock}" if clock else raw
    fmt = DATE_FORMATS[rules["date_format"]]
    try:
        if fmt:
            value = datetime.strptime(value, fmt).isoformat()
        else:
            value = value.replace(" ", "T", 1)
        if offset:
            if "T" not in value:
                raise ValueError
            parsed = datetime.fromisoformat(value)
            tz = utc_offset(offset)
            if parsed.tzinfo is not None and parsed.utcoffset() != tz.utcoffset(None):
                raise DiaryError("csv_offset_conflict")
            if parsed.tzinfo is None:
                value = parsed.replace(tzinfo=tz).isoformat()
        elif rules["dst"] != "reject" and re.fullmatch(r".*T[0-9:.]+", value):
            parsed = datetime.fromisoformat(value)
            candidate = parsed.replace(tzinfo=zone, fold=int(rules["dst"] == "later"))
            if candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != parsed:
                raise DiaryError("ambiguous_local_time")
            value = candidate.isoformat()
        return instant(value, zone)
    except (ValueError, OverflowError):
        raise DiaryError("invalid_time") from None


def decimal(raw, separator):
    pattern = r"[+-]?(?:[0-9]+(?:SEP[0-9]+)?|SEP[0-9]+)".replace("SEP", re.escape(separator))
    if len(raw) > 24 or not re.fullmatch(pattern, raw):
        raise ValueError
    return Decimal(raw.replace(separator, "."))


def duration_seconds(raw, rules):
    unit = rules["duration_unit"]
    try:
        if len(raw) > 140:
            raise ValueError
        if unit == "hours_minutes":
            match = re.fullmatch(
                r"(?:(\d{1,5})\s*h\s*)?(?:(\d{1,7})\s*m)?"
                r"(?:\s*[-–,]?\s*(?:\(|\[)?\s*(?:(?:started and ended|started|ended) (?:while asleep|asleep|during sleep)|"
                r"(?:begonnen en geëindigd|begonnen|geëindigd) (?:tijdens (?:de )?slaap|in slaap|in de slaap))\s*(?:\)|\])?)*",
                raw, re.IGNORECASE,
            )
            if not match or not any(match.groups()):
                raise ValueError
            h, m = (int(value or 0) for value in match.groups())
            result = 3600 * h + 60 * m
        elif unit == "hh:mm":
            if not re.fullmatch(r"[0-9]{1,5}:[0-5][0-9]", raw):
                raise ValueError
            h, m = map(int, raw.split(":"))
            result = 3600 * h + 60 * m
        else:
            result = float(decimal(raw, rules["decimal"])) * (3600 if unit == "hours" else 60)
        if not 0 <= result <= 366 * 86400:
            raise ValueError
        return result
    except (ValueError, InvalidOperation):
        raise DiaryError("csv_invalid_duration") from None


def normalize(cells, mapping, rules, zone, now):
    def value(key):
        index = mapping.get(key)
        if index is None:
            return ""
        raw = cells[index]
        if rules["preset"] == diary_csv.PRESET and key in DETAILS:
            raw = diary_csv.restore_text(raw)
        return "" if raw.casefold() in rules["missing"] else raw

    if value("timezone"):
        zone = local_zone(value("timezone"))
    start = timestamp(value("start"), value("start_time"), value("start_offset"), rules, zone)
    end_value = value("end")
    end_offset = value("end_offset")
    raw_duration = value("duration")
    if not end_value and (value("end_time") or (end_offset and not raw_duration)):
        raise DiaryError("csv_incomplete_end")
    end = timestamp(end_value, value("end_time"), value("end_offset"), rules, zone) if end_value else None
    if raw_duration:
        seconds = duration_seconds(raw_duration, rules)
        implied_end = (start.astimezone(timezone.utc) + timedelta(seconds=seconds))
        if end is not None and abs(end.timestamp() - implied_end.timestamp()) > .001:
            raise DiaryError("csv_duration_conflict")
        if end is None:
            inferred_zone = zone if start.astimezone(zone).utcoffset() == start.utcoffset() else start.tzinfo
            end = implied_end.astimezone(utc_offset(end_offset) if end_offset else inferred_zone)
    pain = None
    if value("pain"):
        try:
            raw = value("pain")
            if rules["preset"] == diary_csv.PRESET and re.fullmatch(r"[0-9.]{1,20}e[+-][0-9]{1,3}", raw):
                score = Decimal(raw)
            else:
                score = decimal(raw, rules["decimal"])
            if not 0 <= score <= rules["pain_scale"]:
                raise ValueError
            pain = float(score * 10 / rules["pain_scale"])
        except (ValueError, InvalidOperation):
            raise DiaryError("invalid_pain") from None
    details = {}
    for field in DETAILS:
        indices = mapping.get(field)
        raw = value(field) if not isinstance(indices, list) else ""
        if field in TAG_FIELDS and (rules["tag_separator"] or isinstance(indices, list)):
            source = [cells[i] for i in indices] if isinstance(indices, list) else [raw]
            if isinstance(indices, list) and rules["preset"] == diary_csv.PRESET:
                source = [diary_csv.restore_text(item) for item in source]
            separator = rules["tag_separator"]
            labels = [part.strip() for text in source for part in (text.split(separator) if separator else [text])]
            raw = ", ".join(dict.fromkeys(label for label in labels if label and label.casefold() not in rules["missing"]))
        if field == "category":
            raw = rules.get("category_aliases", {}).get(raw.casefold(), raw)
        if len(raw) > (4000 if field == "notes" else 300):
            raise DiaryError("csv_field_length")
        details[field] = raw
    payload = {"start": start.isoformat(), "status": "closed" if end else "unknown", "pain": pain, **details}
    has_intakes = rules["preset"] == diary_csv.PRESET and "medication_events" in mapping
    if has_intakes:
        try:
            payload["medication_events"] = json.loads(value("medication_events") or "[]")
        except (ValueError, RecursionError):
            raise DiaryError("invalid_medication_event") from None
    if end is not None:
        payload["end"] = end.isoformat()
    result = episode(payload, zone, now)
    if has_intakes:
        result.setdefault("medication_events", [])
    raw_id = value("record_id")
    if len(raw_id) > 300:
        raise DiaryError("csv_field_length")
    return result, raw_id
