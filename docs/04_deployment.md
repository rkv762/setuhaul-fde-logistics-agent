# Public Deployment (Amazon Bedrock AgentCore)

This system is deployed and live. Anyone with the URL and API key below can
try the Hindi/Hinglish/English driver-chat demo from a browser, curl, or
Postman -- no AWS account needed on their end.

## Try it now

```Shell
curl -X POST "https://trp3zlehzf5whxowhgpysiiuwi0ndgfi.lambda-url.ap-southeast-2.on.aws/" \
  -H "Content-Type: application/json" \
  -H "X-Api-Key: 9VXnsgoNq4L0ZV6rB0Lb9DXWzlyk_8Nt" \
  -d '{"action": "help"}'
```

That lists every demo conversation thread (thread_id, driver, shipment,
status). Every thread's driver must log in once per session before
sending a message (see "Driver authentication" below) -- for THR011, that's
driver DRV001:

```Shell
curl -X POST "https://trp3zlehzf5whxowhgpysiiuwi0ndgfi.lambda-url.ap-southeast-2.on.aws/" \
  -H "Content-Type: application/json" \
  -H "X-Api-Key: 9VXnsgoNq4L0ZV6rB0Lb9DXWzlyk_8Nt" \
  -d '{"action": "login", "driver_id": "DRV001", "pin": "1234"}'
```

Carry the `session_id` from that response forward on every later call (see
below) so it lands on the same logged-in session. Then send a message:

```Python
curl -X POST "https://trp3zlehzf5whxowhgpysiiuwi0ndgfi.lambda-url.ap-southeast-2.on.aws/" \
  -H "Content-Type: application/json" \
  -H "X-Api-Key: 9VXnsgoNq4L0ZV6rB0Lb9DXWzlyk_8Nt" \
  -d '{"thread_id": "THR011", "message": "1 baje ke baad kaunsa slot mil sakta hai agar main 12:45 tak pahunch jaun?", "session_id": "<the session_id from the login response>"}'
```

The response includes a `"session_id"`. Pass that same value back on your
next call to continue the *same* conversation (report a delay, see
options, then book one) -- otherwise every call starts a brand-new session
against a fresh copy of the snapshot:

```bash
curl -X POST "https://trp3zlehzf5whxowhgpysiiuwi0ndgfi.lambda-url.ap-southeast-2.on.aws/" \
  -H "Content-Type: application/json" \
  -H "X-Api-Key: 9VXnsgoNq4L0ZV6rB0Lb9DXWzlyk_8Nt" \
  -d '{"thread_id": "THR011", "message": "pehla wala le lo", "session_id": "<the session_id you got back>"}'
```

Other fields you can pass:

- `"reset": true` -- wipe this session's data back to the original snapshot.
- `"clock_ts": "2026-08-04T11:00:00+05:30"` -- jump the simulated clock (the
  whole dataset is anchored to 4 Aug 2026, see `src/setuhaul/clock.py`).
- `"advance_minutes": 5` -- move the simulated clock forward instead.

## Driver authentication

A driver_id + PIN, not a password or OTP (see `src/setuhaul/tools.py` for
why -- the same low-literacy, phone-first reasoning behind the Hindi/
Hinglish NLU). The demo PIN for every one of the 15 seeded drivers is
`1234`; only the SHA-256 hash is ever stored.

```Shell
curl -X POST "https://trp3zlehzf5whxowhgpysiiuwi0ndgfi.lambda-url.ap-southeast-2.on.aws/" \
  -H "Content-Type: application/json" \
  -H "X-Api-Key: 9VXnsgoNq4L0ZV6rB0Lb9DXWzlyk_8Nt" \
  -d '{"action": "login", "driver_id": "DRV001", "pin": "1234"}'
```

Required once per session before `message` or `gps_ping` is accepted for
that driver's threads; a missing login returns a plain error telling you
to log in, not a raw permission exception.

## GPS

A reading from the driver's phone, or the truck's own telematics unit --
two independent sources (see `tools.record_gps_ping`). The first reading
that lands inside the destination facility's radius (2 km, haversine
distance -- plain math, no model) is treated exactly like the driver
typing "I've arrived": same handler, same wording, same early-arrival
policy, in `conversation.py`'s `handle_gps_ping`.

```Shell
curl -X POST "https://trp3zlehzf5whxowhgpysiiuwi0ndgfi.lambda-url.ap-southeast-2.on.aws/" \
  -H "Content-Type: application/json" \
  -H "X-Api-Key: 9VXnsgoNq4L0ZV6rB0Lb9DXWzlyk_8Nt" \
  -d '{"action": "gps_ping", "thread_id": "THR011", "entity_type": "DRIVER", "lat": 26.9130, "lon": 75.7880, "session_id": "<logged-in session_id>"}'
```

