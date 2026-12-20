"""Scores a triage decision against the expected answer for one labelled ticket.

Used by eval.py on the 50 labelled tickets in data/eval_tickets.json. Each ticket lists the
acceptable categories and priorities (some tickets honestly allow two), whether it should be
escalated (None means "either is fine") and the device the agent should have found.
"""

CATEGORIES = ("email", "vpn", "printing", "hardware", "security", "sharepoint", "network", "other")

# Free-text categories (the baseline answers in plain JSON) are mapped by keyword, in this order.
_KEYWORDS = [
    ("security", ("secur", "phish", "malware", "scam", "fraud", "breach", "compromis", "virus")),
    ("vpn", ("vpn",)),
    ("printing", ("print", "scan")),
    ("sharepoint", ("sharepoint", "onedrive", "file share", "shared drive", "document")),
    ("email", ("email", "e-mail", "mail", "outlook", "exchange", "calendar")),
    ("network", ("network", "wifi", "wi-fi", "internet", "connectivity", "ethernet")),
    ("hardware", ("hardware", "laptop", "device", "battery", "monitor", "keyboard", "webcam")),
]


def normalise_category(raw):
    text = str(raw or "").strip().lower()
    if text in CATEGORIES:
        return text
    for cat, words in _KEYWORDS:
        if any(w in text for w in words):
            return cat
    return "other"


def score(decision, expected, devices_found):
    """Returns a dict of checks (True/False, or None when the check does not apply) and a 0-1 score."""
    checks = {"finished": decision is not None}
    d = decision or {}
    cat = normalise_category(d.get("category")) if decision else None
    pri = str(d.get("priority", "")).strip().upper() if decision else None
    checks["category"] = bool(decision) and cat in expected["category"]
    checks["priority"] = bool(decision) and pri in expected["priority"]
    if expected.get("escalate") is None:
        checks["escalate"] = None
    else:
        checks["escalate"] = bool(decision) and bool(d.get("escalate")) == expected["escalate"]
    checks["device"] = None if not expected.get("device") else expected["device"] in devices_found
    scored = [v for v in checks.values() if v is not None]
    result = {
        "checks": checks,
        "category_given": cat,
        "priority_given": pri,
        "escalate_given": (bool(d.get("escalate")) if decision else None),
        "score": round(sum(scored) / len(scored), 3),
        "all_correct": all(scored),
    }
    return result
