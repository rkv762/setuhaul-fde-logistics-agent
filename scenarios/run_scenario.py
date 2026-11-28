"""Deliverable #4: a scripted scenario run through the ladder of situations.

Driver messages are in Hindi/Hinglish, since that's how SetuHaul's actual
drivers write (see the language note in conversation.py and nlu.py) --
English-only driver messages would not be a realistic demonstration of
this system. Narrator notes (the bracketed lines) stay in English, since
they're commentary for whoever is reviewing the run, not part of the
driver/agent dialogue.

Reuses the seeded threads/drivers/shipments the data package references for
each level, so every step can be checked against the source data. Always
starts from a fresh copy of the snapshot database so the run is repeatable.

Run with:  python -m scenarios.run_scenario
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from setuhaul import db as db_mod          # noqa: E402
from setuhaul import scheduler_tool        # noqa: E402
from setuhaul.clock import SimClock        # noqa: E402
from setuhaul.conversation import Conversation  # noqa: E402

SOURCE_DB = ROOT / "data" / "setuhaul_freight_operations.db"
RUN_DB = ROOT / "data" / "scenario_run.db"
TRANSCRIPT_PATH = ROOT / "scenarios" / "transcript_output.md"


class Transcript:
    def __init__(self):
        self.lines: list[str] = []

    def heading(self, text: str) -> None:
        print(f"\n=== {text} ===")
        self.lines.append(f"\n## {text}\n")

    def say(self, who: str, text: str) -> None:
        print(f"{who}: {text}")
        self.lines.append(f"**{who}:** {text}\n")

    def note(self, text: str) -> None:
        print(f"    [{text}]")
        self.lines.append(f"> {text}\n")

    def save(self, path: Path) -> None:
        path.write_text("# SetuHaul scenario run transcript\n" + "\n".join(self.lines), encoding="utf-8")


def main() -> None:
    shutil.copyfile(SOURCE_DB, RUN_DB)
    conn = db_mod.connect(RUN_DB)
    clock = SimClock("2026-08-04T09:30:00+05:30")
    convo = Conversation(conn, clock)
    tx = Transcript()

    # ---------------------------------------------------------------
    tx.heading("Level 1 -- ask-only, compare options (THR011 / SHP1017 / DRV001)")
    clock.set("2026-08-04T09:35:00+05:30")
    msg = "1 baje ke baad kaunsa slot mil sakta hai agar main 12:45 tak pahunch jaun?"
    tx.say("Driver (DRV001)", msg)
    reply = convo.handle_driver_message("THR011", msg)
    tx.say("Agent", reply)
    tx.note("Read-only: nothing was booked. The driver only asked to compare options.")

    # ---------------------------------------------------------------
    tx.heading("Level 2 -- the message misses a key fact (THR003 / SHP1013 / DRV013)")
    clock.set("2026-08-04T09:40:00+05:30")
    msg = "Mujhe ek ghanta ki der ho gayi hai."
    tx.say("Driver (DRV013)", msg)
    reply = convo.handle_driver_message("THR003", msg)
    tx.say("Agent", reply)
    tx.note("Ambiguous: 'ek ghanta ki der' (one hour's delay) could mean the new arrival time or the "
            "repair duration. The agent asks before calling any tool, instead of guessing.")
    clock.advance(2)
    msg2 = "Mera naya pahunchne ka time 11 baje hai."
    tx.say("Driver (DRV013)", msg2)
    reply2 = convo.handle_driver_message("THR003", msg2)
    tx.say("Agent", reply2)

    # ---------------------------------------------------------------
    tx.heading("Level 3 -- compatibility narrows the choices to zero (THR005 / SHP1015 / DRV015)")
    clock.set("2026-08-04T15:00:00+05:30")
    msg = "Shaam ko traffic mein phas gaya. 6:30 baje tak pahunch jaunga. Kya reefer aaj raat unload ho sakta hai?"
    tx.say("Driver (DRV015)", msg)
    reply = convo.handle_driver_message("THR005", msg)
    tx.say("Agent", reply)
    tx.note("Only dock D5 is REEFER-compatible, and D5 is under planned maintenance 18:00-22:00. "
            "No feasible slot exists, so the agent escalates instead of inventing one (decision #10).")

    # ---------------------------------------------------------------
    tx.heading("Level 4 -- two delayed trucks chase the same nearby slot "
               "(THR001 / SHP1006 / DRV006  vs  THR002 / SHP1012 / DRV012)")
    clock.set("2026-08-04T11:00:00+05:30")
    msgA1 = "Shahpura ke baad traffic mein phas gaya. 11:20 baje tak pahunch jaunga. Uske baad koi slot hai kya?"
    tx.say("Driver A (DRV006, SHP1006)", msgA1)
    replyA1 = convo.handle_driver_message("THR001", msgA1)
    tx.say("Agent -> A", replyA1)

    clock.advance(1)
    msgB1 = "Tyre thik ho gaya. Main 11:10 baje tak pahunch jaunga. Mujhe warehouse se 1:30 baje tak nikalna hai."
    tx.say("Driver B (DRV012, SHP1012)", msgB1)
    replyB1 = convo.handle_driver_message("THR002", msgB1)
    tx.say("Agent -> B", replyB1)
    tx.note("Both drivers were shown the same earliest open slot. Showing is not reserving -- "
            "neither has it yet (decision #6).")

    clock.advance(1)
    msgA2 = "Thik hai, le lo."
    tx.say("Driver A (DRV006)", msgA2)
    replyA2 = convo.handle_driver_message("THR001", msgA2)
    tx.say("Agent -> A", replyA2)

    clock.advance(1)
    msgB2 = "Thik hai, le lo."
    tx.say("Driver B (DRV012)", msgB2)
    replyB2 = convo.handle_driver_message("THR002", msgB2)
    tx.say("Agent -> B", replyB2)
    tx.note("B's first choice had just been taken by A. The agent re-checked availability at the "
            "moment of commitment (not just at the moment of showing), refused the stale option with a "
            "reason, and immediately offered a refreshed list (decisions #9 and #11). No double booking.")

    # ---------------------------------------------------------------
    tx.heading("Duplicate message retry (THR001 / SHP1006)")
    tx.say("Driver A (DRV006)", msgA1 + "  [resend -- messaging retry]")
    reply_dup = convo.handle_driver_message("THR001", msgA1)
    tx.say("Agent -> A", reply_dup)
    tx.note("Same text as A's own last message: treated as a duplicate, not reprocessed "
            "(mirrors THR001/THR009 in the seed data).")

    # ---------------------------------------------------------------
    tx.heading("Ambiguous shipment -- driver has two active loads (THR010 / DRV004)")
    clock.set("2026-08-04T09:10:00+05:30")
    msg = "Mujhe 45 minute ki der ho jayegi."
    tx.say("Driver (DRV004)", msg)
    reply = convo.handle_driver_message("THR010", msg)
    tx.say("Agent", reply)
    clock.advance(1)
    msg2 = "SHP1004"
    tx.say("Driver (DRV004)", msg2)
    reply2 = convo.handle_driver_message("THR010", msg2)
    tx.say("Agent", reply2)
    tx.note("The agent would not guess which of the driver's two loads the message was about -- "
            "it asked, then resumed once the driver answered.")

    # ---------------------------------------------------------------
    tx.heading("Optional extension -- facility-level scheduling tool (FAC-JAI-01)")
    result = scheduler_tool.propose_schedule(conn, clock, "FAC-JAI-01")
    tx.note(f"Objective: {result['objective']}")
    tx.note(f"As of {result['as_of'][11:16]}: an early truck, a late truck and a truck already "
            f"in progress all share this one facility.")
    for f in result["fixed_jobs"]:
        tx.note(f"  truck IN PROGRESS (fixed, cannot be moved): {f['shipment_id']} -> dock {f['dock']}, "
                f"occupying it until {f['occupied_until'][11:16]}")
    early = [sid for sid, status in result["movable_status"].items() if status.startswith("early")]
    late = [sid for sid, status in result["movable_status"].items() if status.startswith("late")]
    tx.note(f"  early trucks (not yet released): {', '.join(early) if early else 'none'}")
    tx.note(f"  late trucks (already released, ready now): {', '.join(late) if late else 'none'}")
    tx.note(f"Priority-weighted rule -- avg wait {result['priority_rule']['avg_wait_min']} min, "
            f"missed own appointment: {result['priority_rule']['missed_appointments']}")
    for e in result["priority_rule"]["entries"]:
        tx.note(f"  priority rule: {e['shipment_id']} -> dock {e['dock']} "
                f"{e['start'][11:16]}-{e['end'][11:16]} (waited {e['waited_min']} min)")
    tx.note(f"Naive FCFS       -- avg wait {result['naive_fcfs']['avg_wait_min']} min, "
            f"missed own appointment: {result['naive_fcfs']['missed_appointments']}")
    for e in result["naive_fcfs"]["entries"]:
        tx.note(f"  naive FCFS:    {e['shipment_id']} -> dock {e['dock']} "
                f"{e['start'][11:16]}-{e['end'][11:16]} (waited {e['waited_min']} min)")
    tx.note("A simple priority-weighted dispatch rule is used, not a solver, because this facility's "
            "scale does not need one and the rule stays explainable to a non-technical operations lead.")

    conn.close()
    tx.save(TRANSCRIPT_PATH)
    print(f"\nTranscript saved to {TRANSCRIPT_PATH}")


if __name__ == "__main__":
    main()
