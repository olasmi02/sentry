"""Run the Ticket Triage Agent on the sample tickets.

Examples:
    python run.py --profile baseline --all
    python run.py --profile tuned --all
    python run.py --profile tuned --ticket TCK-1001
    python run.py --mock --all          # no Gemini key needed, checks the Sentry wiring
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path


def load_dotenv(path=".env"):
    """Tiny .env reader so there is no extra dependency. Existing environment values win."""
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main(argv=None):
    load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", choices=["baseline", "tuned"], default="tuned")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--ticket", help="ticket id, for example TCK-1001")
    g.add_argument("--all", action="store_true", help="run every sample ticket")
    ap.add_argument("--mock", action="store_true", help="use the scripted mock model instead of Gemini")
    ap.add_argument("--model", default=os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    ap.add_argument("--pause", type=float, default=float(os.environ.get("PAUSE_SECONDS", "6")),
                    help="seconds to wait between tickets, to stay inside the free tier's per-minute limit")
    args = ap.parse_args(argv)

    import sentry_sdk
    from helpdesk_agent.agent import TriageAgent, make_client
    from helpdesk_agent.tools import TICKETS
    from helpdesk_agent.tracing import init_sentry

    capture = os.environ.get("CAPTURE_CONTENT", "true").lower() != "false"
    init_sentry(capture_content=capture)
    budget = os.environ.get("GEMINI_THINKING_BUDGET")
    agent = TriageAgent(make_client(mock=args.mock), "mock-gemini" if args.mock else args.model,
                        profile=args.profile, thinking_budget=int(budget) if budget else None,
                        capture_content=capture)

    tickets = TICKETS if args.all else [t for t in TICKETS if t["id"] == (args.ticket or "TCK-1001")]
    if not tickets:
        sys.exit(f"No ticket called {args.ticket}")

    rows = []
    for i, t in enumerate(tickets):
        if i and not args.mock:
            time.sleep(args.pause)
        decision, stats = agent.triage(t)
        rows.append(stats)
        print(f"\n=== {t['id']}  {t['subject']}  [{args.profile}]")
        print(json.dumps(decision, indent=2) if decision else f"No decision ({stats['outcome']})")
        print("stats:", json.dumps(stats))

    sentry_sdk.flush()
    keys = ["model_calls", "tool_calls", "tool_errors", "input_tokens", "output_tokens", "reasoning_tokens", "latency_s"]
    print("\nSummary (local counts; check them against Sentry's AI Agents dashboard):")
    print("ticket     " + " ".join(f"{k:>16}" for k in keys) + "  outcome")
    for r in rows:
        print(f"{r['ticket']:<10} " + " ".join(f"{r.get(k, 0):>16}" for k in keys) + f"  {r['outcome']}")
    tot = {k: round(sum(r.get(k, 0) for r in rows), 2) for k in keys}
    print(f"{'TOTAL':<10} " + " ".join(f"{tot[k]:>16}" for k in keys))


if __name__ == "__main__":
    main()