`entity_type` is `"DRIVER"` or `"TRUCK"` -- the truck ping is recorded
against the shipment's `vehicle_id`, independently of the driver's own
phone ping. A coordinator reads the latest position of either without
logging in:

```Shell
curl -X POST "https://trp3zlehzf5whxowhgpysiiuwi0ndgfi.lambda-url.ap-southeast-2.on.aws/" \
  -H "Content-Type: application/json" \
  -H "X-Api-Key: 9VXnsgoNq4L0ZV6rB0Lb9DXWzlyk_8Nt" \
  -d '{"action": "get_gps", "entity_type": "DRIVER", "entity_id": "DRV001"}'
```

The Vercel chat UI exposes this as two "Simulate" buttons (no real device
to read a location from in this demo) and a "Live locations" panel on the
Coordinator tab.

## Architecture

```
  caller (browser / curl / Postman)
        |  HTTPS POST + X-Api-Key header
        v
  Lambda Function URL  (public, no AWS credentials needed)
  setuhaul-fde-front-door
        |  checks X-Api-Key, then signs an AWS SDK call
        v
  Amazon Bedrock AgentCore Runtime   (SigV4-only, not directly public)
  setuhaul_fde_agent
        |  runs agentcore_app.py, which imports src/setuhaul unchanged
        v
  per-session copy of setuhaul_freight_operations.db in /tmp
```

AgentCore Runtime itself only accepts SigV4-signed AWS SDK calls
(`bedrock-agentcore:InvokeAgentRuntime`), not a plain browser link. The
Lambda Function URL is the actual public front door: it holds the AWS
credentials (via its own execution role), so the caller never needs any.

**Why not API Gateway?** We tried an API Gateway HTTP API first, since
that's the more commonly documented pattern. It accepted requests but
never reached the Lambda at all (every call came back a bare
`Internal Server Error` with no corresponding Lambda invocation in
CloudWatch, despite correct routes, integration, and resource policy) --
an unresolved, account/region-specific quirk on this fresh account, not a
problem with our code. A Lambda Function URL does exactly what we need
with far fewer moving parts, so we used that instead and deleted the
unused API Gateway.

## Why "per-session," not one shared database (a deliberate scope choice)

This system's whole point is that two drivers can never be promised the
same dock slot -- proven by `tests/test_concurrency.py` against one shared
database file. For this public demo, each AgentCore session gets its own
fresh copy of the snapshot database in `/tmp`, reused across turns within
that session (so a full multi-turn conversation -- report delay, see
options, book -- works correctly end to end), but two *different* sessions
hitting the URL at the same moment each get their own independent copy.

We chose this deliberately over a real shared backend (e.g. Amazon RDS)
because a shared backend needs VPC networking (NAT gateway or VPC
endpoints) and a schema migration off SQLite, which costs real money on an
ongoing basis (roughly $15-40+/month left running) and a lot more build
time, for a portfolio/demo deployment where the concurrency guarantee is
already proven by the automated test. See `docs/03_client_readout.md` for
the full tradeoff as presented before building.

## What got created in AWS (ap-southeast-2, account 740255824305)

| Resource                  | Name / ARN                                                                     | Purpose                                                                                 |
| ------------------------- | ------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------- |
| Bedrock AgentCore Runtime | `setuhaul_fde_agent-k2vm3qAVcW`                                              | Runs `agentcore_app.py`                                                               |
| Bedrock AgentCore Memory  | `setuhaul_fde_agent_mem-SnRimq462G`                                          | Required by the runtime (short-term, unused by our logic)                               |
| IAM role                  | `AmazonBedrockAgentCoreSDKRuntime-ap-southeast-2-9b27487a8e`                 | AgentCore Runtime's execution role (auto-created)                                       |
| S3 bucket                 | `bedrock-agentcore-codebuild-sources-740255824305-ap-southeast-2`            | Deployment package storage (auto-created)                                               |
| Lambda function           | `setuhaul-fde-front-door`                                                    | The public front door (`deploy_front_door/lambda_function.py`)                        |
| IAM role                  | `setuhaul-fde-front-door-role`                                               | Lambda's execution role (`bedrock-agentcore:InvokeAgentRuntime` + basic logging only) |
| Lambda Function URL       | `https://trp3zlehzf5whxowhgpysiiuwi0ndgfi.lambda-url.ap-southeast-2.on.aws/` | The public endpoint                                                                     |

## Live logs / observability

Every layer of this project writes one structured JSON line per event
(see `src/setuhaul/applog.py`), so a live conversation can be watched end
to end in CloudWatch: the public API request and response bodies, which
decision path answered it (rule-based NLU vs. the LLM fallback), every
state-changing tool call (hold/confirm/release/escalate/approve/reject),
and every authentication event. No PIN, demo API key, or OpenRouter key
value is ever written to a log -- only presence/validity booleans.

