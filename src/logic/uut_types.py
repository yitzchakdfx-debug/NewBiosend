"""The UUT types (product models) a test version and a run can be for.

Until 2026-12-01 the list came only from `.env` `UUT_TYPES`. An Admin can now
add types in Connections; they are stored in the database (a JSON list under
`UUT_TYPES_KEY`). The `.env` types always stay in the list and cannot be
deleted from the program; an added type can be deleted while no test version
uses it. Resolved on every call, so a change applies at once (Batch Setup,
Import .tst) without a restart.
"""

from __future__ import annotations

import json
import re

from config import UUT_TYPES as ENV_UUT_TYPES
from drivers.factory import UUT_TYPES_KEY

#: Longest type accepted (it is printed in the reports and names a folder).
MAX_UUT_TYPE_LEN = 40
#: Letters and digits, then also space . _ - (it becomes a report folder name).
_VALID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")


def _stored() -> dict[str, str]:
    """Admin settings from the database, or {} if it cannot be read (never raises)."""
    try:
        from logic.database_manager import DatabaseManager

        return DatabaseManager().list_instrument_connections()
    except Exception:
        return {}


def env_uut_types() -> list[str]:
    """The `.env` types (fixed in the program)."""
    return [t.strip() for t in ENV_UUT_TYPES if t.strip()] or ["EM-5406-00"]


def added_uut_types(stored: dict[str, str] | None = None) -> list[str]:
    """Types an Admin added in Connections, in the order they were added."""
    stored = _stored() if stored is None else stored
    try:
        raw = json.loads(stored.get(UUT_TYPES_KEY, "") or "[]")
    except ValueError:
        raw = []
    env = {t.casefold() for t in env_uut_types()}
    out: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        text = str(item).strip()
        if text and text.casefold() not in env and text.casefold() not in {o.casefold() for o in out}:
            out.append(text)
    return out


def uut_types(stored: dict[str, str] | None = None) -> list[str]:
    """Every type offered in the program: the `.env` ones first, then the added ones."""
    return env_uut_types() + added_uut_types(stored)


def encode_uut_types(items: list[str]) -> str:
    return json.dumps(list(items), ensure_ascii=False)


def uut_type_problem(text: str, existing: list[str]) -> str:
    """Why `text` cannot be added to the list, or "" if it can."""
    if not text:
        return "Type the UUT type first."
    if len(text) > MAX_UUT_TYPE_LEN:
        return f"A UUT type can be at most {MAX_UUT_TYPE_LEN} characters."
    if not _VALID.match(text):
        return (
            "Use letters, digits, space, dot, underscore or dash, starting with a "
            "letter or a digit (the type also names the report folder)."
        )
    if text.casefold() in {s.casefold() for s in existing}:
        return f"{text} is already in the list."
    return ""
