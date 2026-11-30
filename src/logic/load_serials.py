"""Serial number of the 3316G module on each load channel, for the reports.

The module cannot report its own serial over the link (probed 2026-10-29), so
it is chosen in Connections from an approved list the Admin keeps
(`serial_list()`); Maintenance may only choose. Resolved on every call — a change applies to
the next run without a restart: Admin setting (database), then `.env`
`LOAD_SERIALS`, then `LOAD-CH<n>`. `LOAD_SERIALS` also sets the channel count.
"""

from __future__ import annotations

import json
import re

from config import LOAD_SERIALS
from drivers.factory import LOAD_SERIAL_LIST_KEY, load_serial_key

#: Longest S/N accepted into the list (printed in the PDF header and the XML).
MAX_SERIAL_LEN = 40


def _stored() -> dict[str, str]:
    """Admin overrides from the database, or {} if it cannot be read (never raises)."""
    try:
        from logic.database_manager import DatabaseManager

        return DatabaseManager().list_instrument_connections()
    except Exception:
        return {}


def env_serial(slot: int) -> str:
    """The `.env` value for a channel (1-based), else `LOAD-CH<n>`."""
    if 1 <= slot <= len(LOAD_SERIALS) and LOAD_SERIALS[slot - 1].strip():
        return LOAD_SERIALS[slot - 1].strip()
    return f"LOAD-CH{slot}"


#: The shipped placeholders (`.env.example` / config default, and the code
#: fallback): not a real module S/N, so they must not pass for one.
_DEFAULT_SERIAL = re.compile(r"^(PRODIGIT|LOAD)-CH\d+$", re.IGNORECASE)


def is_default_serial(serial: str) -> bool:
    """True while a channel still has a placeholder (or no) S/N, e.g. PRODIGIT-CH1."""
    text = str(serial or "").strip()
    return not text or bool(_DEFAULT_SERIAL.match(text))


def channel_count() -> int:
    return max(1, len(LOAD_SERIALS))


def load_serials() -> list[str]:
    """One serial per channel, CH1 first."""
    stored = _stored()
    return [
        stored.get(load_serial_key(slot), "").strip() or env_serial(slot)
        for slot in range(1, channel_count() + 1)
    ]


def serial_for(slot: int) -> str:
    serials = load_serials()
    return serials[slot - 1] if 1 <= slot <= len(serials) else f"LOAD-CH{slot}"


def serial_list(stored: dict[str, str] | None = None) -> list[str]:
    """The approved S/N list that channels are chosen from (Connections).

    A value already assigned to a channel is always included, so a station set
    up before the list existed (or a hand-edited row) never loses its S/N.
    """
    stored = _stored() if stored is None else stored
    try:
        raw = json.loads(stored.get(LOAD_SERIAL_LIST_KEY, "") or "[]")
    except ValueError:
        raw = []
    items = [str(s).strip() for s in raw if str(s).strip()] if isinstance(raw, list) else []
    for slot in range(1, channel_count() + 1):
        assigned = stored.get(load_serial_key(slot), "").strip()
        if assigned:
            items.append(assigned)
    seen: set[str] = set()
    unique = []
    for s in items:
        if s.casefold() not in seen:
            seen.add(s.casefold())
            unique.append(s)
    return unique


def encode_serial_list(items: list[str]) -> str:
    return json.dumps(list(items), ensure_ascii=False)


def serial_problem(text: str, existing: list[str]) -> str:
    """Why `text` cannot be added to the list, or "" if it can."""
    if not text:
        return "Type the serial number first."
    if len(text) > MAX_SERIAL_LEN:
        return f"A serial number can be at most {MAX_SERIAL_LEN} characters."
    if any(not ch.isprintable() for ch in text):
        return "The serial number contains a character that cannot be printed."
    if text.casefold() in {s.casefold() for s in existing}:
        return f"{text} is already in the list."
    return ""
