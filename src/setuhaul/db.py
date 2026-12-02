"""Connection helper and the small set of additive, app-owned tables.

We never alter the tables SetuHaul supplied (shipments, appointments,
appointment_slots, ...). Those stay the system of record exactly as
delivered, including its two partial-unique-index rules. We only add two
tables of our own, for state the supplied schema has no room for:

- agent_holds: the expiry time of a PENDING_CONFIRMATION appointment that
  exists only because our agent offered it to a driver. The supplied schema
  has no TTL concept; a hold that nobody confirms must still get released.
- agent_audit_log: an append-only trail of every decision the agent made
  (hold, confirm, release, escalate) with the reason, so an escalation can
  hand a human a complete record instead of a guess.
- facility_holidays: full-day closures (national/regional holidays, planned
  maintenance) by facility and date. `facility_rules` already exists in the
  supplied schema for standing operational rules (grace periods, dock
  requirements), but it has no notion of "closed on this specific date" --
  that is calendar data, not a rule, so it gets its own small table rather
  than overloading facility_rules with date-shaped rule_value strings.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import applog

DEFAULT_DB_PATH = Path(__file__).resolve().parents[2] / "data" / "setuhaul_freight_operations.db"


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA busy_timeout = 30000;")
    _ensure_app_tables(conn)
    return conn


def _ensure_app_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_holds (
            appointment_id TEXT PRIMARY KEY
                REFERENCES appointments(appointment_id),
            expires_at TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS agent_audit_log (
            log_id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            thread_id TEXT,
            shipment_id TEXT,
            action TEXT NOT NULL,
            detail TEXT NOT NULL
        );
        """
    )
    # Driver authentication (PIN, hashed -- never stored or logged in plain
    # text) and GPS pings are both additive, app-owned state: the supplied
    # schema has no room for either, same reasoning as the two tables above.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS driver_auth (
            driver_id TEXT PRIMARY KEY REFERENCES drivers(driver_id),
            pin_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS gps_pings (
            ping_id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_type TEXT NOT NULL CHECK (entity_type IN ('DRIVER','TRUCK')),
            entity_id TEXT NOT NULL,
            lat REAL NOT NULL,
            lon REAL NOT NULL,
            recorded_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS ix_gps_pings_entity ON gps_pings(entity_type, entity_id, recorded_at);"
    )
    # A facility's coordinates, for the GPS-proximity ("has the driver
    # actually reached the facility") check -- kept separate from the
    # supplied `facilities` table rather than altering it.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS facility_locations (
            facility_id TEXT PRIMARY KEY REFERENCES facilities(facility_id),
            lat REAL NOT NULL,
            lon REAL NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS facility_holidays (
            facility_id TEXT NOT NULL REFERENCES facilities(facility_id),
            holiday_date TEXT NOT NULL,
            reason TEXT NOT NULL,
            PRIMARY KEY (facility_id, holiday_date)
        );
        """
    )


def audit(conn: sqlite3.Connection, ts: str, action: str, detail: str,
          thread_id: str | None = None, shipment_id: str | None = None) -> None:
    conn.execute(
        "INSERT INTO agent_audit_log (ts, thread_id, shipment_id, action, detail) "
        "VALUES (?, ?, ?, ?, ?)",
        (ts, thread_id, shipment_id, action, detail),
    )
    # Every call site of audit() (hold/confirm/release/escalate/approve/
    # reject) is a state-changing business decision -- the "tool calling"
    # the DB-only agent_audit_log table can't show anyone watching live.
    # Piggybacking here means every existing and future audit() call gets
    # CloudWatch visibility for free, with no new call sites to remember.
    applog.event("tool_call", action=action, detail=detail, thread_id=thread_id,
                 shipment_id=shipment_id, sim_ts=ts)
