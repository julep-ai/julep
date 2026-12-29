"""A small flow for the CLI's offline trace walkthrough."""

from julep import flow, tool


@tool(effect="read", idempotent=True)
def lookup_queue(ticket: str) -> dict[str, str]:
    return {"ticket": ticket, "queue": "support"}


@flow
def trace_ticket(ticket: str) -> dict[str, str]:
    return lookup_queue(ticket)
