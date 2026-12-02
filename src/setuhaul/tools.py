"""Business tools: structured, deterministic reads and writes.

Nothing in this file reads free text and nothing in it is a language model.
It is the "business tools" + "scheduling logic" + "database" layers from the
project brief's table: read shipments, calculate feasibility, hold/confirm/
release capacity, escalate -- all plain code against the SQLite system of
record. The conversation layer (conversation.py) is the only caller that
ever sees driver text; it calls these functions with already-structured
arguments.

Concurrency: a hold is a real row in `appointments` with status
PENDING_CONFIRMATION, written inside a BEGIN IMMEDIATE transaction. The
database's own partial unique index (ux_active_appointment_per_slot) is the
single source of truth for "only one active booking per slot" -- we do not
re-implement that rule in Python, we just handle the IntegrityError it
raises when a second writer loses the race.
"""

from __future__ import annotations

import hashlib
import math
import sqlite3
import uuid
from dataclasses import dataclass, field
from typing import Optional

from . import applog
from .clock import SimClock
from .db import audit

HOLD_TTL_MINUTES = 15
PRIORITY_WEIGHT = {"CRITICAL": 4, "HIGH": 3, "NORMAL": 2, "LOW": 1}
GPS_PROXIMITY_THRESHOLD_KM = 2.0

ACTIVE_SHIPMENT_STATUSES = (
    "PLANNED", "ASSIGNED", "IN_TRANSIT", "AT_GATE", "WAITING", "IN_DOCK",
)
ACTIVE_APPOINTMENT_STATUSES = ("PENDING_CONFIRMATION", "CONFIRMED", "IN_PROGRESS")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10].upper()}"


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------

def find_driver_active_shipments(conn: sqlite3.Connection, driver_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        f"""
        SELECT shipment_id, destination_facility_id, current_status,
               customer_name, priority_code, original_eta_ts
        FROM shipments
        WHERE driver_id = ?
          AND current_status IN ({','.join('?' * len(ACTIVE_SHIPMENT_STATUSES))})
        ORDER BY original_eta_ts
        """,
        (driver_id, *ACTIVE_SHIPMENT_STATUSES),
    ).fetchall()


def get_shipment_snapshot(conn: sqlite3.Connection, shipment_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT * FROM v_inbound_operational_state WHERE shipment_id = ?",
        (shipment_id,),
    ).fetchone()
    if row is None:
        return None
    shipment = conn.execute(
        "SELECT * FROM shipments WHERE shipment_id = ?", (shipment_id,)
    ).fetchone()
    facility = conn.execute(
        "SELECT * FROM facilities WHERE facility_id = ?",
        (shipment["destination_facility_id"],),
    ).fetchone()
    return {**dict(row), "shipment": dict(shipment), "facility": dict(facility)}


def get_facility_rule(conn: sqlite3.Connection, facility_id: str, rule_type: str) -> Optional[str]:
    row = conn.execute(
        "SELECT rule_value FROM facility_rules "
        "WHERE facility_id = ? AND rule_type = ? AND active_flag = 1",
        (facility_id, rule_type),
    ).fetchone()
    return row["rule_value"] if row else None


# --------------------------------------------------------------------------
# ETA
# --------------------------------------------------------------------------

