"""Suspend-until: skip scheduler jobs for a unit until a timestamp passes.

No "resume" action exists: a suspension simply stops being active once
`until` is in the past. Persistence lives in the store (survives restarts).
Manual control from the UI still works while suspended.
"""
from __future__ import annotations

from datetime import datetime

from casatron.store import Store


def active_suspension(store: Store, unit_id: str, now: datetime) -> datetime | None:
    """Return the suspension end time if one is active at `now`, else None."""
    until = store.get_suspension(unit_id)
    if until is not None and until > now:
        return until
    return None


def set_suspension(store: Store, unit_id: str, until: datetime) -> None:
    store.set_suspension(unit_id, until)


def clear_suspension(store: Store, unit_id: str) -> None:
    store.clear_suspension(unit_id)
