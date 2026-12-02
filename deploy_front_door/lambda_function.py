"""Public HTTP front door for the SetuHaul AgentCore Runtime.

Amazon Bedrock AgentCore Runtime is only reachable via SigV4-authenticated
AWS SDK calls -- there is no plain https:// link a browser or curl can hit
directly. This Lambda, fronted by an API Gateway HTTP API, is that plain
link: it takes a bare JSON POST, signs and forwards the call to the agent
runtime using the Lambda's own execution role, and returns the JSON reply.

A shared API key (the DEMO_API_KEY environment variable) is required in the
X-Api-Key header, since this endpoint can create real bookings in the
demo's per-session database -- an open, unauthenticated write endpoint
would not be a responsible thing to publish.

Request body:
  {"message": "...", "thread_id": "THR011"}                       -- first call
  {"message": "...", "thread_id": "THR011", "session_id": "..."}   -- continue
  {"action": "help"}                                               -- list demo threads
  {"action": "get_logs", "thread_id": "THR011", "since_ms": 0}     -- live log viewer (see below)
Response adds "session_id": pass it back on the next call in the same
conversation so it lands on the same per-session database in AgentCore.

"get_logs" powers the front-end's Live Logs panel: it reads the two
CloudWatch log groups this project already writes structured JSON lines
to (this Lambda's own, and the AgentCore runtime's -- see
src/setuhaul/applog.py), filters them down to one thread_id/session_id,
and hands the matching lines back as JSON so a browser can show them
without ever holding AWS credentials itself. It is answered directly by
this Lambda and never forwarded to AgentCore -- it is a read-only
observability call, not part of the business conversation.
"""

import json
import os
import time
import uuid

import boto3

AGENT_RUNTIME_ARN = os.environ["AGENT_RUNTIME_ARN"]
DEMO_API_KEY = os.environ["DEMO_API_KEY"]
REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
# The AgentCore runtime log group isn't derivable from this function's own
# context, unlike LOG_GROUPS["front_door"] below -- set once at deploy time.
AGENTCORE_LOG_GROUP = os.environ.get(
    "AGENTCORE_LOG_GROUP",
    "/aws/bedrock-agentcore/runtimes/setuhaul_fde_agent-k2vm3qAVcW-DEFAULT",
)
LOG_GROUPS = {
    "front_door": "/aws/lambda/" + os.environ.get("AWS_LAMBDA_FUNCTION_NAME", "setuhaul-fde-front-door"),
    "agentcore": AGENTCORE_LOG_GROUP,
}

_client = boto3.client("bedrock-agentcore", region_name=REGION)
_logs_client = boto3.client("logs", region_name=REGION)


def _log(kind: str, **fields) -> None:
    """One structured JSON line per event, straight to stdout -- Lambda
    captures stdout to this function's own CloudWatch log group with no
    extra setup. Mirrors the "event" tagging convention of
    src/setuhaul/applog.py (the AgentCore side) so both log groups can be
    filtered the same way, but kept self-contained here since this Lambda
    is deployed as its own package, separate from that one. Never pass the
    X-Api-Key value or a PIN into this."""
    print(json.dumps({"event": kind, **fields}, ensure_ascii=False, default=str))


def _fetch_logs(thread_id, session_id, since_ms):
    """Pull every structured JSON log line from both log groups that
    belongs to one thread_id or session_id, merged and sorted ascending --
    what the front-end's Live Logs panel polls on an interval to show a
    tail -f-like view without ever holding AWS credentials itself.

    AgentCore gives every session its own log stream, and FilterLogEvents
    does not reliably scan every stream in a log group within one page --
    a single call can legitimately come back with zero matches even though
    the right stream has them, just not yet scanned. Filtering server-side
    with filterPattern (instead of pulling everything and filtering in
    Python) and following nextToken for a bounded number of pages is what
    makes this come back complete rather than silently incomplete.

    The filter pattern uses CloudWatch's JSON-field syntax ($.thread_id = ...)
    rather than a plain substring match: a plain `?"THR012"` OR-term also
    matches any log line that happens to contain that text anywhere, which
    a "help"/list_threads response's full thread list always does (every
    thread_id appears in it) -- that would flood every thread's log view
    with unrelated "help" noise. Matching the actual JSON field is precise."""
    now_ms = int(time.time() * 1000)
    start_ms = since_ms if since_ms else now_ms - 2 * 60 * 60 * 1000  # default lookback: 2h
    clauses = []
    if thread_id:
        clauses.append(f'($.thread_id = "{thread_id}")')
    if session_id:
        clauses.append(f'($.session_id = "{session_id}")')
    filter_pattern = "{ " + " || ".join(clauses) + " }" if clauses else None
    deadline = time.monotonic() + 12  # stay well inside this function's 30s timeout
    matched = []
    for group_key, group_name in LOG_GROUPS.items():
        next_token = None
        for _page in range(8):
            if time.monotonic() > deadline:
                break
            kwargs = {"logGroupName": group_name, "startTime": start_ms, "limit": 1000}
            if filter_pattern:
                kwargs["filterPattern"] = filter_pattern
            if next_token:
                kwargs["nextToken"] = next_token
            try:
                resp = _logs_client.filter_log_events(**kwargs)
            except Exception as exc:  # noqa: BLE001 -- surface as one log line, don't fail the whole poll
                matched.append({"ts_ms": now_ms, "log_group": group_key, "event": "_fetch_error",
                                 "error": f"{type(exc).__name__}: {exc}"})
                break
            for ev in resp.get("events", []):
                try:
                    obj = json.loads(ev.get("message", ""))
                except (json.JSONDecodeError, TypeError):
                    continue  # Lambda's own START/END/REPORT lines, or any other non-JSON noise
                if not isinstance(obj, dict):
                    continue
                obj["ts_ms"] = ev.get("timestamp")
                obj["log_group"] = group_key
                obj["event_id"] = ev.get("eventId")
                matched.append(obj)
            next_token = resp.get("nextToken")
            if not next_token:
                break
    matched.sort(key=lambda o: o.get("ts_ms") or 0)
    latest_ms = max((o.get("ts_ms") or 0 for o in matched), default=start_ms)
    return matched[-500:], latest_ms


