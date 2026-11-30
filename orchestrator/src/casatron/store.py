"""SQLite persistence: UI overrides, suspensions, last known mode, AC timers.

Everything here must survive restarts (spec invariant 5). All writes commit
immediately; safe to call from any thread.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS overrides (
  unit_id TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL,
  PRIMARY KEY (unit_id, key)
);
CREATE TABLE IF NOT EXISTS suspensions (
  unit_id TEXT PRIMARY KEY, until_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS last_modes (
  unit_id TEXT PRIMARY KEY, mode TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS last_active_modes (
  unit_id TEXT PRIMARY KEY, mode TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desired_state (
  unit_id TEXT NOT NULL, field TEXT NOT NULL, value_json TEXT NOT NULL,
  PRIMARY KEY (unit_id, field)
);
CREATE TABLE IF NOT EXISTS light_runtime (
  group_id TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL,
  PRIMARY KEY (group_id, key)
);
CREATE TABLE IF NOT EXISTS off_timers (
  unit_id TEXT PRIMARY KEY, off_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wake_plans (
  unit_id TEXT PRIMARY KEY, on_at_utc TEXT NOT NULL, off_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS timer_minutes (
  unit_id TEXT NOT NULL, kind TEXT NOT NULL, minutes INTEGER NOT NULL,
  PRIMARY KEY (unit_id, kind)
);
"""

# The AC's two timers, as Store.*_timer_minutes names them.
TIMER_KINDS = ("off", "on")


