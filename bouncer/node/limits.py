"""Model usage limit detection from structured lane logs and Codex rollouts."""
from __future__ import annotations

import calendar
from datetime import datetime, timedelta
from pathlib import Path
import os
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .launch import json_events, read_tail

_CLOCK = r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?"


def _zone(name):
    name = name.strip() if name else ""
    if not name:
        return None
    if name.lower() in {"pacific", "pacific standard time", "pst", "pdt"}:
        name = "America/Los_Angeles"
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        # Windows Python may lack an IANA database. Pacific follows current US DST rules.
        if name == "America/Los_Angeles":
            return "pacific"
        if name in time.tzname:
            return None
        raise


def _clock_parts(match):
    hour, minute, meridiem = match.groups()[:3]
    hour, minute = int(hour), int(minute or 0)
    if not 1 <= hour <= 12 or not 0 <= minute < 60:
        raise ValueError("invalid clock time")
    return hour % 12 + (12 if meridiem.lower() == "p" else 0), minute


def _pacific_offset(local):
    march = datetime(local.year, 3, 8, 2)
    spring = march + timedelta(days=(6 - march.weekday()) % 7)
    november = datetime(local.year, 11, 1, 1)
    fall = november + timedelta(days=(6 - november.weekday()) % 7)
    return -7 if spring + timedelta(hours=1) <= local < fall else -8


def _next_clock(match, after, name=None):
    try:
        zone = _zone(name)
        hour, minute = _clock_parts(match)
        if zone == "pacific":
            utc = datetime.utcfromtimestamp(after)
            standard = utc - timedelta(hours=8)
            current = utc + timedelta(hours=_pacific_offset(standard))
            candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= current:
                candidate += timedelta(days=1)
            return calendar.timegm((candidate - timedelta(hours=_pacific_offset(candidate))).timetuple())
        current = datetime.fromtimestamp(after, zone)
        candidate = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate.timestamp() <= after:
            candidate += timedelta(days=1)
        return candidate.timestamp()
    except (ValueError, ZoneInfoNotFoundError, OverflowError):
        return None


def parse_claude_limit(message, written_at):
    match = re.search(r"hit your (?:(.+?) )?limit\b", message, re.I)
    if not match:
        return None
    kind = (match[1] or "unknown").strip()
    reset = re.search(r"resets\s+(" + _CLOCK + r")(?:\s*\(([^)]*)\))?", message, re.I)
    text = reset[1].strip() if reset else None
    when = None
    if reset and kind.lower() in {"5-hour", "weekly"}:
        clock = re.fullmatch(_CLOCK, text, re.I)
        when = _next_clock(clock, written_at, reset[5])
    return {"kind": kind, "resets_text": text, "resets_at": when}


def claude_limit(path, exit_code):
    raw, stamp = read_tail(path)
    for event in reversed(list(json_events(raw))):
        if event.get("type") == "result":
            if event.get("is_error") is True or exit_code not in (None, 0):
                return parse_claude_limit(str(event.get("result") or ""), stamp)
            break
    return None


def _codex_when(text, stamp):
    if text.lower().startswith("in "):
        units = ((r"d(?:ay)?s?", 86400), (r"h(?:ou)?r?s?", 3600),
                 (r"m(?:in(?:ute)?s?)?", 60), (r"s(?:ec(?:ond)?s?)?", 1))
        seconds = [int(match[1]) * scale for unit, scale in units
                   if (match := re.search(r"(\d+)\s*" + unit + r"\b", text, re.I))]
        return stamp + sum(seconds) if seconds else None
    match = re.match(r"(?:(\w{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(\d{4})?,?\s*(?:at\s+)?)?(" +
                     _CLOCK + ")", text, re.I)
    if not match:
        return None
    clock = re.fullmatch(_CLOCK, match[4], re.I)
    if not match[1]:
        return _next_clock(clock, stamp)
    try:
        current = datetime.fromtimestamp(stamp)
        month = [m[:3].lower() for m in calendar.month_name].index(match[1][:3].lower())
        hour, minute = _clock_parts(clock)
        day = datetime(int(match[3] or current.year), month, int(match[2]), hour, minute)
        if not match[3] and day <= current:
            day = day.replace(year=day.year + 1)
        return day.timestamp()
    except (ValueError, OverflowError):
        return None


def codex_limit(path):
    raw, stamp = read_tail(path)
    for event in reversed(list(json_events(raw))):
        kind = event.get("type")
        error = event.get("error")
        message = event.get("message") if kind == "error" else (
            error.get("message") if kind == "turn.failed" and isinstance(error, dict) else None)
        if not isinstance(message, str) or not message or message.lower().startswith("reconnecting"):
            continue
        if not re.search(r"usage limit|rate.?limit|usage_limit|try again (at|in)", message, re.I):
            return None
        text = when = None
        if match := re.search(r'"resets_at"\s*:\s*(\d{9,})', message):
            text, when = "epoch " + match[1], int(match[1])
        elif match := re.search(r'"resets_in_seconds"\s*:\s*(\d+)', message):
            text, when = "in " + match[1] + " s", stamp + int(match[1])
        elif match := re.search(r"try again (at|in)\s+(.+?)[.]?\s*$", message, re.I):
            text = match[2].strip()
            when = _codex_when(("in " if match[1].lower() == "in" else "") + text, stamp)
        return {"kind": "codex", "resets_text": text, "resets_at": when}
    return None


def _find_rates(value):
    if isinstance(value, dict):
        if isinstance(value.get("rate_limits"), dict):
            return value["rate_limits"]
        values = value.values()
    elif isinstance(value, list):
        values = value
    else:
        return None
    return next((rates for part in values if (rates := _find_rates(part))), None)


def codex_usage(now, sessions=None, timeout=4):
    if sessions is None:
        sessions = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    end = time.monotonic() + timeout
    files = []
    for directory, _, names in os.walk(sessions):
        if time.monotonic() >= end:
            break
        for name in names:
            if not (name.startswith("rollout-") and name.endswith(".jsonl")):
                continue
            path = Path(directory) / name
            try:
                files.append((path.stat().st_mtime, path))
            except OSError:
                pass
    for _, path in sorted(files, reverse=True)[:8]:
        if time.monotonic() >= end:
            break
        raw, _ = read_tail(path, 512 * 1024)
        for event in reversed(list(json_events(raw))):
            rates = _find_rates(event)
            if not rates:
                continue
            result = {"read_at": now, "resets_at": None}
            blocked = []
            for key in ("primary", "secondary"):
                values = rates.get(key) or {}
                percent = values.get("used_percent")
                reset = values.get("resets_at")
                if isinstance(reset, (int, float)) and reset <= now:
                    percent = 0.0
                if isinstance(percent, (int, float)) and percent >= 100 and isinstance(reset, (int, float)):
                    blocked.append(reset)
                result[key + "_pct"] = percent
                result[key + "_resets_at"] = reset
            expirations = [result[k] for k in ("primary_resets_at", "secondary_resets_at")
                           if isinstance(result[k], (int, float)) and result[k] > now]
            result["resets_at"] = max(blocked or expirations, default=None)
            return result
    return None
