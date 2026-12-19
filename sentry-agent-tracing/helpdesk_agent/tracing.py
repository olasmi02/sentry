"""Sentry setup. Reads SENTRY_DSN from the environment; never hard-code it."""

import os

import sentry_sdk
from sentry_sdk.integrations.google_genai import GoogleGenAIIntegration


def init_sentry(capture_content=True, transport=None, dsn=None):
    dsn = dsn or os.environ.get("SENTRY_DSN")
    if not dsn:
        print("SENTRY_DSN is not set, so nothing will be sent to Sentry. The agent still runs.")
    kwargs = dict(
        dsn=dsn,
        traces_sample_rate=1.0,
        environment=os.environ.get("SENTRY_ENVIRONMENT", "challenge-demo"),
        release=os.environ.get("APP_RELEASE", "ticket-triage@0.1.0"),
        # Prompts, responses and tool arguments are sample helpdesk data, so recording them is fine here.
        # Set CAPTURE_CONTENT=false if you point the agent at real tickets.
        data_collection={"gen_ai": {"inputs": capture_content, "outputs": capture_content}},
        integrations=[GoogleGenAIIntegration()],
    )
    if transport is not None:
        kwargs["transport"] = transport
    sentry_sdk.init(**kwargs)
    # A fixed demo user so the Conversations view has something in the User column.
    sentry_sdk.set_user({"id": "helpdesk-demo", "username": "helpdesk-demo"})
