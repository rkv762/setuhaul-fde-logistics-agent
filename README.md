# SetuHaul Logistics -- FDE Challenge Submission

A conversational exception-handling service for SetuHaul drivers, built on
top of the supplied SQLite snapshot (`setuhaul_freight_operations.db`),
with a deterministic capacity layer, a rule-based conversation parser, an
integrity proof against double-booking, and an optional facility-level
scheduling tool.

## Why it's built this way (one paragraph)

Per the brief's own layer table, a language model is used **only** to turn
one driver's free text into a few structured fields (`src/setuhaul/nlu.py`).
Everything else -- feasibility, holding, confirming, priority, escalation --
is plain Python against the database (`src/setuhaul/tools.py`), because
that is the part that must be provably correct under concurrency, and a
prompt cannot give you that proof. See `docs/02_decision_register.md` for
the reasoning behind every design choice, and `docs/03_client_readout.md`
for the plain-language summary.

## Requirements

- Python 3.11+ (developed and tested on 3.13.13). No third-party
  packages -- only the standard library (`sqlite3`, `dataclasses`, `re`,
  `threading`, `uuid`, `datetime`).

## Layout

```
submission/
  data/setuhaul_freight_operations.db   working copy of the supplied DB
  src/setuhaul/
    clock.py            simulated clock (never the real wall clock)
    db.py                connection helper + two additive app tables
    tools.py             business tools: reads, feasibility, hold/confirm/
                          release, priority ranking, escalation
    nlu.py                free-text parser (the only layer that reads
                          driver text) -- reads Hindi, Hinglish and English
    conversation.py       multi-turn orchestrator per driver thread;
                          every driver-facing reply is written in Hinglish
    scheduler_tool.py     optional facility-level scheduling tool
  scenarios/
    run_scenario.py       scripted scenario run (deliverable #4)
    transcript_output.md  saved transcript from the last run
  tests/
    test_concurrency.py   integrity proof (deliverable #5)
  docs/
    01_problem_definition_and_data_audit.md
    02_decision_register.md
    03_client_readout.md
    04_deployment.md       live public demo: URL, API key, architecture
  agentcore_app.py         Amazon Bedrock AgentCore entrypoint (HTTP wrapper
                           around the same conversation engine, unchanged)
  deploy_front_door/       public Lambda Function URL in front of AgentCore
```

## Live public demo

This is deployed. See `docs/04_deployment.md` for the URL, the API key,
curl examples, the architecture, and teardown commands.

## Running it

From the `submission/` directory:

```bash
python3 -m scenarios.run_scenario
```

Copies the supplied snapshot to `data/scenario_run.db`, runs the ladder of
situations end-to-end (ask-only -> missing facts -> compatibility narrows
to zero -> two drivers chase the same slot -> a stale option is refused ->
a duplicate message is ignored -> an ambiguous shipment is resolved ->
the optional scheduling tool is demonstrated), prints the transcript, and
saves it to `scenarios/transcript_output.md`.

```bash
python3 -m tests.test_concurrency
```

Runs the integrity proof: two simulated simultaneous bookings for the same
slot, five times over, asserting exactly one winner and zero double
bookings each time. Uses a disposable copy of the database
(`data/_concurrency_test.db`), deleted automatically when the test ends.

Both scripts always start from a fresh copy of the supplied snapshot, so
they are repeatable and never mutate the original
`SetuHaul_Data_Package/setuhaul_freight_operations.db`.

## What's deliberately not here

A finished allocation algorithm, a fixed priority policy handed down from
the client, or a "correct answers" table -- the brief is explicit that
these are ours to design and defend, and `docs/02_decision_register.md` is
where that defence lives, including one place (the optional scheduler)
where the honest result of a simple rule is less flattering than we'd
like, and we say so rather than hide it.
