"""Amazon Bedrock AgentCore entrypoint for the SetuHaul driver-exception demo.

This file is a thin HTTP-invocable wrapper around the same conversation
engine used by scenarios/run_scenario.py -- it does not reimplement any
business logic. Per-session persistence: each AgentCore session gets its
own fresh copy of the supplied snapshot database in /tmp, reused across
turns within that session (so a full multi-turn conversation -- report a
delay, see options, book one -- works end to end), and reset on a cold
start or when the caller passes {"reset": true}. This is a deliberate,
documented scope choice for a demo deployment (see docs/03_client_readout.md):
it is not one shared production database across every caller.

Because the whole seeded dataset is anchored to one day (4 August 2026),
this entrypoint keeps using the same simulated clock as the rest of the
project (see src/setuhaul/clock.py) rather than the real wall clock --
callers can set it explicitly with "clock_ts" or "advance_minutes".

Request payload (JSON):
  {"action": "help"}                                   -- list demo threads
  {"thread_id": "THR011", "message": "..."}             -- send a driver message
  {"thread_id": "THR011", "message": "...", "reset": true}   -- fresh session
  {"thread_id": "THR011", "message": "...", "clock_ts": "2026-08-04T11:00:00+05:30"}
  {"thread_id": "THR011", "message": "...", "advance_minutes": 5}

Coordinator-side actions (same session as the driver conversation they
review -- per-session data, see above, so pass the same "session_id"):
  {"action": "coordinator_queue"}                      -- open escalations,
                                                          held appointments
                                                          awaiting approval,
                                                          and the audit log
  {"action": "approve_appointment", "appointment_id": "APT-..."}
  {"action": "reject_appointment", "appointment_id": "APT-...", "reason": "..."}

Driver authentication -- a driver_id + PIN (demo PIN for every seeded
driver: "1234"), not a password or OTP; see src/setuhaul/tools.py for why.
Required once per session before "message" or "gps_ping" will be accepted
for that driver's threads:
  {"action": "login", "driver_id": "DRV006", "pin": "1234"}

GPS: a reading from the driver's phone, or the truck's own telematics unit
-- two independent sources, see src/setuhaul/tools.py. The first reading
that lands inside the destination facility's radius is treated exactly
like the driver typing "I've arrived" (same wording, same policy):
  {"action": "gps_ping", "thread_id": "THR011", "entity_type": "DRIVER",
   "lat": 26.9130, "lon": 75.7880}
  {"action": "get_gps", "entity_type": "TRUCK", "entity_id": "VEH..."}    -- coordinator read, no auth
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "src"))

from setuhaul import applog                # noqa: E402
from setuhaul import db as db_mod          # noqa: E402
from setuhaul import tools                 # noqa: E402
from setuhaul.clock import SimClock        # noqa: E402
from setuhaul.conversation import Conversation  # noqa: E402

from bedrock_agentcore.runtime import BedrockAgentCoreApp  # noqa: E402

app = BedrockAgentCoreApp()

SNAPSHOT_DB = BASE_DIR / "data" / "setuhaul_freight_operations.db"
DEFAULT_START_TS = "2026-08-04T08:00:00+05:30"

_SESSIONS: dict[str, dict] = {}


def _get_session(session_id: str, reset: bool) -> dict:
    existing = _SESSIONS.get(session_id)
    if existing is not None and not reset:
        return existing
    db_path = f"/tmp/setuhaul_{session_id}.db"
    shutil.copyfile(SNAPSHOT_DB, db_path)
    conn = db_mod.connect(db_path)
    clock = SimClock(DEFAULT_START_TS)
    convo = Conversation(conn, clock)
    session = {"conn": conn, "clock": clock, "convo": convo, "authenticated_drivers": set()}
    _SESSIONS[session_id] = session
    return session


def _list_threads(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT t.thread_id, t.driver_id, t.shipment_id, t.thread_status, t.thread_intent,
               s.customer_name
        FROM chat_threads t
        LEFT JOIN shipments s ON s.shipment_id = t.shipment_id
        ORDER BY t.thread_id
        """
    ).fetchall()
    return [dict(r) for r in rows]


@app.entrypoint
def invoke(payload: dict, context) -> dict:
    """Thin logging wrapper around _invoke_inner: every call that reaches
    this runtime is logged going in (with the pin redacted -- see "login"
    below) and the result is logged going out, as one matching pair of
    structured CloudWatch log lines. This is in addition to, not instead
    of, the framework's own "Invocation completed" line."""
    session_id = getattr(context, "session_id", None) or "default"
    request_for_log = {k: v for k, v in payload.items() if k not in ("pin", "session_id")}
    applog.event("api_request", session_id=session_id, **request_for_log)
    try:
        result = _invoke_inner(payload, context)
    except Exception as exc:  # noqa: BLE001 -- log it either way, then let it propagate
        applog.event("api_response", session_id=session_id, error=f"{type(exc).__name__}: {exc}")
        raise
    response_for_log = result if isinstance(result, dict) else {"result": result}
    response_for_log.setdefault("session_id", session_id)
    applog.event("api_response", **response_for_log)
    return result