**Tail the public front door** (the Lambda that the chat UI talks to):

```bash
aws logs tail /aws/lambda/setuhaul-fde-front-door --since 10m --follow
```

**Tail the AgentCore runtime** (NLU parsing, LLM fallback calls, tool
calls, auth, the full driver conversation):

```bash
aws logs tail /aws/bedrock-agentcore/runtimes/setuhaul_fde_agent-k2vm3qAVcW-DEFAULT \
  --log-stream-name-prefix "2026/12/02/[runtime-logs" --since 10m --follow
```

(Drop `--log-stream-name-prefix` to see every session's streams, or
replace the date with today's to match AgentCore's daily stream prefix.)

**Filter by event type in CloudWatch Logs Insights** (Console -> CloudWatch
-> Logs Insights, pick the log group above):

```
fields @timestamp, event, action, thread_id, driver_id
| filter event in ["api_request", "api_response", "auth_login", "auth_gate",
                    "nlu_parse", "llm_call_start", "llm_call_result",
                    "chat_message", "tool_call"]
| sort @timestamp desc
```

Event reference:

| `event`                          | Where it fires                                   | What it shows                                                        |
| --------------------------------- | ------------------------------------------------- | ---------------------------------------------------------------------- |
| `api_request` / `api_response`    | Lambda front door + AgentCore `invoke()`          | The full request/response body at each public boundary                |
| `auth_gate`                       | Lambda (API-key check) + AgentCore (per-thread)   | Whether the caller/driver was allowed through, never the key/PIN value |
| `auth_login`                      | `tools.authenticate_driver`                       | Which driver logged in and whether the PIN matched, never the PIN      |
| `nlu_parse`                       | `conversation.py`                                 | Whether the rule-based parser or the LLM fallback answered, and what fields it extracted |
| `llm_call_start` / `llm_call_result` | `llm_fallback.try_llm_fallback`                | The one HTTP call this project makes to a language model, before and after |
| `chat_message`                    | `conversation._log_message`                      | Every driver/agent chat turn                                           |
| `tool_call`                       | `db.audit` + `tools.record_eta_update` / `find_feasible_slots` | Every booking decision and every feasibility search          |

## Optional LLM fallback (live)

`src/setuhaul/llm_fallback.py` is the only file in this project that calls
a language model, and only as a last resort: when the rule-based parser in
`nlu.py` finds no usable signal at all in a message, `conversation.py`
tries one call to fill the same structured fields, then runs the result
through the exact same deterministic pipeline as any other parsed
message. It fails safely -- if the model call doesn't succeed, the
conversation layer falls back to its plain clarifying question, exactly
as if this file didn't exist.

It calls [OpenRouter](https://openrouter.ai) (model: `anthropic/claude-haiku-4.5`),
not Amazon Bedrock directly -- a single HTTPS API with one API key, no
AWS-specific model-access approval or IAM grant needed (we tried the
Bedrock route first and hit a one-time account use-case form that could
only be submitted by the account owner; OpenRouter sidesteps that
entirely). The key is read from the `OPENROUTER_API_KEY` environment
variable on the AgentCore Runtime -- set via `agentcore deploy --env
OPENROUTER_API_KEY=...`, never written into any file in this project.

**Important operational note:** this toolkit does not persist environment
variables between deploys -- they only apply to the specific `agentcore
deploy` call that includes `--env`. A later deploy without that flag
resets them. Always include it:
```bash
export AWS_PROFILE=randhir-verma
agentcore deploy --auto-update-on-conflict --env OPENROUTER_API_KEY=<your key>
```

Verified live end-to-end: a message with no rule-based signal at all
(`"Gaadi raaste mein atak gayi hai, pahunchne mein time lagega"` -- "the
truck got stuck on the road, it'll take time to arrive," no recognized
delay/time keyword) is correctly read by the fallback as a delay report
with reason `BREAKDOWN`, and the agent asks the right Hinglish follow-up
question for a time estimate -- the same branch a rule-matched message
would hit.

A debug-only action, `{"action": "debug_llm_fallback", "message": "..."}`,
calls `llm_fallback.try_llm_fallback` directly and returns its raw result
(including an `_error` field on failure) -- useful for checking the key
and the model call in isolation without going through a full
conversation.

## Scaling beyond this demo: how a much larger database would be handled

This demo's database is a single SQLite file, copied whole per AgentCore
session (see "Why per-session" above) -- the right choice for a snapshot
with a handful of trucks and one-and-a-bit facilities, and the wrong one
for SetuHaul's real fleet (many facilities, thousands of docks, millions of
appointments/messages a day). What actually changes at that scale, and
what does not:

