"""A scripted stand-in for Gemini, so you can check the Sentry wiring without an API key.

It goes through the real google-genai client code path (only the network call is replaced),
so Sentry's GoogleGenAIIntegration records chat spans exactly as it would for real calls.
Token counts here are rough estimates (characters / 4) and are NOT real Gemini numbers.
Never use mock runs as findings in the write-up.
"""

import json
import re

from google import genai
from google.genai import types

from .tools import normalise_asset_tag

SERVICE_WORDS = {"outlook": "outlook", "vpn": "vpn", "print": "printer", "sharepoint": "sharepoint",
                 "email": "email", "teams": "teams", "wifi": "wifi"}


def _text_of(contents):
    out = []
    for c in contents:
        for p in c.parts or []:
            if p.text:
                out.append(p.text)
            if p.function_response:
                out.append(json.dumps(p.function_response.response))
            if p.function_call:
                out.append(json.dumps(dict(p.function_call.args or {})))
    return "\n".join(out)


def _fc(name, **args):
    return types.Part(function_call=types.FunctionCall(name=name, args=args))


def _plan(contents, config):
    ticket = contents[0].parts[0].text
    made = [p.function_call for c in contents if c.role == "model" for p in (c.parts or []) if p.function_call]
    names = [f.name for f in made]
    last_resp = None
    if contents[-1].role == "user" and contents[-1].parts and contents[-1].parts[0].function_response:
        last_resp = contents[-1].parts[0].function_response.response
    tuned = any(d.name == "submit_triage" for t in (config.tools or []) for d in (t.function_declarations or []))

    tag = re.search(r"\b(?:LT|PR)[\s\-]*\d+\b", ticket, re.I)
    service = next((v for k, v in SERVICE_WORDS.items() if k in ticket.lower()), None)

    if tag and names.count("lookup_device") == 0:
        return [_fc("lookup_device", asset_tag=tag.group(0))]
    if tag and last_resp and "error" in last_resp and names[-1] == "lookup_device" and names.count("lookup_device") < 3:
        guess = tag.group(0).replace(" ", "") if names.count("lookup_device") == 1 else normalise_asset_tag(tag.group(0))
        return [_fc("lookup_device", asset_tag=guess)]
    if service and "check_service_status" not in names:
        return [_fc("check_service_status", service=service)]
    if "search_known_fixes" not in names:
        return [_fc("search_known_fixes", query=ticket.splitlines()[2].replace("Subject: ", ""))]
    decision = dict(category="other", priority="P3", summary="Mock triage", suspected_cause="Mock run, no model used",
                    reply_to_user="Thanks, we are looking into it.", next_steps=["Mock step"], escalate=False)
    if tuned:
        return [_fc("submit_triage", **decision)]
    return [types.Part(text=json.dumps(decision))]


def make_mock_client():
    client = genai.Client(api_key="mock-key-not-used")
    counter = {"n": 0}

    def fake_generate_content(*, model, contents, config):
        counter["n"] += 1
        parts = _plan(contents, config)
        prompt_chars = len(_text_of(contents)) + len(str(config.system_instruction or ""))
        out_chars = len(json.dumps([p.model_dump(exclude_none=True) for p in parts]))
        return types.GenerateContentResponse(
            response_id=f"mock-{counter['n']}",
            model_version="mock-gemini",
            candidates=[types.Candidate(content=types.Content(role="model", parts=parts), finish_reason="STOP")],
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=prompt_chars // 4, candidates_token_count=out_chars // 4,
                total_token_count=(prompt_chars + out_chars) // 4),
        )

    client.models._generate_content = fake_generate_content
    return client
