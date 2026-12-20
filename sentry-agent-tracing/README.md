# Ticket Triage Agent, traced with Sentry

A small Python agent that reads an IT helpdesk ticket, calls a few tools (device inventory, service status, known fixes, the person's recent tickets) and returns a triage decision: category, priority, likely cause, a first reply to the user and next steps.

It runs on the Gemini API (free tier works) and sends every agent run to Sentry Agent Tracing:

```
invoke_agent Ticket Triage Agent      one trace per ticket
  chat <model>                        added automatically by Sentry's GoogleGenAIIntegration
  execute_tool lookup_device          added by the agent, with arguments, result and errors
  chat <model>
  execute_tool check_service_status
  ...
```

There are two profiles so you can compare traces side by side:

- `baseline` is the first version: whole knowledge base pasted into the system prompt, full device records returned by tools, exact-match asset tags, free-text JSON answers, no step limit to speak of.
- `tuned` is the version after reading the traces: knowledge base served through a search tool (top 3 only), trimmed tool results, asset tags normalised (`LT 42` becomes `LT-0042`), a `submit_triage` tool for the final answer, a 6-step cap and reuse of identical tool calls.

All data is made-up sample data in `helpdesk_agent/data/`. Nothing touches a real system.

## Setup

You need Python 3.9 or newer.

```bash
python -m venv venv
# Windows
venv\Scripts\activate
# macOS or Linux
source venv/bin/activate

pip install -r requirements.txt
```

Copy `.env.example` to `.env` and fill in:

- `SENTRY_DSN`: create a free Sentry account, make a new Python project, and copy the DSN from the setup page (or Settings > Projects > your project > Client Keys).
- `GEMINI_API_KEY`: create a free key in Google AI Studio.
- `GEMINI_MODEL`: a model your free key can use. Check the model list in AI Studio. The default is `gemini-3.5-flash-lite`.

`.env` is in `.gitignore`. Don't commit it and don't paste your keys into the write-up or screenshots.

## Run

Check the Sentry wiring first, without using any Gemini quota:

```bash
python run.py --mock --all
```

The mock model goes through the real google-genai client, so Sentry records the same span types. Its token numbers are rough estimates, so never quote mock runs in the write-up.

Then the real runs:

```bash
python run.py --profile baseline --all
python run.py --profile tuned --all
```

Each run prints the decision for every ticket and a summary table (model calls, tool calls, tool errors, tokens, latency). Use the table to cross-check what Sentry shows.

One ticket only:

```bash
python run.py --profile tuned --ticket TCK-1005
```

The free tier has per-minute limits. The script waits 6 seconds between tickets (`--pause` changes it), and if Gemini answers 429 it waits and retries up to 3 times. Those waits show up in Sentry as failed chat spans, which is worth a mention in the write-up if it happens.

## Scored test on 50 labelled tickets

`helpdesk_agent/data/eval_tickets.json` has 50 made-up tickets written the way people really type them (`LT15`, `pr2`, `lt 56`, one tag that is not in the inventory). Each one lists the right category, the acceptable priority, whether it should be escalated, and the device the agent should find. Some tickets honestly accept two categories or two priorities.

```bash
python eval.py --mock --limit 5          # wiring check, no key needed, numbers are not real
python eval.py --profile baseline        # first version, 50 tickets
python eval.py --profile tuned           # fixed version, 50 tickets
python eval.py --profile tuned --model gemma-4-26b-a4b-it   # open-weight Gemma through the same Gemini API
python eval.py --report                  # side-by-side table from the saved results
```

Results are saved after every ticket in `results/`, so if the free tier's daily limit stops a run, run the same command again later and it carries on.

The score for every ticket also goes onto its agent span in Sentry, so you can filter and chart by it:
`helpdesk.eval.score`, `helpdesk.eval.all_correct`, `helpdesk.eval.category_ok`, `helpdesk.eval.priority_ok`, `helpdesk.eval.escalate_ok`, `helpdesk.eval.device_ok`, `helpdesk.eval.given_category`, `helpdesk.eval.given_priority`.

A security ticket that the agent did not escalate is also sent to Sentry as an issue ("Security ticket not escalated"), grouped per profile, so it can drive an alert.

## Where to look in Sentry

- Dashboards > AI Agents: Overview, Models and Tools tabs. Compare the two pipeline names `helpdesk-triage-baseline` and `helpdesk-triage-tuned`. In Explore > Traces you can also search on `helpdesk.profile`.
- Explore > Traces, then open a trace and use the AI Spans tab.
- Conversations: each ticket and profile is grouped under an id like `TCK-1001-tuned`.
- Tool errors: failing tool calls are marked as errors with `error.type`, so they show in the Tool Errors widget.

Custom attributes on the agent span: `helpdesk.profile`, `helpdesk.ticket_id`, `helpdesk.outcome`, `helpdesk.model_calls`, `helpdesk.tool_calls`, `helpdesk.tool_errors`, `helpdesk.cache_hits`.

## Settings

| Variable | What it does |
|---|---|
| `SENTRY_DSN` | Where traces go. Without it the agent still runs and sends nothing. |
| `GEMINI_API_KEY` | Your Gemini key. |
| `GEMINI_MODEL` | Model name. |
| `GEMINI_THINKING_BUDGET` | Optional cap on thinking tokens, for example `0` or `512`. Try it if traces show many reasoning tokens. Not every model accepts it. |
| `CAPTURE_CONTENT` | `true` records prompts, replies and tool arguments in Sentry. Set `false` for real tickets. |
| `PAUSE_SECONDS` | Wait between tickets. |

## Tests

```bash
pip install pytest
python -m pytest -q tests
```

The offline test runs the mock model with a capture transport and checks the span tree: one `invoke_agent` per ticket, every chat and tool span parented under it, token usage on chat spans, and failing tool calls in the baseline.

## Files

- `run.py`: command line entry point
- `helpdesk_agent/agent.py`: the agent loop and the manual `invoke_agent` and `execute_tool` spans
- `helpdesk_agent/tools.py`: the tools, in baseline and tuned form
- `helpdesk_agent/tracing.py`: `sentry_sdk.init`
- `helpdesk_agent/mock_model.py`: scripted stand-in for Gemini
- `helpdesk_agent/data/`: sample tickets, devices, services and knowledge base
