---
title: My helpdesk triage agent looked fine until I traced it with Sentry
published: false
tags: devchallenge, sentrychallenge, ai, python
---

*This is a submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02).*

<!--
BEFORE YOU PUBLISH
1. Replace every [FILL: ...] with numbers from your own Sentry dashboard and run summary.
2. Read every [CHECK: ...] and keep the sentence only if your traces show it. Delete it otherwise.
3. Add your screenshots and demo video link.
4. Delete this comment block.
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

It runs on the Gemini API ([FILL: model name]) on the free tier, in Python. The data is made-up sample data: six tickets, five devices, six services and 20 knowledge base articles.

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

**The system prompt was most of the bill.** My first version pasted the whole knowledge base into the system prompt "so the model knows every fix". Every chat span carried it, on every step of every ticket. [FILL: average input tokens per chat span, baseline] input tokens per call, for a ticket that is two sentences long.

Fix: the knowledge base now sits behind `search_known_fixes`, which returns the top three matches only. Average input tokens per call went to [FILL: tuned number].

**`LT 42` is not `LT-0042`.** People don't type asset tags the way the inventory stores them. The baseline `lookup_device` did an exact match, so the Tool Errors widget lit up on [FILL: number] of the six tickets. The AI Spans view showed the pattern: the model tried `LT 42`, got an error, tried `LT42`, got another error, then [CHECK: guessed `LT-0042` / gave up]. Each failed guess cost a full model call with the whole conversation resent.

Fix: the tool normalises the tag before looking it up, and returns a plain "not found, carry on without it" instead of raising. Tool errors on the tuned run: [FILL: number].

**Tool results grew the conversation.** The device record came back with its full repair history, and the search tool returned every match in full. Those results go back to the model on the next step, so each step was more expensive than the one before. [CHECK: The input token count climbed from [FILL] to [FILL] across one ticket's chat spans.]

Fix: trimmed results. The device tool returns six fields and the last two history entries.

**Free-text JSON.** The first version asked the model to "reply with ONLY a JSON object". [CHECK: On [FILL: number] tickets it wrapped the JSON in a code fence or added a sentence, my parser failed, and the retry cost another chat span.] [CHECK: Or: it worked every time, but the retry path was still there waiting to cost money.]

Fix: a `submit_triage` tool with a schema, including an enum for the priority. The model calls it once at the end and I validate the arguments in the tool.

**No real step limit.** The baseline allowed 12 steps. [CHECK: Ticket [FILL] took [FILL] model calls.] The tuned version caps it at 6 and reuses the result when the model repeats an identical tool call. [CHECK: Cache hits: [FILL].]

[CHECK: If Gemini returned 429 during your run, add a line here: the free tier's per-minute limit showed up as failed chat spans, which is what made me add the pause between tickets and the retry.]

Before and after, across the same six tickets:

| | Baseline | Tuned |
|---|---|---|
| Model calls | [FILL] | [FILL] |
| Tool calls | [FILL] | [FILL] |
| Tool errors | [FILL] | [FILL] |
| Input tokens | [FILL] | [FILL] |
| Output tokens | [FILL] | [FILL] |
| Total latency | [FILL] s | [FILL] s |
| Estimated cost (from Sentry) | [FILL] | [FILL] |

I ran this on Gemini's free tier, so it cost me nothing. The cost row is Sentry's estimate at paid prices, which is what it would cost on a paid key. [CHECK: delete the cost row if Sentry shows no cost for this model.]

The part that surprised me most: [FILL: one honest sentence about what you didn't expect, in your own words].

## Traces and Screenshots

<!-- Suggested screenshots. Crop out your DSN, org name if you want, and any keys. -->

1. AI Agents dashboard, Overview tab, baseline and tuned side by side. [FILL: screenshot]
2. A baseline trace in the AI Spans view, showing the failed `lookup_device` calls. [FILL: screenshot]
3. The same ticket on the tuned profile: fewer spans, smaller input tokens. [FILL: screenshot]
4. The Tools tab, with the error counts per tool. [FILL: screenshot]
5. The Conversations view for one ticket. [FILL: screenshot]

## Bonus

- **Broken tool calls:** the asset tag problem above came straight from the Tool Errors widget.
- **Wasted tokens:** the knowledge base in the system prompt and the untrimmed tool results.
- **Conversations:** every ticket and profile is grouped by conversation id, so you can read one ticket's whole run as a chat.

What I'd do next: [FILL or delete: for example, run it on a week of real, anonymised tickets with `CAPTURE_CONTENT=false`, or set an alert when a run goes over a token budget].
