"""Ticket Triage Agent: reads an IT helpdesk ticket, calls tools, and returns a triage decision.

Tracing layout in Sentry (Agent Tracing):

    invoke_agent Ticket Triage Agent        <- this file, one span per ticket
      chat <model>                          <- Sentry's GoogleGenAIIntegration, automatic
      execute_tool lookup_device            <- this file, one span per tool call
      chat <model>
      execute_tool search_known_fixes
      ...

The model call span is closed before a tool runs, so model latency and tool latency stay separate.
"""

import json
import os
import time

import sentry_sdk
import sentry_sdk.ai
from sentry_sdk.traces import SpanStatus
from google import genai
from google.genai import errors, types

from . import tools as T
from . import scoring

AGENT_NAME = "Ticket Triage Agent"

PRIORITY_RULES = (
    "Priority rules: P1 = security incident or many people cannot work. "
    "P2 = one person cannot work, or a shared device is down. "
    "P3 = degraded but a workaround exists. P4 = question or request."
)

BASELINE_SYSTEM = (
    "You are an IT helpdesk assistant for a small office. Read the ticket, use the tools if they help, "
    "and decide category, priority and next steps.\n"
    + PRIORITY_RULES
    + "\nHere is the full knowledge base so you know every fix:\n"
    + json.dumps(T.KB, indent=2)
    + "\nWhen you are done, reply with ONLY a JSON object with keys: category, priority, summary, "
    "suspected_cause, reply_to_user, next_steps (list), escalate (true/false)."
)

TUNED_SYSTEM = (
    "You triage IT helpdesk tickets for a small office.\n"
    "1. If the ticket names a device, call lookup_device once.\n"
    "2. If it names a service (email, vpn, printing, sharepoint, teams, wifi), call check_service_status once.\n"
    "3. Call search_known_fixes once with a short query.\n"
    "4. Then call submit_triage exactly once. Do not reply in plain text.\n"
    + PRIORITY_RULES
    + "\nSuspected phishing is always security, P1 or P2, escalate true."
)

PROFILES = {
    "baseline": {"system": BASELINE_SYSTEM, "max_steps": 12, "dedupe": False},
    "tuned": {"system": TUNED_SYSTEM, "max_steps": 6, "dedupe": True},
}


def _msg(role, text):
    return [{"role": role, "parts": [{"type": "text", "content": text}]}]


def _ticket_prompt(ticket):
    return f"Ticket {ticket['id']}\nFrom: {ticket['from']}\nSubject: {ticket['subject']}\n\n{ticket['body']}"


def _parse_json_answer(text):
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    return json.loads(text)


