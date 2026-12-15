
import json
import sqlite3

from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from src.approval_authorization import (
    authorize_approval_actor,
)
from src.approval_issuance import AuthenticatedActor
from src.approval_store import (
    ApprovalStore,
    decision_context,
)
from src.decision_binding import (
    get_ticket_id,
    packet_fingerprint,
)
from src.execution_packet import (
    run_transactional_execution_preflight,
)
from src.resolution_context import RESOLUTION_ACTION
from src.ticket_repository import (
    TicketRepository,
    TicketRepositoryError,
)


class ResolutionExecutionError(Exception):
    pass


def _valid_string(value) -> bool:

    return isinstance(value, str) and bool(value.strip())


def _rejected(reason: str) -> dict:

    return {
        "success": False,
        "reason": reason,
        "resolution_id": None,
        "ticket_updated": False,
        "idempotent_replay": False,
    }


def _serialize(value: dict) -> str:

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


class ResolutionExecutor:

    def __init__(
        self,
        repository: TicketRepository,
        store: ApprovalStore,
    ):

        if repository.db_path != store.db_path:
            raise ResolutionExecutionError(
                "DATABASE_CONTEXT_MISMATCH"
            )

        self.repository = repository
        self.store = store

    def initialize(self):

        statements = [
            """
            CREATE TABLE IF NOT EXISTS resolution_events (
                resolution_id TEXT PRIMARY KEY NOT NULL,
                tenant_id TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                decision_id TEXT NOT NULL UNIQUE,
                actor_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                request_sha256 TEXT NOT NULL,
                audit_json TEXT NOT NULL,
                audit_sha256 TEXT NOT NULL,

                UNIQUE (
                    tenant_id,
                    idempotency_key
                ),

                FOREIGN KEY (ticket_id)
                    REFERENCES tickets(ticket_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS approval_consumptions (
                approval_event_id TEXT PRIMARY KEY NOT NULL,
                resolution_id TEXT NOT NULL,

                FOREIGN KEY (approval_event_id)
                    REFERENCES approval_events(event_id),

                FOREIGN KEY (resolution_id)
                    REFERENCES resolution_events(resolution_id)
            )
            """,
        ]

        # Protect historical execution records.
        for table in (
            "resolution_events",
            "approval_consumptions",
        ):

            for operation in ("UPDATE", "DELETE"):

                statements.append(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS
                        prevent_{table}_{operation.lower()}
                    BEFORE {operation} ON {table}
                    BEGIN
                        SELECT RAISE(
                            ABORT,
                            'Execution history is immutable'
                        );
                    END
                    """
                )

        with self.repository.transaction() as connection:

            for statement in statements:
                connection.execute(statement)

    def _find_existing_request(
        self,
        connection,
        tenant_id,
        idempotency_key,
    ):

        return connection.execute(
            """
            SELECT *
            FROM resolution_events
            WHERE tenant_id = ?
              AND idempotency_key = ?
            """,
            (
                tenant_id,
                idempotency_key,
            ),
        ).fetchone()

    def _replay_result(
        self,
        existing,
        request_hash,
    ) -> dict:

        if existing["request_sha256"] != request_hash:
            return _rejected(
                "IDEMPOTENCY_KEY_CONFLICT"
            )

        try:
            audit = json.loads(
                existing["audit_json"]
            )

            if (
                packet_fingerprint(audit)
                    != existing["audit_sha256"]
                or audit["resolution_id"]
                    != existing["resolution_id"]
                or audit["request_sha256"]
                    != request_hash
                or audit["ticket_id"]
                    != existing["ticket_id"]
                or audit["tenant_id"]
                    != existing["tenant_id"]
                or audit["actor_id"]
                    != existing["actor_id"]
                or audit["decision_id"]
                    != existing["decision_id"]
            ):
                raise ValueError(
                    "Invalid audit record."
                )

        except (
            ValueError,
            TypeError,
            KeyError,
        ):
            return _rejected(
                "RESOLUTION_AUDIT_INTEGRITY_FAILED"
            )

        return {
            "success": True,
            "reason": "RESOLUTION_ALREADY_EXECUTED",
            "resolution_id": existing["resolution_id"],
            "ticket_updated": False,
            "idempotent_replay": True,
        }

    def _get_approval_event_ids(
        self,
        connection,
        decision_id,
        decision_hash,
    ) -> list[str]:

        rows = connection.execute(
            """
            SELECT
                event_id,
                approval_type,
                decision_sha256
            FROM approval_events
            WHERE decision_id = ?
            ORDER BY approval_type
            """,
            (decision_id,),
        ).fetchall()

        if (
            len(rows) != 2
            or {
                row["approval_type"]
                for row in rows
            } != {"CUSTOMER", "OPERATOR"}
        ):
            raise ResolutionExecutionError(
                "INVALID_APPROVAL_PAIR"
            )

        if any(
            row["decision_sha256"] != decision_hash
            for row in rows
        ):
            raise ResolutionExecutionError(
                "DECISION_CONTEXT_MISMATCH"
            )

        approval_ids = [
            row["event_id"]
            for row in rows
        ]

        for approval_id in approval_ids:

            existing = connection.execute(
                """
                SELECT resolution_id
                FROM approval_consumptions
                WHERE approval_event_id = ?
                """,
                (approval_id,),
            ).fetchone()

            if existing is not None:
                raise ResolutionExecutionError(
                    "APPROVAL_ALREADY_CONSUMED"
                )

        return approval_ids

    def _write_resolution_event(
        self,
        connection,
        audit,
        idempotency_key,
    ):

        connection.execute(
            """
            INSERT INTO resolution_events (
                resolution_id,
                tenant_id,
                ticket_id,
                decision_id,
                actor_id,
                idempotency_key,
                request_sha256,
                audit_json,
                audit_sha256
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                audit["resolution_id"],
                audit["tenant_id"],
                audit["ticket_id"],
                audit["decision_id"],
                audit["actor_id"],
                idempotency_key,
                audit["request_sha256"],
                _serialize(audit),
                packet_fingerprint(audit),
            ),
        )

    def _consume_approvals(
        self,
        connection,
        approval_ids,
        resolution_id,
    ):

        for approval_id in approval_ids:

            connection.execute(
                """
                INSERT INTO approval_consumptions (
                    approval_event_id,
                    resolution_id
                )
                VALUES (?, ?)
                """,
                (
                    approval_id,
                    resolution_id,
                ),
            )

    def execute(
        self,
        *,
        principal: AuthenticatedActor,
        session_tenant_id: str,
        idempotency_key: str,
        event: dict,
        claim_request: dict,
        packet: dict,
        packet_id: str,
    ) -> dict:

        # Validate trusted application context.
        if (
            not isinstance(principal, AuthenticatedActor)
            or not _valid_string(principal.actor_id)
        ):
            return _rejected(
                "INVALID_IDENTITY_CONTEXT"
            )

        if not _valid_string(session_tenant_id):
            return _rejected(
                "INVALID_TENANT_CONTEXT"
            )

        if (
            not _valid_string(idempotency_key)
            or len(idempotency_key) > 128
            or idempotency_key != idempotency_key.strip()
        ):
            return _rejected(
                "INVALID_IDEMPOTENCY_KEY"
            )

        # Freeze the supplied request for this execution.
        try:
            event = deepcopy(event)
            claim_request = deepcopy(claim_request)
            packet = deepcopy(packet)

            ticket_id = get_ticket_id(packet)

            decision_id, decision_hash = (
                decision_context(event)
            )

            request_hash = packet_fingerprint({
                "actor_id": principal.actor_id,
                "tenant_id": session_tenant_id,
                "ticket_id": ticket_id,
                "action": RESOLUTION_ACTION,
                "packet_id": packet_id,
                "packet": packet,
                "claim_request": claim_request,
                "event": event,
            })

        except (
            ValueError,
            TypeError,
            KeyError,
            OverflowError,
        ):
            return _rejected(
                "INVALID_EXECUTION_REQUEST"
            )

        try:

            with self.repository.transaction() as connection:

                with self.repository.bind_reader(
                    connection=connection
                ):

                    # Tenant-scoped lookup before replay.
                    before = self.repository._read_snapshot(
                        connection,
                        ticket_id,
                        session_tenant_id,
                    )

                    if before is None:
                        return _rejected(
                            "TICKET_NOT_FOUND_OR_ACCESS_DENIED"
                        )

                    authorization = authorize_approval_actor(
                        ticket_id=ticket_id,
                        actor_id=principal.actor_id,
                        approval_type="OPERATOR",
                    )

                    if not authorization["authorized"]:
                        return _rejected(
                            authorization["reason"]
                        )

                    # Return the original result for a retry.
                    existing = self._find_existing_request(
                        connection,
                        session_tenant_id,
                        idempotency_key,
                    )

                    if existing is not None:
                        return self._replay_result(
                            existing,
                            request_hash,
                        )

                    # Prevent reuse of an executed decision.
                    consumed_decision = connection.execute(
                        """
                        SELECT resolution_id
                        FROM resolution_events
                        WHERE decision_id = ?
                        """,
                        (decision_id,),
                    ).fetchone()

                    if consumed_decision is not None:
                        return _rejected(
                            "DECISION_ALREADY_EXECUTED"
                        )

                    # Reuse all existing security controls.
                    preflight = (
                        run_transactional_execution_preflight(
                            repository=self.repository,
                            store=self.store,
                            connection=connection,
                            principal=principal,
                            session_tenant_id=session_tenant_id,
                            event=event,
                            claim_request=claim_request,
                            packet=packet,
                            packet_id=packet_id,
                        )
                    )

                    if not preflight["eligible"]:
                        return _rejected(
                            preflight["reason"]
                        )

                    approval_ids = (
                        self._get_approval_event_ids(
                            connection,
                            decision_id,
                            decision_hash,
                        )
                    )

                    # Update the ticket inside the transaction.
                    after = (
                        self.repository._resolve_in_transaction(
                            connection=connection,
                            ticket_id=ticket_id,
                            tenant_id=session_tenant_id,
                            expected_version=packet[
                                "execution_ticket_version"
                            ],
                            expected_sha256=packet[
                                "resolution_context"
                            ]["ticket_sha256"],
                        )
                    )

                    resolution_id = str(uuid4())

                    audit = {
                        "resolution_id": resolution_id,
                        "event_type": "TICKET_RESOLUTION_EXECUTED",
                        "action": RESOLUTION_ACTION,
                        "ticket_id": ticket_id,
                        "tenant_id": session_tenant_id,
                        "actor_id": principal.actor_id,
                        "decision_id": decision_id,
                        "decision_sha256": decision_hash,
                        "packet_id": packet_id,
                        "packet_sha256": packet_fingerprint(
                            packet
                        ),
                        "request_sha256": request_hash,
                        "approval_event_ids": approval_ids,
                        "before": before,
                        "after": after,
                        "executed_at": datetime.now(
                            timezone.utc
                        ).isoformat(),
                    }

                    self._write_resolution_event(
                        connection,
                        audit,
                        idempotency_key,
                    )

                    self._consume_approvals(
                        connection,
                        approval_ids,
                        resolution_id,
                    )

            # Success is returned only after commit.
            return {
                "success": True,
                "reason": "TICKET_RESOLVED",
                "resolution_id": resolution_id,
                "ticket_updated": True,
                "idempotent_replay": False,
            }

        except (
            ResolutionExecutionError,
            TicketRepositoryError,
        ) as exc:

            return _rejected(str(exc))

        except sqlite3.IntegrityError:

            return _rejected(
                "RESOLUTION_WRITE_CONFLICT"
            )

        except (sqlite3.Error, OSError):

            return _rejected(
                "RESOLUTION_STORAGE_FAILURE"
            )

        except (
            ValueError,
            TypeError,
            KeyError,
            OverflowError,
        ):

            return _rejected(
                "INVALID_EXECUTION_CONTEXT"
            )

        except Exception:

            return _rejected(
                "UNEXPECTED_EXECUTION_ERROR"
            )
