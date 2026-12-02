"""The conversation layer: one multi-turn state machine per driver thread.

This is the orchestrator the brief calls the "AI agent": it reads free text
(via nlu.py), asks clarifying questions, calls the business tools in
tools.py, and keeps context across turns. It never invents availability,
never decides priority, and never writes a booking except by calling
tools.hold_slot, which is the only place that touches the database's
concurrency guarantee.

Per-thread "memory" here (which options were just offered, what we are
waiting to hear back about) is intentionally NOT stored in the SQLite
system of record -- it is operational, short-lived conversational state,
not a business fact. Business facts (ETA updates, holds, confirmations,
escalations) are written to the database as they happen, through tools.py.

Language: SetuHaul drivers mostly write in Hindi or Hinglish, not formal
English (see nlu.py), so every driver-facing reply here is in Hinglish
too -- a driver should never have to read English to find out whether
their truck got a dock. Internal records (the summary and recommended
action on an escalation, audit-log entries) stay in English, because
those are read by operations coordinators and developers, not drivers.
This split is a deliberate, cheap design choice, not a limitation: it
needs no translation layer, since the only place language is generated
for a driver is these fixed templates.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

from . import applog, llm_fallback, tools
from .clock import SimClock
from .nlu import ParsedMessage, parse_driver_message


@dataclass
class ThreadState:
    thread_id: str
    driver_id: str
    shipment_id: Optional[str] = None
    awaiting: Optional[str] = None  # None | 'SHIPMENT_CHOICE' | 'DELAY_MEANING'
    offered_options: list = field(default_factory=list)  # list[tools.SlotOption]
    pending_delay_minutes: Optional[int] = None
    last_message_text: Optional[str] = None
    latest_acceptable_hhmm: Optional[str] = None
    gps_arrival_notified: bool = False


class Conversation:
    def __init__(self, conn: sqlite3.Connection, clock: SimClock):
        self.conn = conn
        self.clock = clock
        self.threads: dict[str, ThreadState] = {}

    # -- plumbing ----------------------------------------------------

    def _state(self, thread_id: str) -> ThreadState:
        row = self.conn.execute(
            "SELECT driver_id, shipment_id FROM chat_threads WHERE thread_id = ?",
            (thread_id,),
        ).fetchone()
        if thread_id not in self.threads:
            self.threads[thread_id] = ThreadState(
                thread_id=thread_id, driver_id=row["driver_id"], shipment_id=row["shipment_id"],
            )
        return self.threads[thread_id]

    def _log_message(self, thread_id: str, sender_type: str, text: str, *,
                      is_duplicate: bool = False, requires_review: bool = False) -> None:
        self.conn.execute(
            """
            INSERT INTO chat_messages (chat_message_id, thread_id, sender_type, message_text,
                message_ts, is_duplicate, requires_human_review)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (tools.new_id("MSG"), thread_id, sender_type, text, self.clock.now_ts(),
             int(is_duplicate), int(requires_review)),
        )
        applog.event("chat_message", thread_id=thread_id, sender_type=sender_type, text=text,
                     is_duplicate=is_duplicate, requires_review=requires_review, sim_ts=self.clock.now_ts())

    def _is_duplicate(self, thread_id: str, text: str) -> bool:
        """A retry, not a stale coincidence: same text, same thread, within
        a few minutes of simulated time. A seeded message from hours earlier
        that happens to read the same must never trip this."""
        row = self.conn.execute(
            "SELECT message_text, message_ts FROM chat_messages "
            "WHERE thread_id = ? AND sender_type = 'DRIVER' ORDER BY message_ts DESC LIMIT 1",
            (thread_id,),
        ).fetchone()
        if row is None or row["message_text"].strip() != text.strip():
            return False
        gap = (self.clock.now() - SimClock.parse(row["message_ts"])).total_seconds()
        return 0 <= gap <= 5 * 60

    def _today(self) -> str:
        return self.clock.now_ts()[:10]

    def _hhmm_to_ts(self, hhmm: str) -> str:
        return f"{self._today()}T{hhmm}:00+05:30"

    # -- main entry point ---------------------------------------------

    def handle_driver_message(self, thread_id: str, text: str) -> str:
        state = self._state(thread_id)

        if self._is_duplicate(thread_id, text):
            self._log_message(thread_id, "DRIVER", text, is_duplicate=True)
            reply = "Mil gaya -- yeh wahi message lag raha hai jo aapne abhi bheja tha. Main pehle se isi par kaam kar raha hoon."
            self._log_message(thread_id, "AGENT", reply)
            return reply

        self._log_message(thread_id, "DRIVER", text)
        state.last_message_text = text

        if state.awaiting == "SHIPMENT_CHOICE":
            match = re.search(r"\bSHP\d{3,}\b", text, re.IGNORECASE)
            if match:
                chosen_id = match.group(0).upper()
                active = tools.find_driver_active_shipments(self.conn, state.driver_id)
                if any(r["shipment_id"] == chosen_id for r in active):
                    state.shipment_id = chosen_id
                    state.awaiting = None
                    self.conn.execute(
                        "UPDATE chat_threads SET shipment_id = ? WHERE thread_id = ?",
                        (chosen_id, state.thread_id),
                    )
                    reply = f"Thik hai, {chosen_id}. Bataiye kab tak pahunchoge, ya kya check karna hai."
                    self._log_message(thread_id, "AGENT", reply)
                    return reply
            reply = "Samajh nahi aaya kaunsa shipment hai -- shipment ID bhej dijiye, jaise SHP1004."
            self._log_message(thread_id, "AGENT", reply)
            return reply

        parsed = parse_driver_message(text, current_hour=self.clock.now().hour)
        parsed_fields = {k: v for k, v in vars(parsed).items() if k != "raw_text" and v not in (None, False)}
        applog.event("nlu_parse", thread_id=thread_id, text=text, source="rule_based",
                     matched=bool(parsed_fields), fields=parsed_fields)

        return self._route_parsed_message(state, parsed, text, thread_id)

    def _route_parsed_message(self, state: ThreadState, parsed: ParsedMessage, text: str,
                               thread_id: str) -> str:
        """The other side of nlu.py's return value: everything from here on
        reads the ParsedMessage handed back by parse_driver_message and
        decides which business tool (tools.py), the LLM fallback
        (llm_fallback.py), or which reply template to invoke next. nlu.py
        itself never makes these calls -- this is the single place that
        does, right after receiving the parser's output."""
        if state.shipment_id is None:
            reply = self._resolve_shipment(state, parsed)
            if reply:
                self._log_message(thread_id, "AGENT", reply)
                return reply

        if state.awaiting == "DELAY_MEANING":
            return self._handle_delay_meaning_answer(state, parsed, text)

        # "haan"/"theek hai"/"nahi" are extremely common Hindi filler words
        # that show up inside ordinary sentences with no connection to an
        # offered slot ("nahi pahunch paya, 30 min aur lagega", "haan main
        # pahunch gaya hoon"). If the same message also carries a stronger,
        # more specific signal, that signal is what the driver actually
        # meant -- treating the filler word as confirm/decline here would
        # silently swallow a new delay report or arrival announcement, or
        # worse, auto-book the default option nobody asked for.
        has_stronger_signal = (parsed.reports_delay or parsed.is_arrival_announcement
                                or parsed.is_status_check or parsed.wants_options_only
                                or parsed.selection_time_hhmm or parsed.reason_code is not None)

        if parsed.wants_decline and state.offered_options and not has_stronger_signal:
            state.offered_options = []
            reply = "Koi baat nahi -- bataiye kitni der ho rahi hai ya kaunsa time chahiye, main phir se dekh leta hoon."
            self._log_message(thread_id, "AGENT", reply)
            return reply

        # Naming a specific option -- "pehla wala", "Dock D2" -- is itself
        # enough to act on, the same as an explicit "book it"/"confirm":
        # every offered option is listed with its ordinal position AND its
        # dock code, so a driver referring back to either one is making a
        # deliberate choice, not something that needs a separate "yes".
        names_an_option = parsed.selection_ordinal is not None or parsed.selection_dock_code is not None
        if (parsed.wants_confirmation or names_an_option) and state.offered_options and not has_stronger_signal:
            return self._handle_selection(state, parsed)

        if parsed.is_status_check and not parsed.reports_delay:
            return self._handle_status_check(state)

        if parsed.is_arrival_announcement and not parsed.reports_delay:
            return self._handle_arrival_announcement(state)

        if parsed.reports_delay:
            return self._handle_delay_report(state, parsed, text)

        if parsed.wants_options_only or parsed.selection_time_hhmm:
            return self._offer_options(state, parsed)

        if parsed.mentions_second_pickup:
            # No tool here plans multi-stop routing -- this was previously
            # detected and then silently discarded, falling through to the
            # generic "didn't understand" message. A coordinator needs to
            # know about it even though this chat can't act on it itself.
            return self._handle_second_pickup_mention(state)

        # The rule-based parser found no usable signal at all. Before asking
        # the driver to repeat themselves, try the one-call LLM fallback
        # (see llm_fallback.py) -- but only once; if it also comes back
        # empty, or fails, fall through to the same plain question as before.
        enriched = self._try_llm_fallback(parsed, text, thread_id)
        if enriched is not None:
            if enriched.is_status_check and not enriched.reports_delay:
                return self._handle_status_check(state)
            if enriched.is_arrival_announcement and not enriched.reports_delay:
                return self._handle_arrival_announcement(state)
            if enriched.reports_delay:
                return self._handle_delay_report(state, enriched, text)
            if enriched.wants_options_only or enriched.selection_time_hhmm:
                return self._offer_options(state, enriched)

        reply = ("Mujhe delay, time, ya slot ke baare mein kuch samajh nahi aaya. "
                 "Thoda bata dijiye aap kab tak pahunchoge, ya kya puchna hai?")
        self._log_message(thread_id, "AGENT", reply)
        return reply

    def handle_gps_ping(self, thread_id: str, *, entity_type: str, lat: float, lon: float) -> Optional[str]:
        """A location reading from the driver's phone or the truck's own
        telematics unit (two independent sources, see tools.record_gps_ping)
        -- always recorded, regardless of whether the thread has a resolved
        shipment yet. When it does, and this is the first ping that lands
        inside the destination facility's radius, it is treated exactly
        like the driver typing "I've arrived": same handler, same wording,
        same early-arrival policy -- a GPS ping is just another way of
        saying the same thing, not a separate code path to keep in sync.
        Returns None when there is nothing the driver needs to be told
        (ping recorded, not near the facility yet, or already notified)."""
        state = self._state(thread_id)
        tools.record_gps_ping(self.conn, self.clock, entity_type=entity_type,
                               entity_id=self._gps_entity_id(state, entity_type), lat=lat, lon=lon)
        if state.shipment_id is None or state.gps_arrival_notified:
            return None
        snap = tools.get_shipment_snapshot(self.conn, state.shipment_id)
        facility_id = snap["shipment"]["destination_facility_id"]
        if tools.is_near_facility(self.conn, facility_id=facility_id, lat=lat, lon=lon):
            state.gps_arrival_notified = True
            return self._handle_arrival_announcement(state)
        return None

    def _gps_entity_id(self, state: ThreadState, entity_type: str) -> str:
        if entity_type == "TRUCK" and state.shipment_id:
            snap = tools.get_shipment_snapshot(self.conn, state.shipment_id)
            return snap["shipment"]["vehicle_id"]
        return state.driver_id

    def _try_llm_fallback(self, parsed: ParsedMessage, text: str, thread_id: str) -> Optional[ParsedMessage]:
        # Reached only when the rule-based parser (nlu.py, logged above as
        # "nlu_parse") found no usable signal at all -- see llm_fallback.py
        # for the actual model call this makes.
        applog.event("nlu_parse", thread_id=thread_id, text=text, source="llm_fallback_invoked")
        data = llm_fallback.try_llm_fallback(text, current_hour=self.clock.now().hour)
        if not data:
            applog.event("nlu_parse", thread_id=thread_id, source="llm_fallback", matched=False)
            return None
        merged = ParsedMessage(raw_text=parsed.raw_text)
        for field_name in merged.__dataclass_fields__:
            if field_name in data and data[field_name] is not None:
                setattr(merged, field_name, data[field_name])
        if not any([merged.reports_delay, merged.wants_options_only, merged.wants_confirmation,
                    merged.wants_decline, merged.is_status_check, merged.is_arrival_announcement,
                    merged.selection_time_hhmm]):
            applog.event("nlu_parse", thread_id=thread_id, source="llm_fallback", matched=False,
                         note="model also found nothing usable")
            return None  # the model also found nothing usable -- don't pretend otherwise
        merged_fields = {k: v for k, v in vars(merged).items() if k != "raw_text" and v not in (None, False)}
        applog.event("nlu_parse", thread_id=thread_id, source="llm_fallback", matched=True,
                     fields=merged_fields)
        return merged

    # -- sub-flows ------------------------------------------------------

    def _resolve_shipment(self, state: ThreadState, parsed: ParsedMessage) -> Optional[str]:
        active = tools.find_driver_active_shipments(self.conn, state.driver_id)
        if len(active) == 0:
            return "Abhi aapke naam par koi active shipment nahi mil raha. Main isko coordinator tak pahuncha deta hoon."
        if len(active) == 1:
            state.shipment_id = active[0]["shipment_id"]
            self.conn.execute(
                "UPDATE chat_threads SET shipment_id = ? WHERE thread_id = ?",
                (state.shipment_id, state.thread_id),
            )
            return None
        state.awaiting = "SHIPMENT_CHOICE"
        options = ", ".join(f"{r['shipment_id']} ({r['customer_name']})" for r in active)
        return f"Aapke paas aaj mere paas ek se zyada load hain: {options}. Yeh kis load ke baare mein baat ho rahi hai?"

    def _handle_delay_meaning_answer(self, state: ThreadState, parsed: ParsedMessage, text: str) -> str:
        state.awaiting = None
        answer = parse_driver_message(text, current_hour=self.clock.now().hour)
        if answer.explicit_time_hhmm:
            declared_ts = self._hhmm_to_ts(answer.explicit_time_hhmm)
            reply = self._apply_eta(state, declared_ts, confidence="HIGH", reason_code=None)
        else:
            # Driver confirmed it's a repair/duration figure, not a new arrival time.
            # We still need *an* arrival estimate, so we use it as a delay from the
            # last known ETA, but at lower confidence -- this is a documented
            # limitation (decision register #3): we did not get a clean new ETA.
            minutes = state.pending_delay_minutes
            state.pending_delay_minutes = None
            reply = self._apply_delay(state, minutes, reason_code=None, confidence="LOW")
        return reply

    def _handle_delay_report(self, state: ThreadState, parsed: ParsedMessage, text: str) -> str:
        if parsed.latest_acceptable_hhmm:
            state.latest_acceptable_hhmm = parsed.latest_acceptable_hhmm

        if parsed.explicit_time_hhmm:
            declared_ts = self._hhmm_to_ts(parsed.explicit_time_hhmm)
            return self._apply_eta(state, declared_ts, confidence="HIGH", reason_code=parsed.reason_code)

        if parsed.ambiguous_duration:
            state.awaiting = "DELAY_MEANING"
            state.pending_delay_minutes = parsed.delay_minutes
            reply = (f"{parsed.delay_minutes} minute ka matlab yeh hai ki aap {parsed.delay_minutes} minute "
                     "baad pahunchoge, ya yeh sirf theek karne mein laga time tha? Mujhe aapka sahi pahunchne "
                     "ka time chahiye, marmat ka time nahi.")
            self._log_message(state.thread_id, "AGENT", reply, requires_review=True)
            return reply

        if parsed.delay_minutes is not None:
            return self._apply_delay(state, parsed.delay_minutes, reason_code=parsed.reason_code,
                                      confidence="MEDIUM")

        reply = "Update ke liye dhanyavaad -- mota-mota pahunchne ka time ya kitne minute late hoge, bata dijiye?"
        self._log_message(state.thread_id, "AGENT", reply)
        return reply

    def _apply_delay(self, state: ThreadState, minutes: Optional[int], *,
                      reason_code: Optional[str], confidence: str) -> str:
        if minutes is None:
            return "Time ya kitne minute late -- dono mein se ek bata dijiye, slot check karne ke liye chahiye."
        snap = tools.get_shipment_snapshot(self.conn, state.shipment_id)
        baseline = SimClock.parse(snap["effective_eta_ts"])
        from datetime import timedelta
        new_eta = baseline + timedelta(minutes=minutes)
        declared_ts = SimClock.format(new_eta)
        return self._apply_eta(state, declared_ts, confidence=confidence, reason_code=reason_code)

    def _apply_eta(self, state: ThreadState, declared_ts: str, *, confidence: str,
                    reason_code: Optional[str]) -> str:
        tools.record_eta_update(
            self.conn, self.clock, shipment_id=state.shipment_id, declared_eta_ts=declared_ts,
            source_type="DRIVER_DECLARED", confidence_code=confidence, delay_reason_code=reason_code,
            reported_by_driver_id=state.driver_id, note=state.last_message_text or "",
        )
        return self._offer_options_for_eta(state, declared_ts)

    def _handle_status_check(self, state: ThreadState) -> str:
        snap = tools.get_shipment_snapshot(self.conn, state.shipment_id)
        if snap["shipment"]["current_status"] == "CANCELLED":
            reply = "Yeh shipment aur iska appointment cancel ho chuka hai. Naya plan ke liye apne dispatcher se baat karein."
        elif snap.get("slot_start_ts"):
            reply = (f"Aapki abhi ki booking hai dock {snap['planned_dock_code']} par "
                     f"{snap['slot_start_ts'][11:16]} se {snap['slot_end_ts'][11:16]} baje tak.")
        else:
            reply = "Is shipment ke liye abhi koi active appointment nahi dikh raha."
        self._log_message(state.thread_id, "AGENT", reply)
        return reply

    def _handle_second_pickup_mention(self, state: ThreadState) -> str:
        """Nothing in tools.py plans multi-stop routing, so this can only be
        handed to a human coordinator -- but the driver must still hear back
        that it was heard, not silently dropped into the generic 'I didn't
        understand' message."""
        tools.escalate(
            self.conn, self.clock, thread_id=state.thread_id, driver_id=state.driver_id,
            shipment_id=state.shipment_id, trigger="SECOND_PICKUP_MENTIONED",
            summary="Driver mentioned having another pickup/load; no tool here plans multi-stop routing.",
            recommended_action="A coordinator should follow up on the driver's additional pickup/load directly.",
        )
        reply = ("Note kar liya -- doosre pickup/load ke baare mein maine coordinator ko bata diya hai, "
                 "woh aapse seedha baat karenge. Is appointment ke baare mein kuch aur puchna hai?")
        self._log_message(state.thread_id, "AGENT", reply)
        return reply

    def _handle_arrival_announcement(self, state: ThreadState) -> str:
        """A plain "I've arrived" with no question and no delay. Per the
        brief's own seeded case (SHP1003/THR007): arriving early does not,
        by itself, move a driver up the queue -- so we say that explicitly
        rather than silently treating early arrival as a request for a
        different dock. This must not be worded as "you cannot get an
        earlier slot" though: a driver who explicitly asks for one and picks
        an open option still gets rebooked via the normal _offer_options /
        _handle_selection path, which would directly contradict an absolute
        claim here."""
        snap = tools.get_shipment_snapshot(self.conn, state.shipment_id)
        if not snap.get("slot_start_ts"):
            reply = ("Thik hai, note kar liya. Abhi aapke paas koi confirmed appointment nahi hai -- "
                     "bataiye, kya main available slots check karu?")
        else:
            from datetime import timedelta
            slot_start = SimClock.parse(snap["slot_start_ts"])
            if self.clock.now() < slot_start - timedelta(minutes=15):
                reply = (f"Haan, thoda wait karna hoga -- note kar liya ki aap pahunch gaye hain, "
                         f"lekin aapka slot dock {snap['planned_dock_code']} par "
                         f"{snap['slot_start_ts'][11:16]} baje hai, abhi usse pehle hai. "
                         "Jaldi pahunchne se apne aap dock jaldi nahi milta -- agar koi pehle ka "
                         "khula slot ho to pooch sakte hain, warna apni booking ke hisaab se bulaya jayega.")
            else:
                reply = (f"Thik hai, note kar liya. Aapka dock {snap['planned_dock_code']} hai, "
                         f"{snap['slot_start_ts'][11:16]} se {snap['slot_end_ts'][11:16]} baje tak. "
                         "Gate par wait kijiye, bulaya jayega.")
        self._log_message(state.thread_id, "AGENT", reply)
        return reply

    def _offer_options(self, state: ThreadState, parsed: ParsedMessage) -> str:
        snap = tools.get_shipment_snapshot(self.conn, state.shipment_id)
        after_ts = snap["effective_eta_ts"]
        if parsed.selection_time_hhmm:
            candidate = self._hhmm_to_ts(parsed.selection_time_hhmm)
            if candidate > after_ts:
                after_ts = candidate
        if parsed.latest_acceptable_hhmm:
            state.latest_acceptable_hhmm = parsed.latest_acceptable_hhmm
        return self._offer_options_for_eta(state, after_ts)

    def _offer_options_for_eta(self, state: ThreadState, after_ts: str) -> str:
        # Check the facility's own hours/holiday calendar BEFORE searching for
        # a slot. Without this, a time outside operating hours (or a holiday)
        # silently falls through to the next open slot and the reply says
        # "haan available hai" against a time the driver never asked for --
        # the driver should be told plainly that the dock is closed at the
        # time they asked about, with the real next option offered alongside.
        snap = tools.get_shipment_snapshot(self.conn, state.shipment_id)
        facility = snap["facility"]
        closure = tools.facility_closure_at(self.conn, facility, after_ts)
        closed_lead = ""
        if closure:
            closed_lead = self._closure_lead(facility, closure, after_ts) + " "
            after_ts = tools.next_open_search_ts(self.conn, facility, after_ts)

        latest = self._hhmm_to_ts(state.latest_acceptable_hhmm) if state.latest_acceptable_hhmm else None
        opts = tools.find_feasible_slots(
            self.conn, self.clock, shipment_id=state.shipment_id, after_ts=after_ts,
            latest_acceptable_ts=latest,
        )
        state.offered_options = opts
        if not opts:
            record = tools.escalate(
                self.conn, self.clock, thread_id=state.thread_id, driver_id=state.driver_id,
                shipment_id=state.shipment_id, trigger="NO_FEASIBLE_SLOT",
                summary=f"No compatible, open slot found at or after {after_ts}.",
                recommended_action="A coordinator must manually source capacity or renegotiate the window.",
            )
            reply = (closed_lead +
                     f"Koi slot nahi mil raha -- {after_ts[11:16]} baje ke baad har compatible dock ya toh "
                     f"book hai, band hai, ya working hours ke bahar hai. Maine yeh operations ko bata diya hai "
                     f"(case {record.exception_id}); woh aapse seedha baat karenge.")
            self._log_message(state.thread_id, "AGENT", reply)
            return reply

        lines = []
        for i, o in enumerate(opts, start=1):
            flag = " (manager approval chahiye)" if o.requires_manual_approval else ""
            lines.append(f"{i}) Dock {o.dock_code} ({o.dock_type.title()}) -- "
                          f"{o.slot_start_ts[11:16]} se {o.slot_end_ts[11:16]} tak{flag}")
        lead = ("Agla available slot (abhi book nahi hua -- agar inme se book karna chahte hain "
                "to bataiye kaunsa, main hold kar dunga):\n" if closed_lead else
                "Haan, available hai (abhi book nahi hua -- agar inme se book karna chahte hain "
                "to bataiye kaunsa, main hold kar dunga):\n")
        reply = closed_lead + lead + "\n".join(lines)
        self._log_message(state.thread_id, "AGENT", reply)
        return reply

    def _closure_lead(self, facility: dict, closure: "tools.FacilityClosure", requested_ts: str) -> str:
        requested_hhmm = requested_ts[11:16]
        name = facility["facility_name"]
        if closure.kind == "HOLIDAY":
            return f"Nahi, aaj {name} band hai -- {closure.detail}. Koi slot available nahi hai aaj ke liye."
        if closure.kind == "BEFORE_HOURS":
            return (f"Nahi, {name} subah {closure.detail} baje khulta hai -- "
                    f"{requested_hhmm} baje dock band hai, koi slot available nahi.")
        return (f"Nahi, {name} raat {closure.detail} baje band ho jata hai -- "
                f"{requested_hhmm} baje dock band hai, koi slot available nahi.")

    def _handle_selection(self, state: ThreadState, parsed: ParsedMessage) -> str:
        chosen = None

        if parsed.selection_dock_code:
            matches = [o for o in state.offered_options
                       if o.dock_code.upper() == parsed.selection_dock_code]
            if len(matches) == 1:
                chosen = matches[0]
            else:
                # Zero matches ("Dock D5" when D5 was never offered) and
                # more than one (the same dock offered at two different
                # times) both need the driver to say which one, rather than
                # silently booking a dock or time they didn't ask for.
                offered = ", ".join(f"{o.dock_code} ({o.slot_start_ts[11:16]})"
                                     for o in state.offered_options)
                if matches:
                    reply = (f"Dock {parsed.selection_dock_code} do alag time par offer kiya tha -- "
                             f"bataiye kaunsa time: {offered}.")
                else:
                    reply = (f"Dock {parsed.selection_dock_code} abhi offer nahi kiya tha -- "
                             f"maine yeh bheje the: {offered}.")
                self._log_message(state.thread_id, "AGENT", reply)
                return reply

        elif parsed.selection_ordinal and parsed.selection_ordinal > len(state.offered_options):
            # Named an option that was never offered ("teesra" with only 2
            # listed) -- this must not silently fall back to booking a
            # *different* option the driver didn't ask for.
            reply = (f"Maine sirf {len(state.offered_options)} option bheje the -- "
                     f"1 se {len(state.offered_options)} tak mein se bataiye kaunsa chahiye.")
            self._log_message(state.thread_id, "AGENT", reply)
            return reply

        elif parsed.selection_ordinal and parsed.selection_ordinal <= len(state.offered_options):
            chosen = state.offered_options[parsed.selection_ordinal - 1]

        elif state.offered_options:
            # No option named: default to the earliest (first-listed, i.e. our
            # own top recommendation) rather than asking again for a generic
            # "take it" / "that works" confirmation.
            chosen = state.offered_options[0]

        if chosen is None:
            reply = "Kaunsa option -- pehla ya doosra?"
            self._log_message(state.thread_id, "AGENT", reply)
            return reply

        if not tools.recheck_slot_available(self.conn, self.clock, chosen.slot_id):
            reply_prefix = "Woh slot abhi doosre truck ne le liya. "
            state.offered_options = []
            self._log_message(state.thread_id, "AGENT", reply_prefix, requires_review=False)
            follow_up = self._offer_options_for_eta(
                state, tools.get_shipment_snapshot(self.conn, state.shipment_id)["effective_eta_ts"]
            )
            return reply_prefix + follow_up

        result = tools.hold_slot(
            self.conn, self.clock, shipment_id=state.shipment_id, slot_id=chosen.slot_id,
            booking_source="DRIVER_CHAT", thread_id=state.thread_id,
        )
        if not result.ok:
            state.offered_options = []
            reply_prefix = "Baat karte karte woh slot doosre truck ne le liya. "
            self._log_message(state.thread_id, "AGENT", reply_prefix)
            follow_up = self._offer_options_for_eta(
                state, tools.get_shipment_snapshot(self.conn, state.shipment_id)["effective_eta_ts"]
            )
            return reply_prefix + follow_up

        if chosen.requires_manual_approval:
            reply = (f"Maine dock {chosen.dock_code} {chosen.slot_start_ts[11:16]} baje ke liye hold kar diya "
                     f"hai, lekin {chosen.reason_if_flagged} Isko coordinator approve karega -- thodi der mein "
                     f"confirmation mil jayega. Appointment reference {result.appointment_id}.")
            tools.escalate(
                self.conn, self.clock, thread_id=state.thread_id, driver_id=state.driver_id,
                shipment_id=state.shipment_id, trigger="MANUAL_APPROVAL_REQUIRED",
                summary=f"Driver-requested slot {chosen.slot_id} starts after the facility's last-new-start rule.",
                recommended_action="Approve or reject the held appointment before its hold expires.",
            )
        else:
            tools.confirm_appointment(self.conn, self.clock, appointment_id=result.appointment_id,
                                       thread_id=state.thread_id)
            reply = (f"Book ho gaya. Dock {chosen.dock_code}, {chosen.slot_start_ts[11:16]} se "
                     f"{chosen.slot_end_ts[11:16]} tak. Appointment reference {result.appointment_id}.")
        state.offered_options = []
        self._log_message(state.thread_id, "AGENT", reply)
        return reply
