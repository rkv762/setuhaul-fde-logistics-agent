# Client Readout -- for the Head of Operations and a Warehouse Planner

## What this is

A prototype of the driver-exception service described in the project
brief: drivers message in with delays or questions, the system reads the
message, checks real capacity, and either books a slot, tells the driver
why it can't, or hands the case to a coordinator. Built and tested against
the Jaipur snapshot you supplied (4 August 2026).

## What it does today

- **Understands free-text delay messages** well enough to extract a time,
  a reason, and any "I need to leave by X" constraint, and asks a follow-up
  question instead of guessing when a message is genuinely ambiguous (for
  example, "I am late by one hour" doesn't say whether that's the new
  arrival time or how long the repair took -- the system asks).
- **Never promises the same dock slot twice.** We proved this with a test
  that fires two bookings at the exact same slot at the exact same instant,
  five times over: exactly one succeeds every time, and the loser is told
  cleanly that the slot was just taken.
- **Shows options without reserving them.** A list of open slots is just
  that -- a list. The slot is only actually held the instant a driver picks
  one, and it's checked again at that moment in case it was taken in the
  meantime.
- **Refuses with a reason, every time** -- "that slot was just taken,"
  "needs manager approval because it starts after 9 PM," or "nothing
  compatible is open, I've handed this to a coordinator" -- never a silent
  failure.
- **Knows when to stop and hand off**: no feasible slot, a start time past
  the facility's own last-new-start rule, or a driver we can't identify a
  shipment for. These go to a coordinator with a complete record, not a
  guessed answer.

## Where we used a language model, and where we deliberately didn't

Per your brief's own guidance ("SetuHaul does not need a language model to
calculate capacity"), every decision about availability, priority, and
commitment is plain code against the database -- the same code runs the
same way every time, and that's exactly what the concurrency proof relies
on. The only place free text is read is the first step, turning a driver's
message into a few structured fields (a time, a reason, a yes/no). In this
prototype that step is a rule-based parser, not a live model call: it
handles every message in our seeded scenarios correctly, it needs no
internet connection or API cost to run or demonstrate, and every decision
it makes can be read directly. If real driver phrasing later turns out to
be more varied than this parser handles, only that one step would need
upgrading to a model call -- nothing about how slots are checked, held, or
confirmed would change.

## Hindi and Hinglish, not just English

Your drivers mostly write in Hindi or Hinglish (romanised Hindi mixed with
English), not formal English, so the parser reads both, and every reply
the agent sends back is in Hinglish too -- a driver should never need to
read English to find out whether their truck got a dock. This covers the
common patterns directly: delay reasons ("tyre fat gaya", "baarish"),
clock times given the Hindi way ("11 baje", where Hindi word order puts
the time before the verb -- "11 baje pahunchunga" -- the reverse of
English), "leave by" constraints ("1:30 baje tak nikalna hai"), and
yes/no/which-one answers ("haan", "thik hai, le lo", "pehla", "doosra").
Internal records (the reason and recommended action behind an escalation,
the audit trail) stay in English, since those are read by your operations
coordinators, not drivers -- a deliberate split, not a gap.

## A result we want to be upfront about (scheduling tool, optional extension)

We built the optional facility-level scheduling tool and compared two
simple rules on your Jaipur snapshot: always serve the highest-priority
ready truck first, versus plain first-come-first-served. The straightforward
priority-first rule produced a *worse* average wait and *more* missed
appointments than plain FCFS on this snapshot, because always jumping to
the highest-priority ready job can leave a lower-priority truck that is
already in the yard, and already has a real appointment on the books,
waiting indefinitely behind a string of higher-priority arrivals. That's a
genuine property of the simple rule, not a bug in the test. The fix is not
complicated -- a production version should weigh "how close is this job to
breaching a commitment we already told a driver" alongside raw priority,
not priority alone -- but we're reporting the honest number rather than a
flattering one, because a schedule that looks good only on paper is the
kind of promise this whole project is about avoiding.

## Policy we chose (because the brief doesn't supply one)

- Which slot gets offered first, and which truck a facility schedule
  serves first when several are ready: ranked by shipment priority
  (Critical > High > Normal > Low), then by whoever asked first. Physically
  arriving early does **not** by itself jump the queue.
- An offered slot is held for 15 minutes if nobody confirms it, then
  released automatically.
- A start time after 21:00 at Jaipur is never booked automatically -- it is
  held and sent to a coordinator for approval, per your own facility rule.

## Open risks and limits

- Tested against the supplied snapshot (2 facilities, 9 docks, 21
  shipments), not at your stated full scale (280-360 loads/day, 32 docks,
  six facilities). The logic doesn't hard-code the smaller scale, but we
  have not load-tested it at the larger one.
- The free-text parser is rule-based, in Hindi, Hinglish and English. It
  correctly handles every message pattern in the seeded scenarios,
  including deliberately tricky ones (a bare Hindi clock time like "6:30"
  or "1 baje" carries no AM/PM marker at all -- we resolve it from context,
  such as the word "shaam" or the time of day the conversation is already
  happening in, which is a heuristic, not a certainty). A wider range of
  real driver phrasing, dialects, or regional languages beyond Hindi/
  Hinglish/English would need either a broader rule set or a model-based
  upgrade to that one step, as noted above.
- The database check-in table (`facility_checkins`) and the booking table
  (`appointments`) are not constrained against each other -- nothing stops
  a truck being physically called to a different dock than the one it
  booked. We did not see this happen in your snapshot, but it is not
  prevented by the schema, and our system does not yet reconcile it
  automatically; today it would need a human to notice.
- One facility contact (night-shift coordinator, Gurgaon) has no email on
  file. Any escalation routed to that contact by email would need a
  fallback channel.