**What ports over unchanged.** The concurrency guarantee this project is
built around -- `ux_active_appointment_per_slot` and
`ux_current_active_appointment_per_shipment`, the two partial unique
indexes SetuHaul's own schema defines on `appointments` -- are standard
ANSI SQL. They mean exactly the same thing on PostgreSQL/Amazon Aurora as
on SQLite: the database itself refuses a second active booking for the
same slot, and `tools.hold_slot` already just catches the resulting
`IntegrityError`-equivalent (`UniqueViolation` on Postgres) the same way.
No optimistic-locking rewrite, no application-level mutex -- the one piece
of logic this whole project cares most about needs no change at all.

**What has to change.**
- *One shared, durable database instead of a per-session file copy.* The
  per-session SQLite copy only exists because this is a public demo with
  no real backend budget (see the cost tradeoff above) -- it deliberately
  gives up a shared, durable store to avoid a VPC + RDS bill. A real
  deployment drops that tradeoff and points every session at one Amazon
  RDS/Aurora Postgres instance instead, with the Lambda/AgentCore runtime
  holding a pooled connection (e.g. RDS Proxy) rather than opening a fresh
  SQLite file handle per request.
- *Indexes beyond SQLite's defaults.* SQLite was fast enough here because
  the whole `appointment_slots` table is a few hundred rows. At real
  volume, every column this project already filters or joins on in
  `tools.py` (`facility_id`, `slot_start_ts`, `thread_id`, `shipment_id`,
  `driver_id`) needs an explicit B-tree index, and the two read-heavy views
  this project depends on (`v_slot_availability`,
  `v_inbound_operational_state`) need their underlying joins to be
  index-covered rather than full-table scans.
- *Partitioning by facility and date.* `appointment_slots`,
  `appointments`, and `chat_messages` all grow unboundedly with real
  operational history. Postgres table partitioning by `facility_id` (a
  driver's conversation and bookings only ever touch one facility at a
  time -- see the multi-facility isolation proof in
  `scenarios/transcript_output.md`) and/or by month keeps each query's
  working set small and lets old partitions be archived or dropped
  without touching live traffic.
- *Pagination on every list that is not already self-bounded.*
  `tools.list_audit_log` already takes a `limit` and orders by `log_id
  DESC` -- it was designed from the start for a table that only grows.
  `tools.list_open_escalations` and `tools.list_pending_approvals` are
  naturally bounded *today* (their `WHERE` clause only matches work that
  is still open/pending, so resolving an item removes it from the result,
  not just appends to history) but at real multi-facility scale even that
  "currently open" set could be large, so both now also take a defensive
  `limit` (default 200) for the same reason -- correct today, cheap
  insurance against tomorrow.
- *Caching the facilities/docks/facility_rules tables.* These are small
  and change rarely (a new dock, a new rule), but `find_feasible_slots`
  reads them on every single availability check. At scale they belong in
  an in-memory cache (even a simple TTL cache in the Lambda/runtime
  process) instead of a database round trip every time, the same way a
  CDN caches anything that is read far more often than it is written.

**What deliberately does not change.** The split that already exists in
this codebase -- deterministic, auditable business logic in `tools.py`
against the real system of record, with the language model confined to
`nlu.py`'s edge-case fallback and never touching a booking decision --
is exactly as necessary at 10 trucks as at 10,000. Scale changes the
storage and indexing underneath; it does not change where in this project
a decision is allowed to be made.

## Cost

Everything here is pay-per-invocation (Lambda, AgentCore Runtime). There is
no provisioned, always-on compute, so idle cost is effectively zero;
charges only accrue while someone is actually using the demo, and at this
scale that's a few cents at most even under heavy testing.

## Redeploying after a code change

```bash
cd submission
export AWS_PROFILE=randhir-verma
agentcore deploy --auto-update-on-conflict
```

The Lambda front door does not need redeploying unless
`deploy_front_door/lambda_function.py` itself changes.

## Tearing it down

```bash
export AWS_PROFILE=randhir-verma AWS_DEFAULT_REGION=ap-southeast-2

# Public front door
aws lambda delete-function --function-name setuhaul-fde-front-door
aws iam delete-role-policy --role-name setuhaul-fde-front-door-role --policy-name InvokeSetuHaulAgentRuntime
aws iam detach-role-policy --role-name setuhaul-fde-front-door-role --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
aws iam delete-role --role-name setuhaul-fde-front-door-role

# AgentCore agent, its memory, and its auto-created execution role
cd submission && agentcore destroy --force
```

(The auto-created S3 bucket is reused by future `agentcore deploy` runs for
any agent in this account/region, so it's left in place rather than
deleted automatically.)