class Store:
    def __init__(self, path: str | Path):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        with self._lock, self._db:
            self._db.executescript(_SCHEMA)

    def get_overrides(self, unit_id: str) -> dict:
        with self._lock:
            rows = self._db.execute(
                "SELECT key, value_json FROM overrides WHERE unit_id = ?", (unit_id,)
            ).fetchall()
        return {k: json.loads(v) for k, v in rows}

    def set_override(self, unit_id: str, key: str, value) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO overrides (unit_id, key, value_json) VALUES (?, ?, ?) "
                "ON CONFLICT (unit_id, key) DO UPDATE SET value_json = excluded.value_json",
                (unit_id, key, json.dumps(value)),
            )

    def set_overrides(self, unit_id: str, values: dict) -> None:
        """Write every key in `values` in one transaction: all land or none do."""
        rows = [(unit_id, k, json.dumps(v)) for k, v in values.items()]
        with self._lock, self._db:
            self._db.executemany(
                "INSERT INTO overrides (unit_id, key, value_json) VALUES (?, ?, ?) "
                "ON CONFLICT (unit_id, key) DO UPDATE SET value_json = excluded.value_json",
                rows,
            )

    def get_suspension(self, unit_id: str) -> datetime | None:
        with self._lock:
            row = self._db.execute(
                "SELECT until_utc FROM suspensions WHERE unit_id = ?", (unit_id,)
            ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def set_suspension(self, unit_id: str, until: datetime) -> None:
        if until.tzinfo is None:
            raise ValueError("suspension datetime must be timezone-aware")
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO suspensions (unit_id, until_utc) VALUES (?, ?) "
                "ON CONFLICT (unit_id) DO UPDATE SET until_utc = excluded.until_utc",
                (unit_id, until.astimezone(timezone.utc).isoformat()),
            )

    def clear_suspension(self, unit_id: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM suspensions WHERE unit_id = ?", (unit_id,))

    def get_desired(self, unit_id: str) -> dict:
        """The full climate state Casatron last commanded (mode/target_c/fan/swing)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT field, value_json FROM desired_state WHERE unit_id = ?", (unit_id,)
            ).fetchall()
        return {k: json.loads(v) for k, v in rows}

    def set_desired(self, unit_id: str, fields: dict) -> None:
        """Merge `fields` into the unit's desired state (partial updates allowed)."""
        with self._lock, self._db:
            self._db.executemany(
                "INSERT INTO desired_state (unit_id, field, value_json) VALUES (?, ?, ?) "
                "ON CONFLICT (unit_id, field) DO UPDATE SET value_json = excluded.value_json",
                [(unit_id, k, json.dumps(v)) for k, v in fields.items()],
            )

    def get_light_runtime(self, group_id: str) -> dict:
        """Persisted runtime of a light group (mode, manual info, last on/position)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT key, value_json FROM light_runtime WHERE group_id = ?", (group_id,)
            ).fetchall()
        return {k: json.loads(v) for k, v in rows}

    def set_light_runtime(self, group_id: str, fields: dict) -> None:
        """Merge `fields` into the group's runtime (partial updates allowed)."""
        with self._lock, self._db:
            self._db.executemany(
                "INSERT INTO light_runtime (group_id, key, value_json) VALUES (?, ?, ?) "
                "ON CONFLICT (group_id, key) DO UPDATE SET value_json = excluded.value_json",
                [(group_id, k, json.dumps(v)) for k, v in fields.items()],
            )

    def get_last_mode(self, unit_id: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT mode FROM last_modes WHERE unit_id = ?", (unit_id,)
            ).fetchone()
        return row[0] if row else None

    def set_last_mode(self, unit_id: str, mode: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO last_modes (unit_id, mode) VALUES (?, ?) "
                "ON CONFLICT (unit_id) DO UPDATE SET mode = excluded.mode",
                (unit_id, mode),
            )

    def get_last_active_mode(self, unit_id: str) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT mode FROM last_active_modes WHERE unit_id = ?", (unit_id,)
            ).fetchone()
        return row[0] if row else None

    def set_last_active_mode(self, unit_id: str, mode: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO last_active_modes (unit_id, mode) VALUES (?, ?) "
                "ON CONFLICT (unit_id) DO UPDATE SET mode = excluded.mode",
                (unit_id, mode),
            )

    def get_off_timer(self, unit_id: str) -> datetime | None:
        with self._lock:
            row = self._db.execute(
                "SELECT off_at_utc FROM off_timers WHERE unit_id = ?", (unit_id,)
            ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def set_off_timer(self, unit_id: str, off_at: datetime) -> None:
        if off_at.tzinfo is None:
            raise ValueError("off timer datetime must be timezone-aware")
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO off_timers (unit_id, off_at_utc) VALUES (?, ?) "
                "ON CONFLICT (unit_id) DO UPDATE SET off_at_utc = excluded.off_at_utc",
                (unit_id, off_at.astimezone(timezone.utc).isoformat()),
            )

    def clear_off_timer(self, unit_id: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM off_timers WHERE unit_id = ?", (unit_id,))

    def get_wake_plan(self, unit_id: str) -> tuple[datetime, datetime] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT on_at_utc, off_at_utc FROM wake_plans WHERE unit_id = ?", (unit_id,)
            ).fetchone()
        return (datetime.fromisoformat(row[0]), datetime.fromisoformat(row[1])) if row else None

    def set_wake_plan(self, unit_id: str, on_at: datetime, off_at: datetime) -> None:
        if on_at.tzinfo is None or off_at.tzinfo is None:
            raise ValueError("wake plan datetimes must be timezone-aware")
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO wake_plans (unit_id, on_at_utc, off_at_utc) VALUES (?, ?, ?) "
                "ON CONFLICT (unit_id) DO UPDATE SET on_at_utc = excluded.on_at_utc, "
                "off_at_utc = excluded.off_at_utc",
                (unit_id, on_at.astimezone(timezone.utc).isoformat(),
                 off_at.astimezone(timezone.utc).isoformat()),
            )

    def clear_wake_plan(self, unit_id: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM wake_plans WHERE unit_id = ?", (unit_id,))

    def get_timer_minutes(self, unit_id: str, kind: str) -> int | None:
        """The duration a timer was last armed with ("off" or "on")."""
        with self._lock:
            row = self._db.execute(
                "SELECT minutes FROM timer_minutes WHERE unit_id = ? AND kind = ?",
                (unit_id, kind),
            ).fetchone()
        return row[0] if row else None

    def set_timer_minutes(self, unit_id: str, kind: str, minutes: int) -> None:
        if kind not in TIMER_KINDS:
            raise ValueError(f"timer kind must be one of {TIMER_KINDS}, got {kind!r}")
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO timer_minutes (unit_id, kind, minutes) VALUES (?, ?, ?) "
                "ON CONFLICT (unit_id, kind) DO UPDATE SET minutes = excluded.minutes",
                (unit_id, kind, int(minutes)),
            )

    def clear_timer_minutes(self, unit_id: str, kind: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "DELETE FROM timer_minutes WHERE unit_id = ? AND kind = ?", (unit_id, kind)
            )

    def close(self) -> None:
        self._db.close()
