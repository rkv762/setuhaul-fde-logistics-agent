# Decision Register

Thirteen decisions the brief asks for, grouped as it groups them. Each
entry states the answer, why it was made that way, and the evidence (code
location, query, or scenario-run excerpt) that backs it.

---

## UNDERSTAND

### 1. What must you collect before you show useful options?

**Answer.** Before calling `find_feasible_slots`, the system needs: (a) a
resolved shipment, (b) a usable effective ETA with a known confidence, and
(c) any explicit constraint the driver stated (a "leave by" time). It never
asks the driver for anything the backend already holds (dock requirements,
priority, current booking).

**Why.** The brief's own "ask the driver / check the backend" split (p.3):
asking for a backend fact wastes the driver's time; trusting the driver
over a backend fact risks a wrong promise.

**Evidence.** `conversation.py: Conversation.handle_driver_message` asks a
clarifying question only for fields the NLU layer could not extract
(`DELAY_MEANING`, `SHIPMENT_CHOICE`); it never asks for dock type, weight,
or priority -- those come from `tools.get_shipment_snapshot`. See the
scenario run, Level 1 and Level 2.

### 2. How does a conversation link to the right driver, shipment and appointment?

**Answer.** By `thread_id` (one open conversation), resolved to exactly one
`shipment_id` before any tool call that needs one. If a driver has more
than one active shipment and the thread doesn't already name one, the
system asks instead of guessing, and remembers the answer by writing it
back onto `chat_threads.shipment_id`.

**Why.** Four drivers in this snapshot alone have two active shipments
(data audit #7); guessing wrongly would silently reschedule the wrong load.

**Evidence.** `conversation.py: _resolve_shipment`; scenario run,
"Ambiguous shipment" section (THR010/DRV004).

### 3. How do you set the revised ETA and show how sure you are?

**Answer.** Every revised ETA is written as a new `eta_updates` row with an
explicit `confidence_code`: `HIGH` when the driver gave an explicit clock
time, `MEDIUM` when derived from a stated delay in minutes/hours added to
the shipment's current effective ETA, `LOW` when the driver confirmed a
vague duration was a repair/duration figure rather than a clean new
arrival time (we still need *some* number to search slots against, but we
mark it accordingly). `shipments.latest_eta_ts` is updated in the same
transaction so the two never drift (data audit §3).

**Why.** "A repair time is not an arrival time" (brief, decision table).
Collapsing all ETA sources to one unlabelled timestamp would hide exactly
the distinction the brief asks us to preserve.

**Evidence.** `tools.record_eta_update`; `conversation._apply_eta` /
`_apply_delay` / `_handle_delay_meaning_answer`. Test: the THR003 case in
the scenario run applies the *same* "late by one hour" rule once with a
clean answer (HIGH) and the "late by 45 minutes" case takes the LOW path
after clarification is skipped by moving straight to a shipment id.

---

## DECIDE

### 4. What makes a slot feasible for this shipment?

**Answer.** A slot is feasible when, together: its `appointment_slots`
state is `AVAILABLE` (not blocked, not already actively booked); its dock's
type/refrigeration/max-weight match the shipment's
`required_dock_type`/`temperature_control_required`/`load_weight_kg`; its
start is at or after the shipment's effective ETA (and after any
driver-stated "leave by" ceiling); and the job can plausibly finish before
the facility's `close_time`. A slot starting at or after the facility's
`LAST_NEW_START_TIME` rule (21:00 at Jaipur) is still shown, but flagged as
needing manual approval rather than excluded outright, because the brief
treats that as a human-approval trigger, not an infeasibility.

**Why.** Feasibility is "more than an empty row" (brief, ladder level 3):
an `AVAILABLE` slot that is the wrong dock type, over the facility's hours,
or past a hard operating rule is not a real option.

**Evidence.** `tools.find_feasible_slots`, `_dock_compatible`. Checked
against SHP1010/SHP1015 (reefer-only) and SHP1016 (heavy dock, 90-minute
slots) by construction of the compatibility filter; the Level 3 scenario
(SHP1015) proves the "zero feasible slots" branch end-to-end.

### 5. What does "available" mean while another driver is deciding?

**Answer.** Three distinct states, not two: **shown** (a read from
`v_slot_availability`, commits nothing), **held**
(`PENDING_CONFIRMATION` row written, blocks every other reader from also
holding it, expires after 15 minutes if nobody confirms), **confirmed**
(a human-equivalent "warehouse confirmation" step -- auto-applied here for
slots that don't need manual approval, since this project has no separate
warehouse-planner actor to simulate that step with). A shown option is
re-validated against the live state at the moment a driver tries to
commit, not trusted from when it was shown.

