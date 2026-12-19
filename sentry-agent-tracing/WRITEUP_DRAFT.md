---
title: My helpdesk triage agent looked fine until I traced it with Sentry
published: false
tags: devchallenge, sentrychallenge, ai, python
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02).*

<!--
BEFORE YOU PUBLISH
1. The numbers below come from the runs on 19 December 2026 (Sentry project ticket-triage-agent). If you run again, update them.
2. Replace the remaining [FILL: ...] items: demo video, GitHub link (or delete that section), screenshots, and "What I'd do next".
3. Read the "surprised me" sentence and reword it in your own words if you like.
4. Screenshots: the mock run also sits under helpdesk-triage-tuned as model "mock-gemini". Filter to gemini-3.5-flash-lite, or the tuned numbers will include fake tokens. Crop out your DSN and keys.
5. Delete this comment block.
Check the challenge page for the exact submission template and tags before you post.
-->

## What I Built

A Ticket Triage Agent for a small office IT helpdesk. You give it a support ticket ("Outlook keeps asking for my password, laptop is LT 42") and it works out what's going on before a person picks it up.

It has four tools:

- `lookup_device`: finds the laptop or printer in the asset inventory
- `check_service_status`: checks email, VPN, SharePoint, Teams, printing and Wi-Fi
- `search_known_fixes`: searches the internal knowledge base
- `get_user_recent_tickets`: shows other tickets from the same person, to spot repeat problems

At the end it returns a category, a priority from P1 to P4, the likely cause, a short first reply to the user and the next steps. Suspected phishing always goes to security and gets escalated.

I picked helpdesk triage because it's the kind of IT work I know. Most of the time on a ticket goes on gathering context: which device, is the service down for everyone, have we fixed this before. An agent can do that part.

It runs on the Gemini API (`gemini-3.5-flash-lite`) on the free tier, in Python. The data is made-up sample data: six tickets, five devices, six services and 20 knowledge base articles.

## Demo

[FILL: video link]

The video shows the agent triaging the six sample tickets, then the same runs in Sentry: the AI Agents dashboard, one trace opened in the AI Spans view, and the Conversations view.

## Code

[FILL: GitHub link, or delete this section]

## How I Traced My Agent with Sentry

The model calls were the easy part. Sentry's `GoogleGenAIIntegration` patches `generate_content`, so every Gemini call becomes a `chat` span with the model, the tokens, the finish reason and the tool calls the model asked for.

```python
sentry_sdk.init(
    dsn=os.environ.get("SENTRY_DSN"),
    traces_sample_rate=1.0,
    data_collection={"gen_ai": {"inputs": True, "outputs": True}},
    integrations=[GoogleGenAIIntegration()],
)
```

I run the agent loop myself instead of using Gemini's automatic function calling, so I added the other two span types by hand. One `invoke_agent` span wraps each ticket. Each tool run gets its own `execute_tool` span, which I start after the model's chat span has closed, so model time and tool time don't get mixed up.

```python
with sentry_sdk.start_span(
    name=f"execute_tool {name}",
    attributes={
        "sentry.op": "gen_ai.execute_tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": name,
        "gen_ai.agent.name": AGENT_NAME,
        "gen_ai.tool.call.arguments": json.dumps(args),
    },
) as span:
    ...
    if failed:
        span.status = SpanStatus.ERROR
        span.set_attribute("error.type", type(exc).__name__)
```

A few smaller things made the traces easier to read:

- `sentry_sdk.new_trace()` per ticket, so each ticket is its own trace instead of one long one.
- `sentry_sdk.ai.set_conversation_id()` with the ticket id, so every run on a ticket groups together in Conversations.
- `gen_ai.agent.name` set on the scope, so the automatic chat spans carry the agent name too.
- My own attributes on the agent span: profile, ticket id, outcome, number of model calls, tool calls and tool errors.

I kept the first version of the agent as a `baseline` profile and the fixed one as `tuned`, with different pipeline names. That way both sets of traces sit in the same dashboard and I can compare them directly.

## What the Traces Showed

I ran all six tickets through the first version and opened the AI Agents dashboard. The answers looked reasonable. The traces didn't.

**The system prompt was most of the bill.** My first version pasted the whole knowledge base into the system prompt "so the model knows every fix". Every chat span carried it, on every step of every ticket. The first call on each ticket came in at about 1,950 input tokens, for a ticket that is two sentences long. Across all baseline chat spans the average was 2,170.

Fix: the knowledge base now sits behind `search_known_fixes`, which returns the top three matches only. The first call dropped to about 670 tokens, and the average per call went to 876.

