"""Proof that a request outside a facility's operating hours, or on a
facility holiday, is reported as closed rather than silently satisfied by
whatever slot comes next -- the gap flagged in instructor review: asking
about a slot at 6 AM returned "haan available hai" with a different (noon)
slot, with no indication that 6 AM itself was never open.

Tested directly against tools.py (pure, deterministic logic -- no NLU or
conversation-state involved), plus one check that find_feasible_slots
itself never returns a slot on a holiday date. The end-to-end chat-level
behaviour (the actual Hinglish reply wording) is demonstrated in
scenarios/run_scenario.py's "Facility hours and holidays" section instead,
since that needs the full Conversation/NLU stack to be meaningful.

Run with:  python -m tests.test_hours_and_holidays
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from setuhaul import db as db_mod   # noqa: E402
from setuhaul import tools          # noqa: E402
from setuhaul.clock import SimClock  # noqa: E402

SOURCE_DB = ROOT / "data" / "setuhaul_freight_operations.db"
TEST_DB = ROOT / "data" / "_hours_holidays_test.db"


def run() -> None:
    shutil.copyfile(SOURCE_DB, TEST_DB)
    conn = db_mod.connect(TEST_DB)
    clock = SimClock("2026-08-04T09:00:00+05:30")

    ggn = conn.execute("SELECT * FROM facilities WHERE facility_id = 'FAC-GGN-01'").fetchone()
    jai = conn.execute("SELECT * FROM facilities WHERE facility_id = 'FAC-JAI-01'").fetchone()
    assert ggn["open_time"] == "07:00" and ggn["close_time"] == "21:00"
    assert jai["open_time"] == "06:00" and jai["close_time"] == "22:00"

    # -- before hours --------------------------------------------------
    closure = tools.facility_closure_at(conn, ggn, "2026-08-04T06:00:00+05:30")
    assert closure is not None and closure.kind == "BEFORE_HOURS" and closure.detail == "07:00"
    print("BEFORE_HOURS: 06:00 at Gurgaon (opens 07:00) correctly flagged closed.  OK")

    # -- after hours ------------------------------------------------------
    closure = tools.facility_closure_at(conn, ggn, "2026-08-04T21:30:00+05:30")
    assert closure is not None and closure.kind == "AFTER_HOURS" and closure.detail == "21:00"
    print("AFTER_HOURS: 21:30 at Gurgaon (closes 21:00) correctly flagged closed.  OK")

    # -- comfortably inside hours: no closure at all -----------------------
    closure = tools.facility_closure_at(conn, ggn, "2026-08-04T12:00:00+05:30")
    assert closure is None
    closure = tools.facility_closure_at(conn, jai, "2026-08-04T06:00:00+05:30")
    assert closure is None, "Jaipur opens at 06:00 -- 06:00 itself must NOT be flagged closed."
    print("Within hours: no false positives (including the exact open_time minute).  OK")

    # -- holiday overrides hours entirely, even at a normally-open hour -----
    conn.execute(
        "INSERT OR IGNORE INTO facility_holidays (facility_id, holiday_date, reason) "
        "VALUES ('FAC-JAI-01', '2026-08-15', 'Independence Day (national holiday)')"
    )
    conn.commit()
    closure = tools.facility_closure_at(conn, jai, "2026-08-15T09:00:00+05:30")
    assert closure is not None and closure.kind == "HOLIDAY"
    assert closure.detail == "Independence Day (national holiday)"
    print("HOLIDAY: 09:00 on a seeded holiday date correctly flagged closed, "
          "even though 09:00 is normally well within hours.  OK")

    # -- next_open_search_ts skips the closed window / the whole holiday ---
    nxt = tools.next_open_search_ts(conn, ggn, "2026-08-04T06:00:00+05:30")
    assert nxt == "2026-08-04T07:00:00+05:30", nxt
    nxt = tools.next_open_search_ts(conn, ggn, "2026-08-04T21:30:00+05:30")
    assert nxt == "2026-08-05T07:00:00+05:30", nxt
    nxt = tools.next_open_search_ts(conn, jai, "2026-08-15T09:00:00+05:30")
    assert nxt == "2026-08-16T06:00:00+05:30", nxt
    print("next_open_search_ts correctly re-anchors past the closed window "
          "and past a whole holiday day.  OK")

    # -- find_feasible_slots itself never returns a slot on a holiday date -
    some_slot = conn.execute(
        "SELECT slot_id FROM appointment_slots WHERE facility_id = 'FAC-JAI-01' LIMIT 1"
    ).fetchone()
    conn.execute(
        "UPDATE appointment_slots SET slot_start_ts = '2026-08-15T09:00:00+05:30', "
        "slot_end_ts = '2026-08-15T10:00:00+05:30' WHERE slot_id = ?",
        (some_slot["slot_id"],),
    )
    conn.commit()
    opts = tools.find_feasible_slots(
        conn, clock, shipment_id="SHP1017", after_ts="2026-08-01T00:00:00+05:30", max_results=50,
    )
    assert all(o.slot_id != some_slot["slot_id"] for o in opts), (
        "A slot moved onto a seeded holiday date must never be offered."
    )
    print("find_feasible_slots excludes a slot that falls on a facility holiday.  OK")

    conn.close()
    TEST_DB.unlink(missing_ok=True)
    for ext in ("-wal", "-shm"):
        Path(str(TEST_DB) + ext).unlink(missing_ok=True)
    print("\nAll facility-hours and holiday checks passed.")


if __name__ == "__main__":
    run()
