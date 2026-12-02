"""Structured, single-line JSON logging for this project's own observability.

Why this exists: AgentCore's own framework logger ("bedrock_agentcore.app")
already writes one JSON line per invocation to CloudWatch, but it only says
"Invocation completed successfully (0.064s)" -- it has no idea what the
request actually was, whether the rule-based parser or the LLM fallback
answered it, which tool calls ran, or whether a driver's login succeeded.
This module adds one more named logger ("setuhaul") that writes the same
kind of JSON line, into the SAME log stream (both go to stdout, which the
AgentCore runtime captures to the one CloudWatch log group), for every
event this project's own instrumentation cares about:

  api_request / api_response   -- every call that reaches agentcore_app.py
  auth_login / auth_gate       -- every driver login and every auth check
  nlu_parse                    -- what the rule-based parser (nlu.py) found
  llm_call_start / llm_call_result -- the actual LLM HTTP call (the only
                                       place in this project that happens)
  chat_message                 -- every driver/agent chat turn
  tool_call                    -- every state-changing business action
                                   (hold/confirm/release/escalate/approve/
                                   reject), piggybacked on db.audit() so
                                   every existing call site gets this for
                                   free, plus feasibility searches

Each line is tagged with "event" so CloudWatch Logs Insights can filter on
it, e.g.: fields @timestamp, event, action | filter event = "tool_call"

Never pass a PIN, the demo X-Api-Key, or the OpenRouter key into `event()`
-- these are driver/operational logs, not a place to echo secrets.
"""

from __future__ import annotations

import json
import logging
import sys
import time

_logger = logging.getLogger("setuhaul")
if not _logger.handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    _logger.addHandler(_handler)
    _logger.setLevel(logging.INFO)
    _logger.propagate = False  # don't also hand these to the root logger / framework handler


def event(kind: str, **fields) -> None:
    """Emit one structured JSON log line. `kind` is a short, stable tag
    (e.g. "tool_call", "auth_login") so the same kind of event can be
    filtered on across every invocation and every session."""
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "event": kind,
        **fields,
    }
    _logger.info(json.dumps(record, ensure_ascii=False, default=str))