**`LT 42` is not `LT-0042`.** People don't type asset tags the way the inventory stores them. The baseline `lookup_device` did an exact match, so the Tool Errors widget lit up on two of the six tickets. The AI Spans view showed what the model sent: `lt-0117` for TCK-1002 and `LT-7` for TCK-1006. Gemini actually got "LT 42" right on its own and asked for `LT-0042`. It just didn't know the inventory pads tags to four digits or that it's case sensitive.

What I didn't expect: after the error it never tried again. It wrote the triage anyway, with no device details, and the final answer gave no sign anything had gone wrong. Without the trace I'd have had no idea.

Fix: the tool normalises the tag before looking it up (`LT-7` becomes `LT-0007`), and returns a plain "not found, carry on without it" instead of raising. Tool errors on the tuned run: 0.

**Tool results grew the conversation.** The device record came back with its full repair history, and the search tool returned every match in full. Those results go back to the model on the next step, so the second call always cost more than the first. On TCK-1001 the input went from 1,951 tokens on the first call to 2,799 on the second.

Fix: trimmed results. The device tool returns six fields and the last two history entries. The same ticket on the tuned profile went from 676 to 1,239.

**Free-text JSON.** The first version asked the model to "reply with ONLY a JSON object". It worked every time: six tickets, six answers my parser read, no retries. The retry path was still sitting there, waiting to cost an extra chat span the day the model wraps its answer in a code fence.

Fix: a `submit_triage` tool with a schema, including an enum for the priority. The model calls it once at the end and I validate the arguments in the tool.

**The step limit never came into play.** I expected the baseline to wander. It didn't: every ticket took exactly two model calls, in both versions, because Gemini asked for all the tools it wanted in a single turn. The tuned version still caps the loop at 6 steps and reuses the result when the model repeats an identical tool call, but in this run there were no repeats to reuse. I'm keeping both as guardrails, not as wins.

One number went the "wrong" way. Tool calls doubled, from 10 to 20. The tuned prompt tells the model to check the device, the service and the knowledge base once each, and `submit_triage` counts as a tool call too (six of the 20). Tool calls are cheap here; model calls and tokens are what cost money.

Before and after, across the same six tickets:

| | Baseline | Tuned |
|---|---|---|
| Model calls | 12 | 12 |
| Tool calls | 10 | 20 |
| Tool errors | 2 | 0 |
| Input tokens | 26,034 | 10,515 |
| Output tokens | 1,707 | 1,435 |
| Total latency | 16.1 s | 14.6 s |
| Estimated cost (from Sentry) | $0.0121 | $0.0067 |

I ran this on Gemini's free tier, so it cost me nothing. The cost row is Sentry's estimate at paid prices, which is what it would cost on a paid key. That's 60% fewer input tokens and roughly 45% less cost for the same six tickets.

The tuned prompt also has a phishing rule the baseline didn't. The baseline gave the phishing ticket (TCK-1005) P2 and didn't escalate it; the tuned version gave it P1 and escalated. That one is a prompt fix, not something the traces found, but it's the change I'd care about most on a real helpdesk.

The part that surprised me most: the baseline still called `search_known_fixes` on five of the six tickets, even though the whole knowledge base was already in its prompt. I was paying for the same articles twice.

## Traces and Screenshots

<!-- Suggested screenshots. Crop out your DSN, org name if you want, and any keys. Filter the tuned pipeline to model gemini-3.5-flash-lite so the mock run doesn't show. -->

1. AI Agents dashboard, Overview tab, baseline and tuned side by side. [FILL: screenshot]
2. A baseline trace in the AI Spans view, showing the failed `lookup_device` call (TCK-1002 or TCK-1006). [FILL: screenshot]
3. The same ticket on the tuned profile: no tool error, smaller input tokens. [FILL: screenshot]
4. The Tools tab, with the error counts per tool. [FILL: screenshot]
5. The Conversations view for one ticket. [FILL: screenshot]

## Bonus

- **Broken tool calls:** the asset tag problem above came straight from the Tool Errors widget, and the AI Spans view showed the model quietly carrying on without the device.
- **Wasted tokens:** the knowledge base in the system prompt, searched again anyway, plus the untrimmed tool results.
- **Conversations:** every ticket and profile is grouped by conversation id, so you can read one ticket's whole run as a chat.

What I'd do next: [FILL or delete: for example, run it on a week of real, anonymised tickets with `CAPTURE_CONTENT=false`, or set an alert when a run goes over a token budget].
