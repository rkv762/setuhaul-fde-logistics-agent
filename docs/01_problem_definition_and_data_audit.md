# Problem Definition Sheet and Data Audit

## 1. The problem, in one sentence

How might SetuHaul give drivers a conversational way to report delays, ask
questions and consider revised appointments, while many simultaneous
requests meet limited warehouse dock capacity without infeasible or
conflicting promises?

## 2. Facts, estimates, assumptions, unknowns

| # | Statement | Status | Evidence |
|---|---|---|---|
| 1 | The snapshot is one day (4 Aug 2026) at two facilities, nine docks, 21 shipments. | **Fact** | `setuhaul_database_guide.md` §3; `SELECT COUNT(*) FROM shipments` = 21, `SELECT COUNT(*) FROM docks` = 9. |
| 2 | Only one active (`PENDING_CONFIRMATION`/`CONFIRMED`/`IN_PROGRESS`) appointment can exist per slot, and per shipment. | **Fact** | `ux_active_appointment_per_slot`, `ux_current_active_appointment_per_shipment` partial unique indexes in the schema. |
| 3 | There is no live GPS. Every ETA is the original plan, a driver's own statement, a warehouse estimate, or an operations override. | **Fact** | `setuhaul_database_guide.md` §1; `eta_updates.source_type` enum. |
| 4 | All appointment slots are hourly, except the heavy dock (D6, 90 minutes). | **Fact** | `SELECT dock_id, (slot_end-slot_start)/60 FROM appointment_slots GROUP BY dock_id` -- every dock returns one duration, D6 returns 90, the rest 60. |
| 5 | A booked slot's nominal duration does not guarantee the unload finishes inside it -- several shipments have `expected_unload_min` above 60 (SHP1002: 70, SHP1005: 75, SHP1009: 75, SHP1014: 75) against 60-minute slots, and one dock event (`DEVT003`) is explicitly an "unload overrun" reducing the next dock's turnover. | **Fact** | `shipments.expected_unload_min` column; `dock_status_events` row `DEVT003`. |
| 6 | Blocked time (breakdown, maintenance, capacity reduction) is already materialised onto `appointment_slots.slot_status = 'BLOCKED'` for the affected window -- a feasibility query does not need to separately walk `dock_status_events` for the current snapshot. | **Fact**, but see Unknown #3 below. | `SELECT * FROM appointment_slots WHERE dock_id IN ('DOCK-JAI-D3','DOCK-JAI-D5') AND slot_status <> 'OPEN'` returns rows that match `DEVT001` (D3, 10:00-13:00 blocked for a breakdown reported 09:15) and `DEVT002` (D5, 18:00-22:00 blocked for maintenance). |
| 7 | Four drivers (DRV003, DRV004, DRV006, DRV007) each have **two** active shipments on this snapshot day, so a message that only names the driver, not the shipment, is genuinely ambiguous for a quarter of the active driver roster. | **Fact** | `SELECT driver_id, COUNT(*) FROM shipments WHERE current_status IN (...active...) GROUP BY driver_id HAVING COUNT(*)>1` returns exactly those four. |
| 8 | One facility contact has no email on file (`CON005`, night-shift coordinator at Gurgaon, "Vacant Position"). | **Fact (data gap)** | `SELECT * FROM facility_contacts WHERE email IS NULL OR email=''` returns `CON005`. |
| 9 | One warehouse confirmation email genuinely failed to deliver (`OM004`, for SHP1015's reefer exception) -- a failed send must never be read as a confirmation. | **Fact (data gap)** | `SELECT * FROM operational_messages WHERE delivery_status='FAILED'` returns `OM004`. |
| 10 | Two driver messages are explicitly flagged `requires_human_review` by the seed data itself (THR003: "I am late by one hour", THR010: "I will be late by 45 minutes") -- both are genuinely ambiguous between a repair/loading duration and a new arrival time. | **Fact** | `SELECT * FROM chat_messages WHERE requires_human_review=1`. |
| 11 | One message is explicitly a flagged duplicate from a messaging retry (THR009 repeats THR001's text). | **Fact** | `SELECT * FROM chat_messages WHERE is_duplicate=1`. |
| 12 | SetuHaul's real operating scale is 280-360 loads/day across 32 docks and six facilities; this snapshot (21 shipments, 9 docks, 2 facilities) is a small sample of it. | **Fact, stated scale** | Project brief, p.1 operating-profile figures. |
| 13 | A driver's declared minute count, when it isn't tied to an explicit clock time or an "arrive/reach" verb, is ambiguous between "repair took X minutes" and "I will arrive X minutes late." | **Assumption, confirmed by the data itself** | Both `requires_human_review` rows (fact #10) are exactly this pattern, and the brief's own "Read one message like an FDE" example treats "around 90 minutes late" the same way. |
| 14 | A shown (not yet held) option can go stale between the moment it is offered and the moment a driver accepts it, because showing does not reserve. | **Assumption**, designed around, not directly observable in a static snapshot. | Project brief, "Many drivers, one slot" sequence diagram. |
| 15 | SetuHaul's actual fairness/priority policy for competing requests. | **Unknown** | Brief explicitly states: "Not supplied: ... a final priority policy ... You design these." Our policy (priority rank, then earliest request time) is documented in the Decision Register, not given by the data. |
| 16 | Whether a new, never-before-seen disruption (e.g. a dock event created mid-conversation, after the snapshot) would also be reflected directly onto `appointment_slots.slot_status`, the way the three seeded events are, or whether a real operations team enters it only into `dock_status_events` and expects the scheduling layer to join both tables. | **Unknown** | The snapshot shows the *result* of this process, not the process itself; our code treats `appointment_slots` as authoritative for current feasibility, and uses `dock_status_events` for display/audit/scheduler context (see Decision Register #3 and the scheduler tool). |
| 17 | How long a shown option, or a `PENDING_CONFIRMATION` hold, should realistically stay open before expiring. | **Unknown, designed around.** | Not in the data dictionary. We use a 15-minute hold TTL as a documented, adjustable constant (`tools.HOLD_TTL_MINUTES`). |

## 3. What the audit does *not* find (worth stating, per the brief's own
   instruction to "say what the snapshot cannot tell you")

- `v_latest_eta` and `shipments.latest_eta_ts` never disagree in this
  snapshot (`SELECT ... WHERE s.latest_eta_ts IS NOT v.effective_eta_ts`
  returns zero rows) -- but this denormalised column exists precisely
  because something could, in principle, let them drift; our code writes
  both in the same transaction (`tools.record_eta_update`) to keep that
  true going forward.
- No appointment in the seed data is booked at a facility other than its
  shipment's `destination_facility_id`, and no appointment's dock type
  mismatches a shipment's `required_dock_type` where that field isn't
  `ANY` -- both checked directly, both zero rows. These are **not**
  database-enforced (no CHECK or FK spans those two tables); they are
  invariants our `tools.hold_slot` / `find_feasible_slots` code must keep
  by construction, because the schema does not.
- `facility_checkins.actual_dock_id` (where the truck physically is) and
  the dock on a shipment's active appointment (where it's booked) are
  **not** constrained to match by the schema. In the snapshot they happen
  to agree for the two shipments that are both checked in and booked.
  Nothing stops them diverging -- e.g. a truck called to a different dock
  than planned -- and our system does not currently reconcile that case
  automatically; it is one of the triggers we route to a human (Decision
  Register #12).

## 4. Three example chats and the fields we'd need before we could help

| Driver message (verbatim) | What we must ask the driver | What we must check in the backend before answering |
|---|---|---|
| "Tyre damaged near Neemrana. Around 90 minutes late. Can I get something after 7? I also have another pickup tonight." | Is 90 minutes the repair time or the new total arrival delay? What's the latest time you can finish unloading? | Which shipment (driver may be ambiguous -- fact #7); current appointment and whether it still holds; priority code; compatible docks after the (clarified) ETA; whether the current slot has already been superseded. |
| "I am late by one hour." (THR003) | Same clarifying question as above -- this exact message is one of the two the seed data itself flags `requires_human_review`. | Driver's active shipment(s); current effective ETA to use as the delay's baseline. |
| "What slots are possible after 1 PM if I reach around 12:45?" (THR011) | Nothing -- this is read-only. | Shipment's dock requirement/weight/refrigeration; all `AVAILABLE` compatible slots after 12:45; whether any would need manual approval (facility rule RULE005). |

## 5. Message-to-rows trace for an unclear case (THR010 / DRV004)

1. `chat_threads` row `THR010` has `shipment_id IS NULL` and
   `thread_intent = 'UNKNOWN'` -- the system genuinely does not know which
   load this is about yet.
2. `SELECT driver_id, COUNT(*) ... GROUP BY driver_id` shows DRV004 has two
   active shipments today: `SHP1004` (WAITING, already physically in the
   yard) and `SHP1020` (ASSIGNED, an 18:00 ETA, not yet departed).
3. `driver_exceptions` row `EXC010` already exists for this thread with
   `shipment_id IS NULL`, `exception_status = 'NEEDS_INFORMATION'` --
   confirming the data's own designer treated this as unresolved, not as a
   case where either shipment should be guessed.
4. Our conversation layer (`conversation.py: _resolve_shipment`) reproduces
   exactly this: with more than one active shipment and no thread
   assignment, it asks rather than assumes (see the scenario run,
   "Ambiguous shipment" section).

## 6. Scope note

This audit, and the system built on it, targets the Jaipur-scale snapshot
(2 facilities, 9 docks, 21 shipments) actually supplied, while the code
paths (compatibility, concurrency, priority policy) are written against
column names and constraints, not against hard-coded row counts, so they
generalise to SetuHaul's stated full scale (280-360 loads/day, 32 docks,
six facilities) without modification. We did not load-test at that scale;
the client readout states this as an open risk.