def record_eta_update(
    conn: sqlite3.Connection, clock: SimClock, *, shipment_id: str, declared_eta_ts: str,
    source_type: str, confidence_code: str, delay_reason_code: Optional[str],
    reported_by_driver_id: Optional[str], note: str,
) -> str:
    eta_id = new_id("ETA")
    applog.event("tool_call", action="RECORD_ETA_UPDATE", shipment_id=shipment_id,
                 declared_eta_ts=declared_eta_ts, source_type=source_type,
                 confidence_code=confidence_code, delay_reason_code=delay_reason_code,
                 reported_by_driver_id=reported_by_driver_id)
    conn.execute("BEGIN IMMEDIATE;")
    try:
        conn.execute(
            """
            INSERT INTO eta_updates (eta_update_id, shipment_id, source_type,
                reported_by_driver_id, declared_eta_ts, confidence_code,
                delay_reason_code, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (eta_id, shipment_id, source_type, reported_by_driver_id, declared_eta_ts,
             confidence_code, delay_reason_code, note, clock.now_ts()),
        )
        conn.execute(
            "UPDATE shipments SET latest_eta_ts = ?, updated_at = ? WHERE shipment_id = ?",
            (declared_eta_ts, clock.now_ts(), shipment_id),
        )
        conn.commit()
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    return eta_id


# --------------------------------------------------------------------------
# Feasibility (the "scheduling logic" layer)
# --------------------------------------------------------------------------

@dataclass
class SlotOption:
    slot_id: str
    dock_code: str
    dock_type: str
    slot_start_ts: str
    slot_end_ts: str
    requires_manual_approval: bool = False
    reason_if_flagged: str = ""


def _dock_compatible(required_dock_type: str, temp_required: bool, load_weight_kg: int,
                      dock_type: str, supports_refrigerated: int, max_weight_kg: int) -> bool:
    if load_weight_kg > max_weight_kg:
        return False
    if temp_required and not supports_refrigerated:
        return False
    if required_dock_type == "ANY":
        return True
    return required_dock_type == dock_type


@dataclass
class FacilityClosure:
    """Why a facility is not accepting trucks at a given moment -- a
    holiday (whole day) or outside its daily open_time/close_time window.
    Returned by facility_closure_at so the conversation layer can say so
    plainly, instead of silently searching forward and offering a
    different time as if the one asked about were available."""
    kind: str  # "HOLIDAY" | "BEFORE_HOURS" | "AFTER_HOURS"
    detail: str  # holiday reason, or the open_time/close_time "HH:MM" string


def get_facility_holiday(conn: sqlite3.Connection, facility_id: str, date_str: str) -> Optional[str]:
    """date_str: 'YYYY-MM-DD'. Returns the holiday's reason, or None if the
    facility is operating that day."""
    row = conn.execute(
        "SELECT reason FROM facility_holidays WHERE facility_id = ? AND holiday_date = ?",
        (facility_id, date_str),
    ).fetchone()
    return row["reason"] if row else None


def facility_closure_at(conn: sqlite3.Connection, facility: sqlite3.Row, ts: str) -> Optional[FacilityClosure]:
    """facility: a row from `facilities` (as returned in
    get_shipment_snapshot()["facility"]). ts: a full timestamp
    'YYYY-MM-DDTHH:MM:SS+05:30'. Checked in this order: a full-day holiday
    first (it overrides the daily hours entirely), then the daily window."""
    date_str, hhmm = ts[:10], ts[11:16]
    holiday_reason = get_facility_holiday(conn, facility["facility_id"], date_str)
    if holiday_reason:
        return FacilityClosure("HOLIDAY", holiday_reason)
    if hhmm < facility["open_time"]:
        return FacilityClosure("BEFORE_HOURS", facility["open_time"])
    if hhmm >= facility["close_time"]:
        return FacilityClosure("AFTER_HOURS", facility["close_time"])
    return None


def next_open_search_ts(conn: sqlite3.Connection, facility: sqlite3.Row, ts: str) -> str:
    """The earliest timestamp at or after `ts` when the facility is
    actually open -- today's open_time if `ts` was only too early, else the
    next non-holiday day's open_time. Used to re-anchor a slot search after
    facility_closure_at found the originally-requested time closed, so the
    driver is offered a real next option rather than nothing."""
    from datetime import datetime, timedelta
    date_str, hhmm = ts[:10], ts[11:16]
    d = datetime.strptime(date_str, "%Y-%m-%d").date()
    if hhmm >= facility["close_time"]:
        d += timedelta(days=1)
    for _ in range(14):  # bounded: a facility closed 14 days straight is a data error, not a loop bug
        ds = d.isoformat()
        if not get_facility_holiday(conn, facility["facility_id"], ds):
            return f"{ds}T{facility['open_time']}:00+05:30"
        d += timedelta(days=1)
    return f"{date_str}T{facility['open_time']}:00+05:30"


def find_feasible_slots(
    conn: sqlite3.Connection, clock: SimClock, *, shipment_id: str, after_ts: str,
    latest_acceptable_ts: Optional[str] = None, max_results: int = 3,
) -> list[SlotOption]:
    """Read-only. Showing an option here reserves nothing (see decision #6)."""
    applog.event("tool_call", action="FIND_FEASIBLE_SLOTS", shipment_id=shipment_id,
                 after_ts=after_ts, latest_acceptable_ts=latest_acceptable_ts)
    expire_stale_holds(conn, clock)

    shipment = conn.execute(
        "SELECT * FROM shipments WHERE shipment_id = ?", (shipment_id,)
    ).fetchone()
    if shipment is None:
        return []
    facility = conn.execute(
        "SELECT * FROM facilities WHERE facility_id = ?",
        (shipment["destination_facility_id"],),
    ).fetchone()

    last_new_start = get_facility_rule(conn, facility["facility_id"], "LAST_NEW_START_TIME")

    rows = conn.execute(
        """
        SELECT * FROM v_slot_availability
        WHERE facility_id = ?
          AND availability_status = 'AVAILABLE'
          AND slot_start_ts >= ?
          AND substr(slot_start_ts, 1, 10) NOT IN (
              SELECT holiday_date FROM facility_holidays WHERE facility_id = ?
          )
        ORDER BY slot_start_ts, dock_code
        """,
        (shipment["destination_facility_id"], after_ts, shipment["destination_facility_id"]),
    ).fetchall()

    options: list[SlotOption] = []
    for r in rows:
        if not _dock_compatible(
            shipment["required_dock_type"], bool(shipment["temperature_control_required"]),
            shipment["load_weight_kg"], r["dock_type"], r["supports_refrigerated"],
            r["max_vehicle_weight_kg"],
        ):
            continue
        if latest_acceptable_ts and r["slot_start_ts"] > latest_acceptable_ts:
            continue
        # Defensive: every seeded slot already falls inside open_time/close_time,
        # but a slot starting before open_time should never be offered either.
        if r["slot_start_ts"][11:16] < facility["open_time"]:
            continue
        # The job must plausibly finish before the facility closes.
        close_dt = SimClock.parse(r["slot_start_ts"][:10] + "T" + facility["close_time"] + ":00+05:30")
        slot_start_dt = SimClock.parse(r["slot_start_ts"])
        from datetime import timedelta
        if slot_start_dt + timedelta(minutes=shipment["expected_unload_min"]) > close_dt:
            continue

        requires_approval = False
        reason = ""
        if last_new_start:
            start_hhmm = r["slot_start_ts"][11:16]
            if start_hhmm >= last_new_start:
                requires_approval = True
                # Driver-facing text is Hinglish (see conversation.py); this
                # reason string is shown to the driver as-is, so it is too.
                reason = f"Yeh facility ke {last_new_start} baje ke baad naya start na karne wale rule ke baad shuru hota hai."

        options.append(SlotOption(
            slot_id=r["slot_id"], dock_code=r["dock_code"], dock_type=r["dock_type"],
            slot_start_ts=r["slot_start_ts"], slot_end_ts=r["slot_end_ts"],
            requires_manual_approval=requires_approval, reason_if_flagged=reason,
        ))
        if len(options) >= max_results:
            break
    applog.event("tool_call", action="FIND_FEASIBLE_SLOTS_RESULT", shipment_id=shipment_id,
                 result_count=len(options),
                 slot_ids=[o.slot_id for o in options])
    return options


def recheck_slot_available(conn: sqlite3.Connection, clock: SimClock, slot_id: str) -> bool:
    expire_stale_holds(conn, clock)
    row = conn.execute(
        "SELECT availability_status FROM v_slot_availability WHERE slot_id = ?",
        (slot_id,),
    ).fetchone()
    return row is not None and row["availability_status"] == "AVAILABLE"


# --------------------------------------------------------------------------
# Commitment: hold / confirm / release (the "capacity layer")
# --------------------------------------------------------------------------

@dataclass
class HoldResult:
    ok: bool
    appointment_id: Optional[str] = None
    reason: Optional[str] = None


def hold_slot(
    conn: sqlite3.Connection, clock: SimClock, *, shipment_id: str, slot_id: str,
    booking_source: str, thread_id: Optional[str] = None,
) -> HoldResult:
    """Write a PENDING_CONFIRMATION appointment. Atomic: either this writer
    gets the slot or it gets a clean, reportable failure -- never a silent
    double allocation. Any prior active appointment for this shipment is
    superseded (cancelled, linked via replaced_appointment_id) in the same
    transaction, so a shipment never ends up holding two active slots.
    """
    expire_stale_holds(conn, clock)
    appointment_id = new_id("APT")
    now = clock.now_ts()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        prior = conn.execute(
            f"""
            SELECT appointment_id FROM appointments
            WHERE shipment_id = ? AND is_current = 1
              AND appointment_status IN ({','.join('?' * len(ACTIVE_APPOINTMENT_STATUSES))})
            """,
            (shipment_id, *ACTIVE_APPOINTMENT_STATUSES),
        ).fetchone()
        if prior:
            conn.execute(
                "UPDATE appointments SET appointment_status = 'CANCELLED', is_current = 0, "
                "cancelled_at = ?, cancellation_reason = 'SUPERSEDED_BY_NEW_HOLD', updated_at = ? "
                "WHERE appointment_id = ?",
                (now, now, prior["appointment_id"]),
            )

        conn.execute(
            """
            INSERT INTO appointments (appointment_id, shipment_id, slot_id, appointment_status,
                booking_source, is_current, booked_at, replaced_appointment_id, updated_at)
            VALUES (?, ?, ?, 'PENDING_CONFIRMATION', ?, 1, ?, ?, ?)
            """,
            (appointment_id, shipment_id, slot_id, booking_source, now,
             prior["appointment_id"] if prior else None, now),
        )
        expires_at = clock.format(clock.now() + __import__("datetime").timedelta(minutes=HOLD_TTL_MINUTES))
        conn.execute(
            "INSERT INTO agent_holds (appointment_id, expires_at, created_at) VALUES (?, ?, ?)",
            (appointment_id, expires_at, now),
        )
        audit(conn, now, "HOLD", f"slot={slot_id} source={booking_source}", thread_id, shipment_id)
        conn.commit()
        return HoldResult(ok=True, appointment_id=appointment_id)
    except sqlite3.IntegrityError:
        conn.execute("ROLLBACK;")
        return HoldResult(ok=False, reason="SLOT_TAKEN")


def confirm_appointment(conn: sqlite3.Connection, clock: SimClock, *, appointment_id: str,
                         thread_id: Optional[str] = None) -> None:
    now = clock.now_ts()
    conn.execute("BEGIN IMMEDIATE;")
    try:
        conn.execute(
            "UPDATE appointments SET appointment_status = 'CONFIRMED', confirmed_at = ?, "
            "warehouse_confirmation_ref = ?, updated_at = ? WHERE appointment_id = ?",
            (now, new_id("WHC"), now, appointment_id),
        )
        conn.execute("DELETE FROM agent_holds WHERE appointment_id = ?", (appointment_id,))
        row = conn.execute(
            "SELECT shipment_id FROM appointments WHERE appointment_id = ?", (appointment_id,)
        ).fetchone()
        om_id = new_id("OM")
        conn.execute(
            """
            INSERT INTO operational_messages (operational_message_id, shipment_id, appointment_id,
                channel, sender_address, recipient_address, subject, message_body, sent_at,
                delivery_status)
            VALUES (?, ?, ?, 'INTERNAL', 'dispatch-agent@setuhaul.internal',
                    'warehouse-planner@setuhaul.internal', 'Slot confirmed',
                    'Appointment ' || ? || ' confirmed.', ?, 'DELIVERED')
            """,
            (om_id, row["shipment_id"], appointment_id, appointment_id, now),
        )
        audit(conn, now, "CONFIRM", f"appointment={appointment_id}", thread_id, row["shipment_id"])
        conn.commit()
    except Exception:
        conn.execute("ROLLBACK;")
        raise


def release_appointment(conn: sqlite3.Connection, clock: SimClock, *, appointment_id: str,
                         reason: str, thread_id: Optional[str] = None) -> None:
    now = clock.now_ts()
    conn.execute("BEGIN IMMEDIATE;")
    try:
        row = conn.execute(
            "SELECT shipment_id FROM appointments WHERE appointment_id = ?", (appointment_id,)
        ).fetchone()
        conn.execute(
            "UPDATE appointments SET appointment_status = 'CANCELLED', is_current = 0, "
            "cancelled_at = ?, cancellation_reason = ?, updated_at = ? WHERE appointment_id = ?",
            (now, reason, now, appointment_id),
        )
        conn.execute("DELETE FROM agent_holds WHERE appointment_id = ?", (appointment_id,))
        audit(conn, now, "RELEASE", f"appointment={appointment_id} reason={reason}",
              thread_id, row["shipment_id"] if row else None)
        conn.commit()
    except Exception:
        conn.execute("ROLLBACK;")
        raise


def expire_stale_holds(conn: sqlite3.Connection, clock: SimClock) -> list[str]:
    now = clock.now_ts()
    stale = conn.execute(
        "SELECT appointment_id FROM agent_holds WHERE expires_at < ?", (now,)
    ).fetchall()
    expired = []
    for row in stale:
        release_appointment(conn, clock, appointment_id=row["appointment_id"], reason="HOLD_EXPIRED")
        expired.append(row["appointment_id"])
    return expired


# --------------------------------------------------------------------------
# Priority policy (used both to rank suggestions and, in the scheduler
# tool, to decide dispatch order -- never to decide who "wins" a slot;
# the unique index always decides that).
# --------------------------------------------------------------------------

def priority_rank_key(priority_code: str, requested_at: str) -> tuple:
    return (-PRIORITY_WEIGHT.get(priority_code, 0), requested_at)


# --------------------------------------------------------------------------
# Escalation (hand-off to a human; decisions #10 and #12)
# --------------------------------------------------------------------------

@dataclass
class HandoffRecord:
    exception_id: str
    shipment_id: Optional[str]
    driver_id: str
    thread_id: str
    trigger: str
    summary: str
    recommended_action: str


def escalate(
    conn: sqlite3.Connection, clock: SimClock, *, thread_id: str, driver_id: str,
    shipment_id: Optional[str], trigger: str, summary: str, recommended_action: str,
) -> HandoffRecord:
    now = clock.now_ts()
    exception_id = new_id("EXC")
    conn.execute("BEGIN IMMEDIATE;")
    try:
        conn.execute(
            """
            INSERT INTO driver_exceptions (exception_id, shipment_id, driver_id, thread_id,
                exception_type, reported_at, severity_code, exception_status, description)
            VALUES (?, ?, ?, ?, 'UNKNOWN', ?, 'HIGH', 'ESCALATED', ?)
            """,
            (exception_id, shipment_id, driver_id, thread_id, now, summary),
        )
        conn.execute(
            "UPDATE chat_threads SET thread_status = 'ESCALATED' WHERE thread_id = ?",
            (thread_id,),
        )
        om_id = new_id("OM")
        conn.execute(
            """
            INSERT INTO operational_messages (operational_message_id, shipment_id, appointment_id,
                channel, sender_address, recipient_address, subject, message_body, sent_at,
                delivery_status)
            VALUES (?, ?, NULL, 'INTERNAL', 'dispatch-agent@setuhaul.internal',
                    'ops-coordinator@setuhaul.internal', ?, ?, ?, 'SENT')
            """,
            (om_id, shipment_id or "UNKNOWN", f"Escalation: {trigger}",
             f"{summary}\nRecommended action: {recommended_action}", now),
        )
        audit(conn, now, "ESCALATE", f"trigger={trigger} summary={summary}", thread_id, shipment_id)
        conn.commit()
    except Exception:
        conn.execute("ROLLBACK;")
        raise
    return HandoffRecord(
        exception_id=exception_id, shipment_id=shipment_id, driver_id=driver_id,
        thread_id=thread_id, trigger=trigger, summary=summary,
        recommended_action=recommended_action,
    )


# --------------------------------------------------------------------------
# Coordinator queue (reads for the human side of "a person approves or
# takes over" -- the boundary the brief draws; see Boundaries table).
# --------------------------------------------------------------------------

def list_open_escalations(conn: sqlite3.Connection, limit: int = 200) -> list[dict]:
    # Unlike agent_audit_log, this table's live result set is bounded by how
    # many escalations are *currently open*, not by total historical volume
    # -- resolving one removes it. That naturally caps this at real demo
    # scale, but a hard limit is still cheap insurance against one facility's
    # bad day (or many facilities at once, in a real deployment) returning
    # an unbounded page to the coordinator console.
    rows = conn.execute(
        """
        SELECT e.exception_id, e.thread_id, e.driver_id, e.shipment_id, e.reported_at,
               e.severity_code, e.description, s.customer_name, s.priority_code
        FROM driver_exceptions e
        LEFT JOIN shipments s ON s.shipment_id = e.shipment_id
        WHERE e.exception_status = 'ESCALATED'
        ORDER BY e.reported_at DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def list_pending_approvals(conn: sqlite3.Connection, clock: SimClock, limit: int = 200) -> list[dict]:
    """Appointments our own conversation layer held but did not auto-confirm,
    because the slot needs a human sign-off (e.g. the facility's last-new-
    start rule). Anything here is a live hold, not yet a commitment. Same
    bounded-by-"currently pending" reasoning as list_open_escalations, with
    the same defensive limit."""
    expire_stale_holds(conn, clock)
    rows = conn.execute(
        """
        SELECT a.appointment_id, a.shipment_id, a.booked_at, h.expires_at,
               sl.slot_start_ts, sl.slot_end_ts, d.dock_code, d.dock_type,
               s.customer_name, s.priority_code, s.driver_id
        FROM appointments a
        JOIN appointment_slots sl ON sl.slot_id = a.slot_id
        JOIN docks d ON d.dock_id = sl.dock_id
        JOIN shipments s ON s.shipment_id = a.shipment_id
        LEFT JOIN agent_holds h ON h.appointment_id = a.appointment_id
        WHERE a.appointment_status = 'PENDING_CONFIRMATION' AND a.booking_source = 'DRIVER_CHAT'
        ORDER BY a.booked_at
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def list_audit_log(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    rows = conn.execute(
        "SELECT log_id, ts, thread_id, shipment_id, action, detail FROM agent_audit_log "
        "ORDER BY log_id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------
# Coordinator actions: the only two writes a human, not the agent, may make
# on a held appointment. Both resolve the escalation that asked for them.
# --------------------------------------------------------------------------

def approve_held_appointment(conn: sqlite3.Connection, clock: SimClock, *, appointment_id: str) -> dict:
    row = conn.execute(
        "SELECT shipment_id FROM appointments WHERE appointment_id = ?", (appointment_id,)
    ).fetchone()
    if row is None:
        return {"ok": False, "reason": "APPOINTMENT_NOT_FOUND"}
    confirm_appointment(conn, clock, appointment_id=appointment_id)
    conn.execute(
        "UPDATE driver_exceptions SET exception_status = 'RESOLVED' "
        "WHERE shipment_id = ? AND exception_status = 'ESCALATED'",
        (row["shipment_id"],),
    )
    audit(conn, clock.now_ts(), "COORDINATOR_APPROVE", f"appointment={appointment_id}",
          None, row["shipment_id"])
    return {"ok": True}


def reject_held_appointment(conn: sqlite3.Connection, clock: SimClock, *, appointment_id: str,
                             reason: str) -> dict:
    row = conn.execute(
        "SELECT shipment_id FROM appointments WHERE appointment_id = ?", (appointment_id,)
    ).fetchone()
    if row is None:
        return {"ok": False, "reason": "APPOINTMENT_NOT_FOUND"}
    release_appointment(conn, clock, appointment_id=appointment_id,
                         reason=f"REJECTED_BY_COORDINATOR: {reason}")
    conn.execute(
        "UPDATE driver_exceptions SET exception_status = 'RESOLVED' "
        "WHERE shipment_id = ? AND exception_status = 'ESCALATED'",
        (row["shipment_id"],),
    )
    audit(conn, clock.now_ts(), "COORDINATOR_REJECT", f"appointment={appointment_id} reason={reason}",
          None, row["shipment_id"])
    return {"ok": True}


# --------------------------------------------------------------------------
# Driver authentication: a PIN tied to the driver's existing driver_id, not
# a password or OTP -- this matches a low-literacy, phone-first driver base
# (the same reasoning as the Hindi/Hinglish NLU) better than an email/
# password flow would. Only the SHA-256 hash is ever stored or logged; the
# PIN itself never touches the database or agent_audit_log.
# --------------------------------------------------------------------------

def _hash_pin(pin: str) -> str:
    return hashlib.sha256(pin.encode("utf-8")).hexdigest()


def set_driver_pin(conn: sqlite3.Connection, clock: SimClock, *, driver_id: str, pin: str) -> None:
    conn.execute(
        "INSERT INTO driver_auth (driver_id, pin_hash, created_at) VALUES (?, ?, ?) "
        "ON CONFLICT(driver_id) DO UPDATE SET pin_hash = excluded.pin_hash",
        (driver_id, _hash_pin(pin), clock.now_ts()),
    )


def authenticate_driver(conn: sqlite3.Connection, *, driver_id: str, pin: str) -> bool:
    # Never log the PIN or its hash -- only the outcome and who attempted it.
    row = conn.execute(
        "SELECT pin_hash FROM driver_auth WHERE driver_id = ?", (driver_id,)
    ).fetchone()
    if row is None:
        applog.event("auth_login", driver_id=driver_id, authenticated=False, reason="unknown_driver_id")
        return False
    ok = row["pin_hash"] == _hash_pin(pin)
    applog.event("auth_login", driver_id=driver_id, authenticated=ok,
                 reason=None if ok else "wrong_pin")
    return ok


def get_thread_driver_id(conn: sqlite3.Connection, thread_id: str) -> Optional[str]:
    row = conn.execute(
        "SELECT driver_id FROM chat_threads WHERE thread_id = ?", (thread_id,)
    ).fetchone()
    return row["driver_id"] if row else None


# --------------------------------------------------------------------------
# GPS: a ping is just a timestamped (lat, lon) reading against one of two
# independent sources -- the driver's own phone, or the truck's telematics
# unit -- stored exactly as received, never corrected or guessed. Proximity
# is plain haversine distance against the facility's known coordinates; no
# model is involved, same as every other decision in this file.
# --------------------------------------------------------------------------

def record_gps_ping(conn: sqlite3.Connection, clock: SimClock, *, entity_type: str,
                     entity_id: str, lat: float, lon: float) -> None:
    if entity_type not in ("DRIVER", "TRUCK"):
        raise ValueError(f"entity_type must be 'DRIVER' or 'TRUCK', got {entity_type!r}")
    conn.execute(
        "INSERT INTO gps_pings (entity_type, entity_id, lat, lon, recorded_at) VALUES (?, ?, ?, ?, ?)",
        (entity_type, entity_id, lat, lon, clock.now_ts()),
    )


def get_latest_gps(conn: sqlite3.Connection, *, entity_type: str, entity_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT lat, lon, recorded_at FROM gps_pings WHERE entity_type = ? AND entity_id = ? "
        "ORDER BY recorded_at DESC, ping_id DESC LIMIT 1",
        (entity_type, entity_id),
    ).fetchone()
    return dict(row) if row else None


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_radius_km = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * earth_radius_km * math.asin(math.sqrt(a))


def get_facility_location(conn: sqlite3.Connection, facility_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT lat, lon FROM facility_locations WHERE facility_id = ?", (facility_id,)
    ).fetchone()
    return dict(row) if row else None


def is_near_facility(conn: sqlite3.Connection, *, facility_id: str, lat: float, lon: float,
                      threshold_km: float = GPS_PROXIMITY_THRESHOLD_KM) -> bool:
    loc = get_facility_location(conn, facility_id)
    if loc is None:
        return False
    return _haversine_km(lat, lon, loc["lat"], loc["lon"]) <= threshold_km