def _invoke_inner(payload: dict, context) -> dict:
    session_id = getattr(context, "session_id", None) or "default"
    reset = bool(payload.get("reset"))
    session = _get_session(session_id, reset)
    conn, clock, convo = session["conn"], session["clock"], session["convo"]

    if payload.get("clock_ts"):
        clock.set(payload["clock_ts"])
    if payload.get("advance_minutes"):
        clock.advance(int(payload["advance_minutes"]))

    action = payload.get("action", "message")
    if action in ("help", "list_threads"):
        return {
            "session_id": session_id,
            "clock_ts": clock.now_ts(),
            "threads": _list_threads(conn),
            "note": (
                "SetuHaul driver-exception demo (Hindi/Hinglish/English). "
                "Send {\"thread_id\": \"<one from this list>\", \"message\": \"...\"}. "
                "Add {\"reset\": true} to start this session over from the original snapshot, "
                "or {\"clock_ts\": \"2026-08-04T11:00:00+05:30\"} / {\"advance_minutes\": 5} "
                "to move the simulated clock -- the whole dataset is anchored to 4 Aug 2026."
            ),
        }

    if action == "debug_llm_fallback":
        from setuhaul import llm_fallback  # local import: debug-only path
        text = payload.get("message", "Boss yahan situation thoda tricky hai, main nahi keh sakta kab tak free hounga")
        result = llm_fallback.try_llm_fallback(text, current_hour=clock.now().hour)
        return {"session_id": session_id, "input_text": text, "result": result}

    if action == "coordinator_queue":
        return {
            "session_id": session_id,
            "clock_ts": clock.now_ts(),
            "escalations": tools.list_open_escalations(conn),
            "pending_approvals": tools.list_pending_approvals(conn, clock),
            "audit_log": tools.list_audit_log(conn, limit=50),
        }

    if action == "approve_appointment":
        appointment_id = payload.get("appointment_id")
        if not appointment_id:
            return {"error": "Provide 'appointment_id'.", "session_id": session_id}
        result = tools.approve_held_appointment(conn, clock, appointment_id=appointment_id)
        return {"session_id": session_id, "clock_ts": clock.now_ts(), **result}

    if action == "reject_appointment":
        appointment_id = payload.get("appointment_id")
        if not appointment_id:
            return {"error": "Provide 'appointment_id'.", "session_id": session_id}
        reason = payload.get("reason") or "No reason given."
        result = tools.reject_held_appointment(conn, clock, appointment_id=appointment_id, reason=reason)
        return {"session_id": session_id, "clock_ts": clock.now_ts(), **result}

    if action == "login":
        driver_id = payload.get("driver_id")
        pin = payload.get("pin")
        if not driver_id or not pin:
            return {"error": "Provide 'driver_id' and 'pin'.", "session_id": session_id}
        ok = tools.authenticate_driver(conn, driver_id=driver_id, pin=pin)
        if ok:
            session["authenticated_drivers"].add(driver_id)
        return {"authenticated": ok, "driver_id": driver_id, "session_id": session_id}

    if action == "get_gps":
        entity_type = payload.get("entity_type")
        entity_id = payload.get("entity_id")
        if entity_type not in ("DRIVER", "TRUCK") or not entity_id:
            return {"error": "Provide 'entity_type' ('DRIVER' or 'TRUCK') and 'entity_id'.",
                    "session_id": session_id}
        location = tools.get_latest_gps(conn, entity_type=entity_type, entity_id=entity_id)
        return {"session_id": session_id, "entity_type": entity_type, "entity_id": entity_id,
                "location": location}

    if action == "gps_ping":
        thread_id = payload.get("thread_id")
        entity_type = payload.get("entity_type")
        lat, lon = payload.get("lat"), payload.get("lon")
        if not thread_id or entity_type not in ("DRIVER", "TRUCK") or lat is None or lon is None:
            return {"error": "Provide 'thread_id', 'entity_type' ('DRIVER' or 'TRUCK'), 'lat' and 'lon'.",
                    "session_id": session_id}
        auth_error = _require_driver_auth(conn, session, thread_id)
        if auth_error:
            return {**auth_error, "session_id": session_id}
        reply = convo.handle_gps_ping(thread_id, entity_type=entity_type, lat=float(lat), lon=float(lon))
        return {"reply": reply, "thread_id": thread_id, "session_id": session_id, "clock_ts": clock.now_ts()}

    thread_id = payload.get("thread_id")
    message = payload.get("message")
    if not thread_id or not message:
        return {
            "error": "Provide 'thread_id' and 'message'. Try {\"action\": \"help\"} first to see valid thread IDs.",
            "session_id": session_id,
            "clock_ts": clock.now_ts(),
        }

    auth_error = _require_driver_auth(conn, session, thread_id)
    if auth_error:
        return {**auth_error, "session_id": session_id}

    reply = convo.handle_driver_message(thread_id, message)
    return {
        "reply": reply,
        "thread_id": thread_id,
        "session_id": session_id,
        "clock_ts": clock.now_ts(),
    }


def _require_driver_auth(conn, session: dict, thread_id: str) -> Optional[dict]:
    """Returns an error dict if this thread's driver hasn't logged in to this
    session yet, else None. A thread with no driver on record yet (shouldn't
    happen with the seeded data, but a new thread created some other way)
    is allowed through rather than locking the driver out of their own
    first message."""
    driver_id = tools.get_thread_driver_id(conn, thread_id)
    blocked = bool(driver_id) and driver_id not in session["authenticated_drivers"]
    applog.event("auth_gate", thread_id=thread_id, driver_id=driver_id, blocked=blocked)
    if blocked:
        return {"error": f"Driver {driver_id} must log in first: "
                          '{"action": "login", "driver_id": "...", "pin": "..."}'}
    return None


if __name__ == "__main__":
    app.run()
