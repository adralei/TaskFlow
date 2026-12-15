
import json
import sqlite3

from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import UUID

try:
    from src.approval_issuance import (
        AuthenticatedActor,
        issue_approval,
    )
    from src.approval_records import ApprovalRecord
    from src.decision_binding import packet_fingerprint
    from src.resolution_gate import (
        evaluate_resolution_eligibility,
    )
except ImportError:  # pragma: no cover
    from approval_issuance import (
        AuthenticatedActor,
        issue_approval,
    )
    from approval_records import ApprovalRecord
    from decision_binding import packet_fingerprint
    from resolution_gate import (
        evaluate_resolution_eligibility,
    )


def decision_context(event: dict) -> tuple[str, str]:

    if not isinstance(event, dict):
        raise ValueError("Invalid decision event.")

    decision_id = event.get("event_id")

    if not isinstance(decision_id, str):
        raise ValueError("Invalid decision ID.")

    if str(UUID(decision_id)) != decision_id:
        raise ValueError("Invalid decision ID.")

    # Fingerprint the entire review decision.
    decision_sha256 = packet_fingerprint(event)

    return decision_id, decision_sha256


class ApprovalStore:

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path).resolve()

        self._active_connection: ContextVar[
            sqlite3.Connection | None
        ] = ContextVar(
            "approval_store_connection",
            default=None,
        )

    def _connect(self, create=False):

        if create:
            connection = sqlite3.connect(
                self.db_path,
                timeout=5,
            )
        else:
            connection = sqlite3.connect(
                self.db_path.as_uri() + "?mode=rw",
                uri=True,
                timeout=5,
            )

        connection.row_factory = sqlite3.Row

        connection.execute(
            "PRAGMA recursive_triggers = ON"
        )

        return connection

    @contextmanager
    def bind_reader(
        self,
        *,
        connection: sqlite3.Connection,
    ):

        if not isinstance(
            connection,
            sqlite3.Connection,
        ):
            raise ValueError(
                "INVALID_DATABASE_CONNECTION"
            )

        if not connection.in_transaction:
            raise ValueError(
                "TRANSACTION_REQUIRED"
            )

        database_rows = connection.execute(
            "PRAGMA database_list"
        ).fetchall()

        main_database = next(
            (
                row[2]
                for row in database_rows
                if row[1] == "main"
            ),
            None,
        )

        if (
            not main_database
            or Path(main_database).resolve()
                != self.db_path
        ):
            raise ValueError(
                "DATABASE_CONTEXT_MISMATCH"
            )

        if connection.row_factory is not sqlite3.Row:
            raise ValueError(
                "INVALID_CONNECTION_ROW_FACTORY"
            )

        token = self._active_connection.set(
            connection
        )

        try:
            yield

        finally:
            self._active_connection.reset(token)

    @contextmanager
    def _evaluation_connection(self):

        connection = self._active_connection.get()

        if connection is not None:

            if not connection.in_transaction:
                raise sqlite3.OperationalError(
                    "Active transaction required."
                )

            yield connection

            return

        with closing(
            self._connect()
        ) as connection:

            yield connection


    def initialize(self):

        self.db_path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        with closing(
            self._connect(create=True)
        ) as connection:

            connection.executescript("""
                CREATE TABLE IF NOT EXISTS approval_events (
                    event_id TEXT PRIMARY KEY NOT NULL,
                    decision_id TEXT NOT NULL,
                    decision_sha256 TEXT NOT NULL,
                    approval_type TEXT NOT NULL
                        CHECK (
                            approval_type IN (
                                'CUSTOMER',
                                'OPERATOR'
                            )
                        ),
                    record_json TEXT NOT NULL,
                    record_sha256 TEXT NOT NULL,

                    UNIQUE (
                        decision_id,
                        approval_type
                    )
                );

                CREATE TRIGGER IF NOT EXISTS
                    prevent_approval_update
                BEFORE UPDATE ON approval_events
                BEGIN
                    SELECT RAISE(
                        ABORT,
                        'Approval records are immutable'
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS
                    prevent_approval_delete
                BEFORE DELETE ON approval_events
                BEGIN
                    SELECT RAISE(
                        ABORT,
                        'Approval records are append-only'
                    );
                END;
            """)

    @contextmanager
    def _issuance_connection(
        self,
        supplied_connection=None,
    ):

        if supplied_connection is not None:

            if (
                self._active_connection.get()
                is not supplied_connection
                or not supplied_connection.in_transaction
            ):
                raise ValueError(
                    "INVALID_APPROVAL_TRANSACTION"
                )

            # The application owns this transaction.
            yield supplied_connection

            return

        # Standalone approval issuance.
        with closing(
            self._connect()
        ) as connection, connection:

            connection.execute("BEGIN IMMEDIATE")

            yield connection


    def issue(
        self,
        *,
        principal: AuthenticatedActor,
        approval_type: str,
        confirmed: bool,
        event: dict,
        claim_request: dict,
        packet: dict,
        packet_id: str,
    ) -> dict:

        return self._issue(
            principal=principal,
            approval_type=approval_type,
            confirmed=confirmed,
            event=event,
            claim_request=claim_request,
            packet=packet,
            packet_id=packet_id,
        )

    def _issue(
        self,
        *,
        principal: AuthenticatedActor,
        approval_type: str,
        confirmed: bool,
        event: dict,
        claim_request: dict,
        packet: dict,
        packet_id: str,
        _connection: sqlite3.Connection | None = None,
    ) -> dict:

        def rejected(reason):
            return {
                "success": False,
                "reason": reason,
                "record": None,
                "ticket_updated": False,
            }

        if (
            _connection is None
            and self._active_connection.get() is not None
        ):
            return rejected(
                "APPROVAL_WRITE_DURING_BOUND_READ"
            )

        try:
            decision_id, decision_hash = (
                decision_context(event)
            )

        except (TypeError, ValueError, OverflowError):
            return rejected("INVALID_DECISION_CONTEXT")

        # Reuse the controlled approval issuance service.
        result = issue_approval(
            principal=principal,
            approval_type=approval_type,
            confirmed=confirmed,
            event=event,
            claim_request=claim_request,
            packet=packet,
            packet_id=packet_id,
        )

        if not result["success"]:
            return result

        record = result["record"]

        record_json = json.dumps(
            record,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )

        record_hash = packet_fingerprint(record)

        try:
            with self._issuance_connection(
                _connection
            ) as connection:

                existing = connection.execute(
                    """
                    SELECT decision_sha256
                    FROM approval_events
                    WHERE decision_id = ?
                    """,
                    (decision_id,),
                ).fetchall()

                if any(
                    row["decision_sha256"] != decision_hash
                    for row in existing
                ):
                    return rejected(
                        "DECISION_CONTEXT_MISMATCH"
                    )

                connection.execute(
                    """
                    INSERT INTO approval_events (
                        event_id,
                        decision_id,
                        decision_sha256,
                        approval_type,
                        record_json,
                        record_sha256
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["event_id"],
                        decision_id,
                        decision_hash,
                        record["approval_type"],
                        record_json,
                        record_hash,
                    ),
                )

        except sqlite3.IntegrityError:
            return rejected("APPROVAL_CONFLICT")

        except sqlite3.Error:
            return rejected("APPROVAL_STORE_UNAVAILABLE")

        return {
            "success": True,
            "reason": "APPROVAL_PERSISTED",
            "record": record,
            "ticket_updated": False,
        }

    def evaluate(
        self,
        *,
        event: dict,
        claim_request: dict,
        packet: dict,
        packet_id: str,
    ) -> dict:

        def blocked(reason):
            return {
                "eligible": False,
                "reason": reason,
                "ticket_updated": False,
            }

        try:
            decision_id, decision_hash = (
                decision_context(event)
            )

        except (TypeError, ValueError, OverflowError):
            return blocked("INVALID_DECISION_CONTEXT")

        try:
            with self._evaluation_connection() as connection:

                rows = connection.execute(
                    """
                    SELECT
                        event_id,
                        decision_sha256,
                        approval_type,
                        record_json,
                        record_sha256
                    FROM approval_events
                    WHERE decision_id = ?
                    """,
                    (decision_id,),
                ).fetchall()

        except sqlite3.Error:
            return blocked("APPROVAL_STORE_UNAVAILABLE")

        records = {}

        for row in rows:

            if row["decision_sha256"] != decision_hash:
                return blocked(
                    "DECISION_CONTEXT_MISMATCH"
                )

            try:
                record = json.loads(row["record_json"])

                ApprovalRecord.model_validate_json(
                    row["record_json"]
                )

                if (
                    packet_fingerprint(record)
                        != row["record_sha256"]
                    or record["event_id"]
                        != row["event_id"]
                    or record["approval_type"]
                        != row["approval_type"]
                    or record["approved"] is not True
                    or row["approval_type"] in records
                ):
                    return blocked(
                        "APPROVAL_INTEGRITY_FAILED"
                    )

            except (
                TypeError,
                ValueError,
                KeyError,
                OverflowError,
            ):
                return blocked(
                    "APPROVAL_INTEGRITY_FAILED"
                )

            records[row["approval_type"]] = record

        # Only persisted approvals reach the gate.
        return evaluate_resolution_eligibility(
            event=event,
            claim_request=claim_request,
            packet=packet,
            packet_id=packet_id,
            customer_record=records.get("CUSTOMER"),
            operator_record=records.get("OPERATOR"),
        )