def _response(status: int, body: dict) -> dict:
    # CORS headers are NOT set here: the Function URL's own CORS config
    # (set once via `aws lambda create-function-url-config --cors`) already
    # adds them to every response, preflight included. Adding a second,
    # conflicting set here produced duplicate Access-Control-Allow-Origin
    # header values -- which curl ignores but every browser's fetch()
    # correctly refuses as invalid, surfacing only as "Failed to fetch"
    # with no further detail. Lesson: let exactly one layer own CORS.
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False),
    }


def handler(event, context):
    started = time.monotonic()
    method = (event.get("requestContext", {}).get("http", {}) or {}).get("method", "POST")
    if method == "OPTIONS":
        # The Function URL's own CORS config answers preflight requests
        # before they ever reach this code; this branch is unreachable in
        # practice but kept as a harmless fallback.
        return _response(200, {})

    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    key_ok = headers.get("x-api-key") == DEMO_API_KEY
    _log("auth_gate", boundary="front_door", method=method, api_key_present="x-api-key" in headers,
         api_key_valid=key_ok)
    if not key_ok:
        return _response(401, {"error": "missing or invalid X-Api-Key header"})

    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        return _response(400, {"error": "body must be JSON"})

    if body.get("action") == "get_logs":
        # Deliberately not run through _log("api_request", ...) below: doing
        # so would make every poll from the Live Logs panel reappear inside
        # the very stream it just fetched, on the next poll.
        logs, latest_ms = _fetch_logs(
            thread_id=body.get("thread_id"), session_id=body.get("session_id"),
            since_ms=body.get("since_ms"),
        )
        return _response(200, {"logs": logs, "latest_ms": latest_ms})

    _log("api_request", boundary="front_door", method=method,
         **{k: v for k, v in body.items() if k not in ("pin",)})

    requested_session_id = body.pop("session_id", None)
    session_id_replaced = False
    # AgentCore requires runtimeSessionId to be 33-128 characters. A caller
    # that pastes a placeholder, a truncated id, or anything malformed would
    # otherwise see a raw botocore ParamValidationError; instead, start a
    # fresh session and say so, exactly as if no session_id had been sent.
    if requested_session_id and 33 <= len(requested_session_id) <= 128:
        session_id = requested_session_id
    else:
        session_id = str(uuid.uuid4())
        session_id_replaced = bool(requested_session_id)

    try:
        agent_response = _client.invoke_agent_runtime(
            agentRuntimeArn=AGENT_RUNTIME_ARN,
            runtimeSessionId=session_id,
            payload=json.dumps(body).encode("utf-8"),
        )
        result = json.loads(agent_response["response"].read())
    except Exception as exc:  # noqa: BLE001 -- surfaced to the caller as a clean JSON error
        _log("api_response", boundary="front_door", session_id=session_id, status=502,
             elapsed_ms=round((time.monotonic() - started) * 1000), error=f"{type(exc).__name__}: {exc}")
        return _response(502, {"error": f"agent runtime call failed: {exc}"})

    result["session_id"] = session_id
    if session_id_replaced:
        result["warning"] = (
            f"The session_id you sent ('{requested_session_id}') was not a valid AgentCore session id "
            "(must be 33-128 characters), so a new session was started instead. Use the session_id in "
            "this response on your next call."
        )
    _log("api_response", boundary="front_door", status=200,
         elapsed_ms=round((time.monotonic() - started) * 1000), **result)
    return _response(200, result)
