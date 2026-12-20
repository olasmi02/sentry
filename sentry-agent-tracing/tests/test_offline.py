"""Offline test: runs the agent on the mock model and checks the spans Sentry would receive.

No network, no keys. Run with:  python -m pytest -q   (or: python tests/test_offline.py)
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import sentry_sdk
from sentry_sdk.transport import Transport

from helpdesk_agent.agent import TriageAgent, make_client
from helpdesk_agent.tools import TICKETS, normalise_asset_tag, lookup_device
from helpdesk_agent.tracing import init_sentry


class CaptureTransport(Transport):
    def __init__(self, options=None):
        super().__init__(options)
        self.envelopes = []

    def capture_envelope(self, envelope):
        self.envelopes.append(envelope)

    def flush(self, timeout=None, callback=None):
        return None

    def kill(self):
        return None


def _spans(transport):
    out = []
    for env in transport.envelopes:
        for item in env.items:
            payload = item.payload.json if item.payload.json is not None else json.loads(item.payload.get_bytes())
            if item.type == "span":
                out.extend(payload.get("items", []))
            elif item.type == "transaction":
                out.append(payload)
                out.extend(payload.get("spans", []))
    return out


def _attr(span, key):
    a = span.get("attributes") or span.get("data") or {}
    v = a.get(key)
    return v.get("value") if isinstance(v, dict) and "value" in v else v


def run(profile):
    transport = CaptureTransport()
    init_sentry(transport=transport, dsn="https://public@o0.ingest.sentry.io/0")
    agent = TriageAgent(make_client(mock=True), "mock-gemini", profile=profile)
    results = [agent.triage(t) for t in TICKETS]
    sentry_sdk.flush()
    return results, _spans(transport)


def test_normalise_asset_tag():
    assert normalise_asset_tag("LT 42") == "LT-0042"
    assert normalise_asset_tag("lt-0117") == "LT-0117"
    assert normalise_asset_tag("Lt7") == "LT-0007"
    assert normalise_asset_tag("laptop") is None
    assert lookup_device("LT 42")["found"] is True


def test_tuned_spans():
    results, spans = run("tuned")
    assert all(d is not None for d, _ in results)
    ops = [_attr(s, "sentry.op") or s.get("op") for s in spans]
    assert ops.count("gen_ai.invoke_agent") == len(TICKETS)
    assert ops.count("gen_ai.chat") == sum(st["model_calls"] for _, st in results)
    assert ops.count("gen_ai.execute_tool") == sum(st["tool_calls"] for _, st in results)
    chat = [s for s in spans if (_attr(s, "sentry.op") or s.get("op")) == "gen_ai.chat"]
    assert all(_attr(s, "gen_ai.usage.input_tokens") for s in chat)
    agent_ids = {s["span_id"] for s in spans if (_attr(s, "sentry.op") or s.get("op")) == "gen_ai.invoke_agent"}
    assert all(s.get("parent_span_id") in agent_ids for s in chat)
    return spans


def test_baseline_has_tool_errors():
    results, spans = run("baseline")
    errs = [s for s in spans if (_attr(s, "sentry.op") or s.get("op")) == "gen_ai.execute_tool" and _attr(s, "error.type")]
    assert errs, "baseline should show failing tool calls for tags like 'LT 42'"


if __name__ == "__main__":
    test_normalise_asset_tag()
    spans = test_tuned_spans()
    test_baseline_has_tool_errors()
    first = spans[:6]
    for s in first:
        print(s.get("name"), "|", _attr(s, "sentry.op"), "| agent:", _attr(s, "gen_ai.agent.name"),
              "| conv:", _attr(s, "gen_ai.conversation.id"), "| in:", _attr(s, "gen_ai.usage.input_tokens"))
    print("all offline checks passed")


def test_eval_scores_on_spans():
    """The labelled tickets get a score on the agent span, and a missed security escalation becomes an issue."""
    from helpdesk_agent.tools import EVAL_TICKETS
    transport = CaptureTransport()
    init_sentry(transport=transport, dsn="https://public@o0.ingest.sentry.io/0")
    agent = TriageAgent(make_client(mock=True), "mock-gemini", profile="tuned")
    sec = [t for t in EVAL_TICKETS if t["expected"]["escalate"] is True and "security" in t["expected"]["category"]]
    for t in EVAL_TICKETS[:3] + sec[:1]:
        _, stats = agent.triage(t, run_label="test")
        assert "score" in stats["eval"]
        assert "expected" not in json.dumps(stats.get("decision") or {})
    sentry_sdk.flush()
    spans = _spans(transport)
    agents = [s for s in spans if (_attr(s, "sentry.op") or s.get("op")) == "gen_ai.invoke_agent"]
    assert all(_attr(s, "helpdesk.eval.score") is not None for s in agents)
    events = [item.payload.json for env in transport.envelopes for item in env.items if item.type == "event"]
    assert any((e or {}).get("message") == "Security ticket not escalated" or
               ((e or {}).get("logentry") or {}).get("message") == "Security ticket not escalated" for e in events)


def test_eval_tickets_are_well_formed():
    from helpdesk_agent.tools import EVAL_TICKETS, ASSETS
    from helpdesk_agent.scoring import CATEGORIES
    assert len(EVAL_TICKETS) == 50
    assert len({t["id"] for t in EVAL_TICKETS}) == 50
    for t in EVAL_TICKETS:
        e = t["expected"]
        assert set(e["category"]) <= set(CATEGORIES)
        assert set(e["priority"]) <= {"P1", "P2", "P3", "P4"}
        assert e["device"] is None or e["device"] in ASSETS
