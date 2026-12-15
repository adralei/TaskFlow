
import sqlite3

try:
    from src.approval_issuance import AuthenticatedActor
    from src.approval_store import ApprovalStore
    from src.decision_binding import get_ticket_id
    from src.resolution_context import (
        build_resolution_packet,
        run_execution_preflight,
    )
    from src.ticket_repository import (
        TicketRepository,
        TicketRepositoryError,
    )

except ImportError:  # pragma: no cover
    from approval_issuance import AuthenticatedActor
    from approval_store import ApprovalStore
    from decision_binding import get_ticket_id
    from resolution_context import (
        build_resolution_packet,
        run_execution_preflight,
    )
    from ticket_repository import (
        TicketRepository,
        TicketRepositoryError,
    )


def _blocked(reason: str) -> dict:

    return {
        "eligible": False,
        "reason": reason,
        "ticket_updated": False,
    }


def build_transactional_resolution_packet(
    *,
    repository: TicketRepository,
    principal: AuthenticatedActor,
    session_tenant_id: str,
    ticket_id: str,
    report_text: str,
    retrieved_hits: list[dict],
) -> dict:

    with repository.transaction() as connection:

        with repository.bind_reader(
            connection=connection
        ):

            packet = build_resolution_packet(
                principal=principal,
                session_tenant_id=session_tenant_id,
                ticket_id=ticket_id,
                report_text=report_text,
                retrieved_hits=retrieved_hits,
            )

            snapshot = repository._read_snapshot(
                connection,
                ticket_id,
                session_tenant_id,
            )

            if snapshot is None:
                raise TicketRepositoryError(
                    "TICKET_NOT_FOUND"
                )

            if (
                snapshot["ticket_sha256"]
                != packet["resolution_context"][
                    "ticket_sha256"
                ]
            ):
                raise TicketRepositoryError(
                    "TICKET_CONTEXT_MISMATCH"
                )

            # Bind the database version to the packet.
            packet["execution_ticket_version"] = (
                snapshot["version"]
            )

    return packet


def run_transactional_execution_preflight(
    *,
    repository: TicketRepository,
    store: ApprovalStore,
    connection: sqlite3.Connection,
    principal: AuthenticatedActor,
    session_tenant_id: str,
    event: dict,
    claim_request: dict,
    packet: dict,
    packet_id: str,
) -> dict:

    # Ticket and approval stores must share one database.
    if repository.db_path != store.db_path:
        return _blocked(
            "DATABASE_CONTEXT_MISMATCH"
        )

    try:

        with repository.bind_reader(
            connection=connection
        ):

            with store.bind_reader(
                connection=connection
            ):

                result = run_execution_preflight(
                    store=store,
                    principal=principal,
                    session_tenant_id=session_tenant_id,
                    event=event,
                    claim_request=claim_request,
                    packet=packet,
                    packet_id=packet_id,
                )

                if not result["eligible"]:
                    return result

                # Require a version-bound packet.
                expected_version = packet.get(
                    "execution_ticket_version"
                )

                if expected_version is None:
                    return _blocked(
                        "TICKET_VERSION_REQUIRED"
                    )

                if (
                    type(expected_version) is not int
                    or expected_version < 1
                ):
                    return _blocked(
                        "INVALID_TICKET_VERSION"
                    )

                ticket_id = get_ticket_id(packet)

                snapshot = repository._read_snapshot(
                    connection,
                    ticket_id,
                    session_tenant_id,
                )

                if snapshot is None:
                    return _blocked(
                        "TICKET_NOT_FOUND"
                    )

                if (
                    snapshot["version"]
                    != expected_version
                ):
                    return _blocked(
                        "TICKET_VERSION_CONFLICT"
                    )

                if (
                    snapshot["ticket_sha256"]
                    != packet["resolution_context"][
                        "ticket_sha256"
                    ]
                ):
                    return _blocked(
                        "RESOLUTION_CONTEXT_STALE"
                    )

                return {
                    "eligible": True,
                    "reason": (
                        "TRANSACTIONAL_PREFLIGHT_PASSED"
                    ),
                    "ticket_updated": False,
                }

    except TicketRepositoryError as exc:
        return _blocked(str(exc))

    except (sqlite3.Error, OSError):
        return _blocked(
            "EXECUTION_DATA_UNAVAILABLE"
        )

    except (
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        OverflowError,
    ):
        return _blocked(
            "INVALID_TRANSACTION_CONTEXT"
        )