class TriageAgent:
    def __init__(self, client, model, profile="tuned", thinking_budget=None, capture_content=True):
        if profile not in PROFILES:
            raise ValueError(f"profile must be one of {list(PROFILES)}")
        self.client = client
        self.model = model
        self.profile = profile
        self.cfg = PROFILES[profile]
        self.capture_content = capture_content
        self.decls = T.declarations(profile)
        config = dict(
            system_instruction=self.cfg["system"],
            tools=[types.Tool(function_declarations=self.decls)],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        if thinking_budget is not None:
            config["thinking_config"] = types.ThinkingConfig(thinking_budget=thinking_budget)
        self.config = types.GenerateContentConfig(**config)

    # ------------------------------------------------------------ tool execution

    def _run_tool(self, call, cache, stats):
        name = call.name
        args = dict(call.args or {})
        key = name + json.dumps(args, sort_keys=True)
        with sentry_sdk.start_span(
            name=f"execute_tool {name}",
            attributes={
                "sentry.op": "gen_ai.execute_tool",
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": name,
                "gen_ai.agent.name": AGENT_NAME,
                "gen_ai.pipeline.name": f"helpdesk-triage-{self.profile}",
                "gen_ai.tool.description": (T.FUNCTIONS.get(name).__doc__ if name in T.FUNCTIONS else "unknown tool"),
                "gen_ai.tool.call.arguments": json.dumps(args),
            },
        ) as span:
            stats["tool_calls"] += 1
            if self.cfg["dedupe"] and key in cache:
                span.set_attribute("helpdesk.tool.cache_hit", True)
                stats["cache_hits"] += 1
                result = {"note": "Same call already made in this ticket; reusing the earlier result.", **cache[key]}
                span.set_attribute("gen_ai.tool.call.result", json.dumps(result))
                return result
            fn = T.FUNCTIONS.get(name)
            try:
                if fn is None:
                    raise T.ToolError(f"No tool named {name}")
                result = fn(**args, profile=self.profile)
            except (T.ToolError, TypeError) as exc:
                stats["tool_errors"] += 1
                span.status = SpanStatus.ERROR
                span.set_attribute("error.type", type(exc).__name__)
                result = {"error": str(exc)}
                span.set_attribute("gen_ai.tool.call.result", json.dumps(result))
                return result
            cache[key] = result
            if name == "lookup_device" and result.get("asset_tag") and result.get("found", True):
                stats.setdefault("devices_found", []).append(result["asset_tag"])
            span.set_attribute("gen_ai.tool.call.result", json.dumps(result))
            span.set_attribute("helpdesk.tool.result_chars", len(json.dumps(result)))
            return result

    # ------------------------------------------------------------ model call

    def _call_model(self, contents, stats, attempts=3):
        """Call Gemini. On a free-tier rate limit (HTTP 429), wait and try again a few times.
        Each failed attempt still shows up in Sentry as a chat span with an error."""
        for attempt in range(attempts):
            try:
                return self.client.models.generate_content(model=self.model, contents=contents, config=self.config)
            except errors.APIError as exc:
                if getattr(exc, "code", None) != 429 or attempt == attempts - 1:
                    if getattr(exc, "code", None) == 429:
                        return None
                    raise
                stats["rate_limit_waits"] = stats.get("rate_limit_waits", 0) + 1
                time.sleep(20 * (attempt + 1))
        return None

    # ------------------------------------------------------------ agent loop

    def triage(self, ticket, run_label=None):
        """Run the agent on one ticket. Returns (decision dict or None, stats dict).

        If the ticket carries an "expected" answer (the labelled eval set), the decision is scored
        and the score is written onto the agent span, so Sentry can filter and chart by it."""
        # A fresh scope per ticket, so the agent name reaches the automatic chat spans too
        # and the conversation id does not leak into the next ticket.
        with sentry_sdk.isolation_scope():
            sentry_sdk.new_trace()  # one trace per ticket
            sentry_sdk.set_attribute("gen_ai.agent.name", AGENT_NAME)
            return self._triage(ticket, run_label)

    def _triage(self, ticket, run_label=None):
        stats = {"ticket": ticket["id"], "profile": self.profile, "model_calls": 0, "tool_calls": 0,
                 "tool_errors": 0, "cache_hits": 0, "input_tokens": 0, "output_tokens": 0,
                 "reasoning_tokens": 0, "outcome": "unfinished"}
        started = time.perf_counter()
        prompt = _ticket_prompt(ticket)
        contents = [types.Content(role="user", parts=[types.Part(text=prompt)])]
        cache = {}
        decision = None
        json_retry_used = False
        nudge_used = False

        # Group every run on the same ticket in Sentry's Conversations view.
        conv = f"{ticket['id']}-{self.profile}" + (f"-{run_label}" if run_label else "")
        sentry_sdk.ai.set_conversation_id(conv)

        attrs = {
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": AGENT_NAME,
            "gen_ai.pipeline.name": f"helpdesk-triage-{self.profile}",
            "gen_ai.request.model": self.model,
            "helpdesk.profile": self.profile,
            "helpdesk.ticket_id": ticket["id"],
            "gen_ai.tool.definitions": json.dumps(self.decls),
        }
        if self.capture_content:
            attrs["gen_ai.system_instructions"] = self.cfg["system"]
            attrs["gen_ai.input.messages"] = json.dumps(_msg("user", prompt))

        with sentry_sdk.start_span(name=f"invoke_agent {AGENT_NAME}", attributes=attrs) as agent_span:
            for step in range(1, self.cfg["max_steps"] + 1):
                response = self._call_model(contents, stats)
                if response is None:
                    stats["outcome"] = "rate_limited"
                    break
                stats["model_calls"] += 1
                usage = getattr(response, "usage_metadata", None)
                if usage is not None:
                    stats["input_tokens"] += usage.prompt_token_count or 0
                    stats["output_tokens"] += (usage.candidates_token_count or 0)
                    stats["reasoning_tokens"] += getattr(usage, "thoughts_token_count", 0) or 0

                candidate = response.candidates[0] if response.candidates else None
                parts = (candidate.content.parts if candidate and candidate.content and candidate.content.parts else [])
                calls = [p.function_call for p in parts if getattr(p, "function_call", None)]
                if candidate and candidate.content:
                    contents.append(candidate.content)

                if calls:
                    reply_parts = []
                    for call in calls:
                        result = self._run_tool(call, cache, stats)
                        if call.name == "submit_triage" and "error" not in result:
                            decision = result
                        reply_parts.append(types.Part.from_function_response(name=call.name, response=result))
                    if decision is not None:
                        stats["outcome"] = "submitted"
                        break
                    contents.append(types.Content(role="user", parts=reply_parts))
                    continue

                # The model answered in plain text.
                text = "".join(p.text for p in parts if getattr(p, "text", None))
                if self.profile == "baseline":
                    try:
                        decision = _parse_json_answer(text)
                        stats["outcome"] = "json_text"
                        break
                    except (json.JSONDecodeError, ValueError):
                        if json_retry_used:
                            stats["outcome"] = "bad_json"
                            break
                        json_retry_used = True
                        stats["json_retries"] = stats.get("json_retries", 0) + 1
                        contents.append(types.Content(role="user", parts=[types.Part(
                            text="Your last answer was not valid JSON. Reply with only the JSON object.")]))
                        continue
                else:
                    if nudge_used:
                        stats["outcome"] = "no_submit"
                        break
                    nudge_used = True
                    contents.append(types.Content(role="user", parts=[types.Part(
                        text="Call submit_triage now with your decision.")]))
                    continue
            else:
                stats["outcome"] = "max_steps"

            stats["latency_s"] = round(time.perf_counter() - started, 2)
            agent_span.set_attributes({
                "helpdesk.outcome": stats["outcome"],
                "helpdesk.model_calls": stats["model_calls"],
                "helpdesk.tool_calls": stats["tool_calls"],
                "helpdesk.tool_errors": stats["tool_errors"],
                "helpdesk.cache_hits": stats["cache_hits"],
            })
            expected = ticket.get("expected")
            if expected:
                graded = scoring.score(decision, expected, stats.get("devices_found", []))
                stats["eval"] = graded
                c = graded["checks"]
                agent_span.set_attributes({
                    "helpdesk.eval.score": graded["score"],
                    "helpdesk.eval.all_correct": graded["all_correct"],
                    "helpdesk.eval.category_ok": bool(c["category"]),
                    "helpdesk.eval.priority_ok": bool(c["priority"]),
                    "helpdesk.eval.expected_category": "/".join(expected["category"]),
                    "helpdesk.eval.given_category": graded["category_given"] or "none",
                    "helpdesk.eval.given_priority": graded["priority_given"] or "none",
                })
                if c["escalate"] is not None:
                    agent_span.set_attribute("helpdesk.eval.escalate_ok", c["escalate"])
                if c["device"] is not None:
                    agent_span.set_attribute("helpdesk.eval.device_ok", c["device"])
                # A security ticket that was not escalated is the mistake that matters most on a real
                # helpdesk, so it is also raised as a Sentry issue (one issue, many events).
                if expected.get("escalate") is True and "security" in expected["category"] and c["escalate"] is False:
                    with sentry_sdk.new_scope() as scope:
                        scope.set_tag("helpdesk.profile", self.profile)
                        scope.set_tag("helpdesk.ticket_id", ticket["id"])
                        scope.set_tag("gen_ai.request.model", self.model)
                        scope.fingerprint = ["security-ticket-not-escalated", self.profile]
                        sentry_sdk.capture_message("Security ticket not escalated", level="warning")
            if decision is not None and self.capture_content:
                agent_span.set_attribute("gen_ai.output.messages", json.dumps(_msg("assistant", json.dumps(decision))))
            if decision is None:
                agent_span.status = SpanStatus.ERROR
                agent_span.set_attribute("error.type", stats["outcome"])
        return decision, stats


def make_client(mock=False):
    if mock:
        from .mock_model import make_mock_client
        return make_mock_client()
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key:
        raise SystemExit("Set GEMINI_API_KEY in your .env file (see .env.example), or run with --mock.")
    return genai.Client(api_key=key)
