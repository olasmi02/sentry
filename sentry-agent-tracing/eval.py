"""Scored test: run the agent on the 50 labelled tickets and check every answer.

Each ticket in helpdesk_agent/data/eval_tickets.json lists the right category, priority,
whether it should be escalated, and the device the agent should find. The score for every
ticket is also written onto its trace in Sentry (helpdesk.eval.* attributes).

Examples:
    python eval.py --mock --limit 5                     # check the wiring, no key needed
    python eval.py --profile baseline                   # 50 tickets, first version
    python eval.py --profile tuned                      # 50 tickets, fixed version
    python eval.py --profile tuned --model gemma-4-26b-a4b-it
    python eval.py --report                             # print the comparison from saved results

Results are saved after every ticket in results/, so if the free tier runs out you can run
the same command again later and it carries on where it stopped.
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from run import load_dotenv

RESULTS = Path("results")


def _file(model, profile):
    return RESULTS / f"eval_{model.replace('/', '_')}_{profile}.json"


def _load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def summarise(rows):
    n = len(rows)
    if not n:
        return None
    def rate(key):
        vals = [r["eval"]["checks"][key] for r in rows if r["eval"]["checks"][key] is not None]
        return (sum(vals), len(vals))
    tot = lambda k: sum(r.get(k, 0) or 0 for r in rows)
    sec = [r for r in rows if r["expected"].get("escalate") is True and "security" in r["expected"]["category"]]
    return {
        "tickets": n,
        "all_correct": sum(r["eval"]["all_correct"] for r in rows),
        "finished": rate("finished"),
        "category": rate("category"),
        "priority": rate("priority"),
        "escalate": rate("escalate"),
        "device": rate("device"),
        "security_escalated": (sum(bool(r["eval"]["checks"]["escalate"]) for r in sec), len(sec)),
        "model_calls": tot("model_calls"),
        "tool_calls": tot("tool_calls"),
        "tool_errors": tot("tool_errors"),
        "input_tokens": tot("input_tokens"),
        "output_tokens": tot("output_tokens"),
        "latency_s": round(tot("latency_s"), 1),
        "rate_limited": sum(r["outcome"] == "rate_limited" for r in rows),
    }


def report():
    files = sorted(RESULTS.glob("eval_*.json"))
    if not files:
        sys.exit("No results yet. Run eval.py first.")
    sums = {f.stem[5:]: summarise(_load(f)) for f in files}
    sums = {k: v for k, v in sums.items() if v}
    keys = ["tickets", "all_correct", "finished", "category", "priority", "escalate", "device",
            "security_escalated", "model_calls", "tool_calls", "tool_errors", "input_tokens",
            "output_tokens", "latency_s", "rate_limited"]
    fmt = lambda v: f"{v[0]}/{v[1]}" if isinstance(v, tuple) else str(v)
    names = list(sums)
    width = max(22, *(len(n) + 2 for n in names))
    print("".ljust(20) + "".join(n.rjust(width) for n in names))
    for k in keys:
        print(k.ljust(20) + "".join(fmt(sums[n][k]).rjust(width) for n in names))
    (RESULTS / "summary.json").write_text(json.dumps(sums, indent=2, default=list), encoding="utf-8")
    print(f"\nSaved {RESULTS / 'summary.json'}")


def main(argv=None):
    load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", choices=["baseline", "tuned"], default="tuned")
    ap.add_argument("--model", default=os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    ap.add_argument("--mock", action="store_true", help="scripted mock model, no key needed (numbers are NOT real)")
    ap.add_argument("--limit", type=int, default=0, help="only the first N tickets")
    ap.add_argument("--pause", type=float, default=float(os.environ.get("PAUSE_SECONDS", "6")))
    ap.add_argument("--fresh", action="store_true", help="ignore saved results and start again")
    ap.add_argument("--report", action="store_true", help="print the comparison table from saved results")
    args = ap.parse_args(argv)
    if args.report:
        return report()

    import sentry_sdk
    from helpdesk_agent.agent import TriageAgent, make_client
    from helpdesk_agent.tools import EVAL_TICKETS
    from helpdesk_agent.tracing import init_sentry

    model = "mock-gemini" if args.mock else args.model
    capture = os.environ.get("CAPTURE_CONTENT", "true").lower() != "false"
    init_sentry(capture_content=capture)
    budget = os.environ.get("GEMINI_THINKING_BUDGET")
    agent = TriageAgent(make_client(mock=args.mock), model, profile=args.profile,
                        thinking_budget=int(budget) if budget else None, capture_content=capture)

    RESULTS.mkdir(exist_ok=True)
    out = _file(model, args.profile)
    rows = [] if args.fresh else _load(out)
    done = {r["ticket"] for r in rows if r["outcome"] != "rate_limited"}
    rows = [r for r in rows if r["ticket"] in done]
    tickets = EVAL_TICKETS[: args.limit] if args.limit else EVAL_TICKETS
    todo = [t for t in tickets if t["id"] not in done]
    print(f"{model} / {args.profile}: {len(done)} already done, {len(todo)} to run")

    run_label = "eval-" + model.split("-")[0]
    for i, t in enumerate(todo):
        if i and not args.mock:
            time.sleep(args.pause)
        decision, stats = agent.triage(t, run_label=run_label)
        stats["expected"] = t["expected"]
        stats["decision"] = decision
        rows.append(stats)
        out.write_text(json.dumps(rows, indent=2), encoding="utf-8")
        g = stats["eval"]
        mark = "ok " if g["all_correct"] else "BAD"
        print(f"{mark} {t['id']}  cat={g['category_given']}  pri={g['priority_given']}  "
              f"esc={g['escalate_given']}  score={g['score']}  tools={stats['tool_calls']} errors={stats['tool_errors']}  "
              f"{stats['outcome']}")
        if stats["outcome"] == "rate_limited":
            print("Gemini's free tier limit was reached. Run the same command again later to carry on.")
            break

    sentry_sdk.flush()
    s = summarise(rows)
    print(f"\n{model} / {args.profile}: {s['all_correct']}/{s['tickets']} tickets fully correct")
    for k in ("category", "priority", "escalate", "device", "security_escalated"):
        print(f"  {k:<20}{s[k][0]}/{s[k][1]}")
    print(f"  tool errors {s['tool_errors']}, input tokens {s['input_tokens']}, latency {s['latency_s']} s")


if __name__ == "__main__":
    main()
