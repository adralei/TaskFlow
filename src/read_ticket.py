
import json

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Callable


DATA_FILE = (
    Path(__file__).resolve().parent.parent
    / "data"
    / "tickets.json"
)


TicketReader = Callable[[str], dict | None]


_active_ticket_reader: ContextVar[
    TicketReader | None
] = ContextVar(
    "active_ticket_reader",
    default=None,
)


def _get_ticket_from_json(
    ticket_id: str,
) -> dict | None:

    with DATA_FILE.open(
        "r",
        encoding="utf-8",
    ) as file:

        tickets = json.load(file)

    for ticket in tickets:

        if ticket["ticket_id"] == ticket_id:
            return ticket

    return None


@contextmanager
def use_ticket_reader(reader: TicketReader):

    if not callable(reader):
        raise TypeError(
            "Ticket reader must be callable."
        )

    token = _active_ticket_reader.set(reader)

    try:
        yield

    finally:
        _active_ticket_reader.reset(token)


def get_ticket(ticket_id: str) -> dict | None:

    reader = _active_ticket_reader.get()

    if reader is not None:
        return reader(ticket_id)

    # Legacy mode only.
    return _get_ticket_from_json(ticket_id)


if __name__ == "__main__":

    ticket = get_ticket("TCK-001")

    if ticket is None:
        print("Ticket bulunamadı.")

    else:
        print("=== TICKET DETAILS ===")
        print(f"ID: {ticket['ticket_id']}")
        print(f"Subject: {ticket['subject']}")
        print(f"Description: {ticket['description']}")
        print(f"Status: {ticket['status']}")
        print(f"Priority: {ticket['priority']}")