**Why.** "Two readers can see one slot" (brief, p.8) -- a definition that
collapses showing and reserving is exactly the bug in the brief's own
sequence diagram ("The same slot offered twice").

**Evidence.** `tools.recheck_slot_available`, called from
`conversation._handle_selection` before every `hold_slot` attempt; the
Level 4 scenario (SHP1006 vs SHP1012) shows B's shown option going stale
and being refused with a reason, then refreshed.

---

## COMMIT

### 6. When does an option become a hold, request, reservation or confirmed booking?

**Answer.** "Shown" = no database write. "Held" = the instant the driver
names an option, we write a real `PENDING_CONFIRMATION` appointment row
(this is also where the database's own concurrency guarantee applies --
see decision #13). "Confirmed" = status moves to `CONFIRMED`, a
`warehouse_confirmation_ref` is stamped, and an internal
`operational_messages` record is written, *unless* the slot was flagged as
needing manual approval, in which case it stays `PENDING_CONFIRMATION`
and is handed to a human via `escalate` instead of being auto-confirmed.

**Why.** "Showing is not reserving. Reserving is not confirming" (brief,
decision table, #6).

**Evidence.** `tools.hold_slot` / `confirm_appointment` /
`release_appointment`; the manual-approval branch in
`conversation._handle_selection`.

### 7. How do you order simultaneous requests when capacity runs short?

**Answer.** Two separate mechanisms, deliberately not one:
- **Who gets the specific slot each is racing for**: whoever's `hold_slot`
  call's `INSERT` lands first, full stop. This is enforced by the
  database's partial unique index, not by priority -- the integrity proof
  (deliverable #5) requires this to be true regardless of any business
  policy.
- **Which slot the system *recommends first*, and which job a facility-level
  dispatch reorders ahead of another when both are ready**: ranked by
  `priority_code` (`CRITICAL` > `HIGH` > `NORMAL` > `LOW`), tie-broken by
  earliest request/release time. Physical arrival at the gate does **not**
  by itself move a shipment ahead of this ranking (see the seeded case:
  SHP1003 is `EARLY_ARRIVAL` but `LOW` priority, and the data's own message
  template already says "arriving early does not ...").

**Why.** Conflating "who wins the race" with "whose business priority is
higher" would mean a `CRITICAL` shipment could still lose a slot to a
`LOW`-priority one that merely clicked "confirm" a second earlier -- fine
at the level of one specific slot (fairness-by-arrival is defensible
there), but the ranking used to *decide which slot to recommend to whom
first* must reflect SetuHaul's business priority, or the suggestion engine
itself is useless under load.

**Evidence.** `tools.priority_rank_key`; `scheduler_tool._priority_rule`;
measured and compared against naive FCFS in the scenario run's optional
scheduling-tool section (see the Client Readout for the honest result of
that comparison).

### 8. (Optional) When does the facility schedule recalculate, which work is fixed, and what is the objective?

**Answer.** The optional `scheduler_tool.propose_schedule` recalculates on
demand (not continuously) for one facility, treating any shipment already
`IN_DOCK` as a **fixed** task occupying its dock until its unload-start
time plus its expected unload minutes -- the new schedule cannot move it.
Everything else (waiting in the yard, in transit, assigned) is
re-sequenced. Objective, stated in plain words: minimise priority-weighted
waiting time, then minimise how many shipments miss the appointment window
they were already told, with as few changes as possible to a schedule a
driver has already heard.

**Why.** The brief asks for an explicit objective in plain words and a
replay of an early/late/in-progress truck sharing one facility (p.10); it
also asks to start with a dispatch rule and move to a solver only if
justified -- at this snapshot's scale (a handful of trucks, one facility)
a solver is not justified.

**Evidence.** `scheduler_tool.py` module docstring and `_priority_rule`;
run via the scenario script's final section.

### 9. How do you handle stale options, cancellations, duplicate messages and retries?

**Answer.** Stale options: re-checked at commit time, not trusted from
when shown (decision #5); a failed hold returns a clean refusal plus a
freshly recomputed list, never a crash or a silent no-op. Cancellations:
written with `is_current = 0` and a `cancellation_reason`, never deleted,
so appointment history survives (matches the seeded
`APT1012A`/`APT1016A`/`APT1008`/`APT1018`/`APT1019` rows, data audit #5).
Duplicate messages: a driver message identical to their own immediately
preceding one, within five simulated minutes, is logged but not
reprocessed. Retries at the booking layer: `hold_slot` is written as a
single atomic transaction, so a retried call either finds the slot already
held by the same earlier attempt's result (idempotent from the driver's
point of view -- they just get told "already booked") or genuinely races
cleanly against a different driver.

**Why.** "Chat channels repeat messages" (brief, p.8, decision #9); the
seed data itself contains exactly this case (THR001/THR009).

**Evidence.** `conversation._is_duplicate`; `tools.release_appointment`
(history-preserving cancel); scenario run, "Duplicate message retry"
section.

---

## FAIL SAFELY

### 10. What happens when no feasible slot exists?

**Answer.** The system does not invent, stretch a rule, or silently drop
the request. It writes a `driver_exceptions` row (status `ESCALATED`), an
internal `operational_messages` notification to the ops coordinator, an
audit-log entry, updates the thread to `ESCALATED`, and tells the driver
plainly that it could not find a slot and has handed the case to a human,
with a case reference.

**Why.** "An invented answer is worse than an escalation" (brief, decision
table, #10).

**Evidence.** `tools.escalate`; `conversation._offer_options_for_eta`
(the `if not opts:` branch); scenario run, Level 3 (SHP1015, reefer dock
under maintenance).

### 11. What do you say when the preferred slot is not granted?

**Answer.** Always with a stated reason, never a bare refusal: "that slot
was just taken by another truck" (lost a race), "needs manager approval"
plus the specific rule that triggered it (last-new-start-time), or "every
compatible dock after HH:MM is booked, blocked, or outside hours" (no
feasible slot). Every refusal is immediately followed by either a
refreshed option list or an escalation reference -- never a dead end with
no next step.

**Why.** "Refusals without a reason cost trust" (brief, decision table,
#11).

**Evidence.** `conversation._handle_selection` (both refusal branches);
`_offer_options_for_eta` (the no-slot branch); scenario run, Level 4.

### 12. Which decisions need human approval or takeover?

**Answer.**
- A proposed start at/after the facility's `LAST_NEW_START_TIME` rule
  (RULE005: 21:00 at Jaipur) -- held, not auto-confirmed, and escalated
  for approval.
- No feasible slot exists at all.
- A driver's shipment cannot be resolved (no active shipment found).
- Anything the data audit flags as outside this system's remit: safety
  decisions, penalties/compensation, contradictory or missing data (e.g.
  the facility contact with no email, data audit #8), and any case the
  brief lists as out of scope (carrier selection, customs/hazardous-material
  workflows, commercial penalty approval).

**Why.** "A person approves or takes over": driver safety, penalties,
compensation, commitments, contradictory data, cases with no feasible slot
(brief, Boundaries section) -- and "the agent never decides alone" whether
two drivers can be promised the same capacity, which is why commitment
itself always goes through the database's own constraint, never a
judgement call in conversation code.

**Evidence.** `tools.escalate` call sites in `conversation.py` (manual
approval, no feasible slot, unresolved shipment); the Boundaries table is
reproduced as the gating logic, not re-derived per case.

---

## PROVE

### 13. How will you prove the system did not double-book capacity?

**Answer.** Not by argument -- by a repeatable test. `tests/test_concurrency.py`
opens two independent database connections (two simulated, simultaneous
conversations), forces both to call `hold_slot` for the *same* open slot
at the same instant using a thread barrier, and asserts: exactly one
succeeds, the loser gets a clean `SLOT_TAKEN` result (not a crash or a
silent duplicate), and a direct count query confirms exactly one active
appointment exists on that slot afterward. Run five times with different
slots and a fair pair of compatible shipments; all five pass.

**Why.** "The business trusts the allocation only with evidence" (brief,
decision table, #13); this is deliverable #5 (integrity proof) and the
project's second measure ("conflicting or duplicate allocations").

**Evidence.** `tests/test_concurrency.py`; run output:
`5/5 trials confirmed: no double booking, ever.` The guarantee is the
database's own partial unique index (`ux_active_appointment_per_slot`),
not Python-level locking -- our code only has to handle the
`IntegrityError` it raises cleanly, which is a much smaller, more
trustworthy surface than re-implementing mutual exclusion ourselves.
