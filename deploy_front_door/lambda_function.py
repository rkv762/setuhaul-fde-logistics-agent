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
Response adds "session_id": pass it back on the next call in the same
conversation so it lands on the same per-session database in AgentCore.
"""

import json
import os
import time
import uuid

import boto3

AGENT_RUNTIME_ARN = os.environ["AGENT_RUNTIME_ARN"]
DEMO_API_KEY = os.environ["DEMO_API_KEY"]
REGION = os.environ.get("AWS_REGION", "ap-southeast-2")

_client = boto3.client("bedrock-agentcore", region_name=REGION)


def _log(kind: str, **fields) -> None:
    """One structured JSON line per event, straight to stdout -- Lambda
    captures stdout to this function's own CloudWatch log group with no
    extra setup. Mirrors the "event" tagging convention of
    src/setuhaul/applog.py (the AgentCore side) so both log groups can be
    filtered the same way, but kept self-contained here since this Lambda
    is deployed as its own package, separate from that one. Never pass the
    X-Api-Key value or a PIN into this."""
    print(json.dumps({"event": kind, **fields}, ensure_ascii=False, default=str))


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
