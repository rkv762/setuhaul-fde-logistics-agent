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
status). Pick one and send a message:

```Python
curl -X POST "https://trp3zlehzf5whxowhgpysiiuwi0ndgfi.lambda-url.ap-southeast-2.on.aws/" \
  -H "Content-Type: application/json" \
  -H "X-Api-Key: 9VXnsgoNq4L0ZV6rB0Lb9DXWzlyk_8Nt" \
  -d '{"thread_id": "THR011", "message": "1 baje ke baad kaunsa slot mil sakta hai agar main 12:45 tak pahunch jaun?"}'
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
