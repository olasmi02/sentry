"""Tools the helpdesk triage agent can call.

Each tool has two behaviours:
- "baseline": the first version I wrote, kept so the traces can be compared.
- "tuned": the version after reading the traces in Sentry.

All data is local sample data in helpdesk_agent/data, so no real systems are touched.
"""

import json
import re
from pathlib import Path

DATA = Path(__file__).parent / "data"


def _load(name):
    with open(DATA / name, encoding="utf-8") as f:
        return json.load(f)


KB = _load("kb.json")
ASSETS = _load("assets.json")
SERVICES = _load("services.json")
TICKETS = _load("tickets.json")
EVAL_TICKETS = _load("eval_tickets.json")  # 50 labelled tickets for eval.py
ALL_TICKETS = TICKETS + EVAL_TICKETS


class ToolError(Exception):
    """Raised when a tool cannot do what the model asked."""


# ---------------------------------------------------------------- helpers

_TAG_RE = re.compile(r"^\s*(LT|PR)[\s\-_]*0*(\d{1,4})\s*$", re.IGNORECASE)


def normalise_asset_tag(raw):
    """Turn 'LT 42', 'lt-0042' or 'Lt42' into 'LT-0042'. Returns None if it is not a tag."""
    m = _TAG_RE.match(str(raw))
    if not m:
        return None
    return f"{m.group(1).upper()}-{int(m.group(2)):04d}"


def _words(text):
    return set(re.findall(r"[a-z0-9]+", text.lower()))


# ---------------------------------------------------------------- tools

def search_known_fixes(query, profile="tuned"):
    """Search the internal knowledge base for known fixes. Returns the best matching articles."""
    q = _words(query)
    scored = []
    for art in KB:
        score = len(q & _words(art["title"] + " " + art["body"] + " " + art["area"]))
        if score:
            scored.append((score, art))
    scored.sort(key=lambda x: -x[0])
    if profile == "baseline":
        # First version: return every match, full text.
        return {"matches": [a for _, a in scored]}
    return {"matches": [{"id": a["id"], "title": a["title"], "fix": a["body"]} for _, a in scored[:3]]}


def lookup_device(asset_tag, profile="tuned"):
    """Look up a device in the asset inventory by its asset tag, for example LT-0042."""
    if profile == "baseline":
        # First version: exact match only, and the whole record (history included).
        rec = ASSETS.get(asset_tag)
        if rec is None:
            raise ToolError(f"Unknown asset tag '{asset_tag}'")
        return {"asset_tag": asset_tag, **rec}

    tag = normalise_asset_tag(asset_tag)
    if tag is None or tag not in ASSETS:
        # Return a useful answer instead of failing, so the model does not keep guessing.
        return {"found": False, "asked_for": asset_tag, "hint": "Tag not in inventory. Continue without device details."}
    rec = ASSETS[tag]
    keep = ("owner", "model", "os", "warranty_until", "last_checkin", "patch_status")
    return {"found": True, "asset_tag": tag, **{k: rec[k] for k in keep}, "recent_history": rec["history"][-2:]}


def check_service_status(service, profile="tuned"):
    """Check the current status of an IT service: email, vpn, sharepoint, teams, printing or wifi."""
    key = service.strip().lower()
    aliases = {"outlook": "email", "exchange": "email", "mail": "email", "printer": "printing",
               "print": "printing", "onedrive": "sharepoint", "internet": "wifi"}
    if profile == "tuned":
        key = aliases.get(key, key)
    if key not in SERVICES:
        if profile == "baseline":
            raise ToolError(f"Unknown service '{service}'")
        return {"known": False, "asked_for": service, "valid_services": sorted(SERVICES)}
    return {"service": key, **SERVICES[key]}


def get_user_recent_tickets(email, profile="tuned"):
    """List other recent tickets raised by the same person, to spot repeat problems."""
    # Never hand the eval answers ("expected") to the model.
    mine = [{k: v for k, v in t.items() if k != "expected"}
            for t in ALL_TICKETS if t["from"].lower() == email.strip().lower()]
    if profile == "baseline":
        return {"tickets": mine}
    return {"tickets": [{"id": t["id"], "subject": t["subject"]} for t in mine]}


PRIORITIES = ("P1", "P2", "P3", "P4")


def submit_triage(category, priority, summary, suspected_cause, reply_to_user, next_steps, escalate, profile="tuned"):
    """Submit the final triage decision for the ticket. Call this once, at the end."""
    if priority not in PRIORITIES:
        raise ToolError(f"priority must be one of {PRIORITIES}")
    if isinstance(next_steps, str):
        next_steps = [next_steps]
    return {
        "category": category,
        "priority": priority,
        "summary": summary,
        "suspected_cause": suspected_cause,
        "reply_to_user": reply_to_user,
        "next_steps": list(next_steps),
        "escalate": bool(escalate),
    }


FUNCTIONS = {
    "search_known_fixes": search_known_fixes,
    "lookup_device": lookup_device,
    "check_service_status": check_service_status,
    "get_user_recent_tickets": get_user_recent_tickets,
    "submit_triage": submit_triage,
}


def declarations(profile):
    """Function declarations in the plain dict form the Gemini API accepts."""
    s = {"type": "STRING"}
    decls = [
        {"name": "search_known_fixes", "description": search_known_fixes.__doc__,
         "parameters": {"type": "OBJECT", "properties": {"query": s}, "required": ["query"]}},
        {"name": "lookup_device", "description": lookup_device.__doc__,
         "parameters": {"type": "OBJECT", "properties": {"asset_tag": s}, "required": ["asset_tag"]}},
        {"name": "check_service_status", "description": check_service_status.__doc__,
         "parameters": {"type": "OBJECT", "properties": {"service": s}, "required": ["service"]}},
        {"name": "get_user_recent_tickets", "description": get_user_recent_tickets.__doc__,
         "parameters": {"type": "OBJECT", "properties": {"email": s}, "required": ["email"]}},
    ]
    if profile == "tuned":
        decls.append({
            "name": "submit_triage", "description": submit_triage.__doc__,
            "parameters": {"type": "OBJECT", "properties": {
                "category": {"type": "STRING", "description": "email, vpn, printing, hardware, security, sharepoint, network or other"},
                "priority": {"type": "STRING", "enum": list(PRIORITIES)},
                "summary": s, "suspected_cause": s,
                "reply_to_user": {"type": "STRING", "description": "Short, friendly first reply to the person who raised the ticket"},
                "next_steps": {"type": "ARRAY", "items": s},
                "escalate": {"type": "BOOLEAN"},
            }, "required": ["category", "priority", "summary", "suspected_cause", "reply_to_user", "next_steps", "escalate"]},
        })
    return decls
