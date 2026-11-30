"""Manage the single retention policy in a dedicated personal Supabase project."""
from __future__ import annotations

import os
from uuid import UUID


def _ticket(value: str) -> UUID | None:
    try:
        return UUID(value)
    except ValueError:
        return None


def _command_tickets(text: str) -> set[UUID]:
    tickets = set()
    for command in text.split("/retention")[1:]:
        args = command.split(maxsplit=2)
        if len(args) >= 2 and args[0] in ("confirm", "cancel"):
            value = args[1]
            ticket = _ticket(value) or _ticket(value.rstrip("`*_.,;!?)]"))
            if ticket is not None:
                tickets.add(ticket)
    return tickets


def unissued_command(reply: str, calls: list[dict]) -> bool:
    tickets = _command_tickets(reply)
    if not tickets:
        return False
    last_proposal = next((call["output"] for call in reversed(calls)
                          if call["tool"] == "manage_memory" and call["args"].get("action") == "retention"
                          and call["args"].get("days") is not None), "")
    return not tickets.issubset(_command_tickets(last_proposal))


def configure(client, args: list[str], command: str) -> str:
    params = {"operation": "status"}
    if len(args) == 1 and args[0].isascii() and args[0].isdigit() and len(args[0]) <= 10:
        days = int(args[0])
        if not 0 < days <= 2147483647:
            raise ValueError("Use a positive number of days.")
        params = {"operation": "set", "requested_days": days}
    elif len(args) == 2 and args[0] in ("confirm", "cancel"):
        ticket = _ticket(args[1])
        if ticket is None:
            raise ValueError("Copy the confirmation or cancellation command from the preview.")
        params = {"operation": args[0], "ticket": str(ticket)}
    elif args:
        raise ValueError(f"Use {command} [DAYS | confirm TICKET | cancel TICKET].")
    from postgrest.exceptions import APIError

    try:
        result = client.rpc("configure_transcript_retention", params).execute().data
    except APIError as error:
        if error.code in ("22008", "22015"):
            raise ValueError("That period exceeds the database timestamp range.") from None
        raise
    active = f"Remote transcript retention is {result['days']} days."
    if result["state"] == "preview":
        return (f"{active} Changing it to {result['requested']} days would remove {result['messages']} messages "
                f"across all projects. To apply or cancel, send one of these commands:\n"
                f"{command} confirm {result['ticket']}\n{command} cancel {result['ticket']}")
    if result["state"] == "stale":
        return f"That preview is no longer current. {active} Request a new preview."
    if result["state"] == "cancelled":
        return f"Cancelled. {active}"
    return active


def cli(args: list[str]) -> int:
    from waku.startup import enter_personal_home

    enter_personal_home()
    try:
        from supabase import create_client
    except ImportError:
        print("Install the Supabase client with pip install 'waku-agent[supabase]'.")
        return 1
    if not all(os.getenv(key) for key in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY")):
        print("Configure SUPABASE_URL and SUPABASE_SERVICE_KEY in Waku's home.")
        return 1
    try:
        client = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_KEY"])
        print(configure(client, args, "waku config retention"))
    except ValueError as error:
        print(error)
        return 1
    return 0
