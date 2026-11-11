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
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "src"))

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
    session = {"conn": conn, "clock": clock, "convo": convo}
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

    thread_id = payload.get("thread_id")
    message = payload.get("message")
    if not thread_id or not message:
        return {
            "error": "Provide 'thread_id' and 'message'. Try {\"action\": \"help\"} first to see valid thread IDs.",
            "session_id": session_id,
            "clock_ts": clock.now_ts(),
        }

    reply = convo.handle_driver_message(thread_id, message)
    return {
        "reply": reply,
        "thread_id": thread_id,
        "session_id": session_id,
        "clock_ts": clock.now_ts(),
    }


if __name__ == "__main__":
    app.run()
