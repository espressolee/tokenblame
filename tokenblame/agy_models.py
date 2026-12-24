"""The public model name behind an Antigravity request whose log line names a worker profile or no model.

Antigravity keeps `conversations/<id>.db` beside `brain/<id>/`. Its `steps` row of a request holds the token counts and
an internal model number; its `gen_metadata` rows give, for that number, the display name shown in the app ("Gemini 4
Neon (High)"). A name is used only when the token counts of the log line and the database row are equal and the display
name itself carries family and version. Nothing is looked up in a table of ours, so an unknown profile stays unknown.

Both columns are protobuf without a published schema; only the few field numbers below are read, and any surprise
means "not recorded". No text of the conversation is read out."""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Callable, ContextManager, Optional

FROM_DATABASE, NO_PUBLIC_NAME, NOT_RECORDED = "session_database", "no_public_model_name", "not_recorded"

# `gemini-4-neon-high`, `claude-opus-5-5`, `gpt-6-sol`: family and version. A worker profile has no version.
_PUBLIC_ID = re.compile(r"(?:gemini-\d|claude-(?:[a-z]+-)?\d|gpt-(?:\d|oss-))")
_DISPLAY = re.compile(r"((?:Gemini|Claude)(?: \d+(?:\.\d+)?| [A-Z][a-z]+)+)(?: \((\w+)\))?")
_EFFORTS = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})


def names_public_model(model: Any) -> bool:
    return isinstance(model, str) and bool(_PUBLIC_ID.match(model.lower()))


def model_id_from_display(name: str, vendor_id: str = "") -> Optional[str]:
    """`Gemini 4 Neon (High)` -> `gemini-4-neon-high`. A name without version (`Gemini Neon (High)`) takes it from the
    id recorded beside it when that is the same name with a version (`gemini-4-neon`); else None."""
    m = _DISPLAY.fullmatch(name.strip())
    if m is None:
        return None
    base = m.group(1).lower().replace(" ", "-")
    if base.startswith("claude-"):
        base = base.replace(".", "-")
    if not names_public_model(base):
        if re.sub(r"-\d+(?:\.\d+)?", "", vendor_id, count=1) != base or not names_public_model(vendor_id):
            return None
        base = vendor_id
    effort = (m.group(2) or "").lower()
    return f"{base}-{effort}" if effort in _EFFORTS else base


def _varint(b: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while shift < 70:
        n |= (b[i] & 127) << shift
        i += 1
        if b[i - 1] < 128:
            return n, i
        shift += 7
    raise ValueError("varint too long")


def _fields(b: Any) -> dict[int, Any]:
    """First value of each field of one protobuf message (int or bytes); {} when it is not one."""
    out: dict[int, Any] = {}
    i = 0
    try:
        while i < len(b):
            tag, i = _varint(b, i)
            kind, v = tag & 7, None
            if kind == 0:
                v, i = _varint(b, i)
            elif kind == 2:
                n, i = _varint(b, i)
                v, i = b[i:i + n], i + n
            elif kind in (1, 5):
                i += 8 if kind == 1 else 4
            else:
                return {}
            out.setdefault(tag >> 3, v)
    except (IndexError, TypeError, ValueError):
        return {}
    return out if i == len(b) else {}


class SessionModels:
    """Answers for one conversation database, read once. `open_db` connects to a private copy of it."""

    def __init__(self, open_db: Optional[Callable[[], ContextManager[sqlite3.Connection]]]):
        self.usage: dict[int, tuple[Any, ...]] = {}  # step index -> (model number, input, cache read, output)
        self.names: dict[Any, set[Optional[str]]] = {}  # that tuple, and the number alone -> model ids (None: no name)
        if open_db is None:
            return
        try:
            with open_db() as conn:
                for idx, meta in conn.execute("SELECT idx, metadata FROM steps WHERE metadata IS NOT NULL"):
                    u = _fields(_fields(meta).get(9))
                    if 1 in u:  # protobuf leaves a zero out
                        self.usage[idx] = (u[1], u.get(2, 0), u.get(5, 0), u.get(3, 0))
                for (data,) in conn.execute("SELECT data FROM gen_metadata"):
                    req = _fields(_fields(data).get(1))
                    u, name, vendor_id = _fields(req.get(4)), req.get(21), req.get(19)
                    if 1 in u and isinstance(name, bytes):
                        model = model_id_from_display(name.decode("utf-8", "replace"), vendor_id.decode(
                            "utf-8", "replace") if isinstance(vendor_id, bytes) else "")
                        for key in ((u[1], u.get(2, 0), u.get(5, 0), u.get(3, 0)), u[1]):
                            self.names.setdefault(key, set()).add(model)
        except (sqlite3.Error, OSError):
            self.usage, self.names = {}, {}

    def resolve(self, step: Any, in_t: int, cache_t: int, out_t: int) -> tuple[Optional[str], str]:
        """(model id or None, basis). The request's own record decides. A context compaction has none, so there the
        model number does, but only when every request with that number had one name: numbers get reassigned."""
        row = self.usage.get(step) if isinstance(step, int) else None
        if row is None or row[1:] != (in_t, cache_t, out_t):
            return None, NOT_RECORDED
        ids = self.names.get(row) or self.names.get(row[0])
        if not ids:
            return None, NOT_RECORDED
        model = next(iter(ids)) if len(ids) == 1 else None
        return (model, FROM_DATABASE) if model else (None, NO_PUBLIC_NAME)
