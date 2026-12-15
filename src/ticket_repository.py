
import json
import sqlite3

from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
)

try:
    from src.decision_binding import packet_fingerprint
    from src.read_ticket import use_ticket_reader
except ImportError:  # pragma: no cover
    from decision_binding import packet_fingerprint
    from read_ticket import use_ticket_reader


DEFAULT_TICKET_FILE = (
    Path(__file__).resolve().parent.parent
    / "data"
    / "tickets.json"
)


class TicketRepositoryError(Exception):
    pass


class TicketRecord(BaseModel):

    model_config = ConfigDict(
        strict=True,
        extra="forbid",
    )

    ticket_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    customer_id: str = Field(min_length=1)

    subject: str = Field(min_length=1)
    description: str = Field(min_length=1)

    status: Literal["open", "resolved"]

    priority: str = Field(min_length=1)
    created_at: str = Field(min_length=1)


def _validate_ticket(ticket: dict) -> dict:

    validated = TicketRecord.model_validate(ticket)

    result = validated.model_dump(mode="json")

    if any(
        not value.strip()
        for value in result.values()
    ):
        raise ValueError("Blank ticket field.")

    return result


def _serialize(data: dict) -> str:

    return json.dumps(
        data,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


class TicketRepository:

    def __init__(self, db_path: str | Path):

        self.db_path = Path(db_path).resolve()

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
            "PRAGMA foreign_keys = ON"
        )

        connection.execute(
            "PRAGMA recursive_triggers = ON"
        )

        return connection

    def initialize(self):

        self.db_path.parent.mkdir(
            parents=True,
            exist_ok=True,
        )

        with closing(
            self._connect(create=True)
        ) as connection:

            connection.executescript("""
                CREATE TABLE IF NOT EXISTS tickets (
                    ticket_id TEXT PRIMARY KEY NOT NULL,
                    tenant_id TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (
                            status IN ('open', 'resolved')
                        ),
                    version INTEGER NOT NULL DEFAULT 1
                        CHECK (version >= 1),
                    ticket_json TEXT NOT NULL,
                    ticket_sha256 TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS
                ticket_migrations (
                    migration_id TEXT PRIMARY KEY NOT NULL,
                    source_sha256 TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS
                idx_tickets_tenant
                ON tickets (tenant_id);
            """)

    @contextmanager
    def transaction(self):

        with closing(
            self._connect()
        ) as connection:

            with connection:

                connection.execute(
                    "BEGIN IMMEDIATE"
                )

                yield connection

    def migrate_from_json(
        self,
        source_path: str | Path = DEFAULT_TICKET_FILE,
    ) -> dict:

        try:
            with Path(source_path).open(
                "r",
                encoding="utf-8",
            ) as file:

                raw_tickets = json.load(file)

            validated = TypeAdapter(
                list[TicketRecord]
            ).validate_python(raw_tickets)

            tickets = [
                _validate_ticket(
                    item.model_dump(mode="json")
                )
                for item in validated
            ]

            ticket_ids = [
                ticket["ticket_id"]
                for ticket in tickets
            ]

            if not tickets:
                raise ValueError("Empty ticket source.")

            if len(ticket_ids) != len(set(ticket_ids)):
                raise ValueError("Duplicate ticket ID.")

            tickets.sort(
                key=lambda ticket: ticket["ticket_id"]
            )

            source_hash = packet_fingerprint({
                "tickets": tickets,
            })

        except OSError as exc:
            raise TicketRepositoryError(
                "TICKET_SOURCE_UNAVAILABLE"
            ) from exc

        except (ValueError, TypeError) as exc:
            raise TicketRepositoryError(
                "INVALID_TICKET_SOURCE"
            ) from exc

        try:
            with self.transaction() as connection:

                existing = connection.execute(
                    """
                    SELECT source_sha256
                    FROM ticket_migrations
                    WHERE migration_id = ?
                    """,
                    ("initial-json-v1",),
                ).fetchone()

                if existing is not None:

                    if (
                        existing["source_sha256"]
                        != source_hash
                    ):
                        raise TicketRepositoryError(
                            "MIGRATION_SOURCE_CHANGED"
                        )

                    return {
                        "success": True,
                        "reason": "ALREADY_MIGRATED",
                        "inserted_count": 0,
                    }

                for ticket in tickets:

                    connection.execute(
                        """
                        INSERT INTO tickets (
                            ticket_id,
                            tenant_id,
                            status,
                            version,
                            ticket_json,
                            ticket_sha256
                        )
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ticket["ticket_id"],
                            ticket["tenant_id"],
                            ticket["status"],
                            1,
                            _serialize(ticket),
                            packet_fingerprint(ticket),
                        ),
                    )

                connection.execute(
                    """
                    INSERT INTO ticket_migrations (
                        migration_id,
                        source_sha256
                    )
                    VALUES (?, ?)
                    """,
                    (
                        "initial-json-v1",
                        source_hash,
                    ),
                )

        except sqlite3.IntegrityError as exc:
            raise TicketRepositoryError(
                "MIGRATION_CONFLICT"
            ) from exc

        except sqlite3.Error as exc:
            raise TicketRepositoryError(
                "TICKET_STORE_UNAVAILABLE"
            ) from exc

        return {
            "success": True,
            "reason": "MIGRATION_COMPLETED",
            "inserted_count": len(tickets),
        }

    def _decode_row(self, row) -> dict:

        try:
            ticket = _validate_ticket(
                json.loads(row["ticket_json"])
            )

            if (
                ticket["ticket_id"] != row["ticket_id"]
                or ticket["tenant_id"] != row["tenant_id"]
                or ticket["status"] != row["status"]
                or packet_fingerprint(ticket)
                    != row["ticket_sha256"]
                or type(row["version"]) is not int
                or row["version"] < 1
            ):
                raise ValueError(
                    "Stored ticket integrity mismatch."
                )

        except (
            ValueError,
            TypeError,
            KeyError,
        ) as exc:

            raise TicketRepositoryError(
                "TICKET_INTEGRITY_FAILED"
            ) from exc

        return {
            "ticket": ticket,
            "version": row["version"],
            "ticket_sha256": row["ticket_sha256"],
        }

    def _read_snapshot(
        self,
        connection,
        ticket_id: str,
        tenant_id: str,
    ) -> dict | None:

        row = connection.execute(
            """
            SELECT
                ticket_id,
                tenant_id,
                status,
                version,
                ticket_json,
                ticket_sha256
            FROM tickets
            WHERE ticket_id = ?
              AND tenant_id = ?
            """,
            (
                ticket_id,
                tenant_id,
            ),
        ).fetchone()

        if row is None:
            return None

        return self._decode_row(row)

    def get_snapshot(
        self,
        ticket_id: str,
        tenant_id: str,
    ) -> dict | None:

        for value in (ticket_id, tenant_id):

            if (
                not isinstance(value, str)
                or not value.strip()
            ):
                raise TicketRepositoryError(
                    "INVALID_TICKET_LOOKUP"
                )

        try:
            with closing(
                self._connect()
            ) as connection:

                return self._read_snapshot(
                    connection,
                    ticket_id,
                    tenant_id,
                )

        except sqlite3.Error as exc:
            raise TicketRepositoryError(
                "TICKET_STORE_UNAVAILABLE"
            ) from exc

    def get_ticket(
        self,
        ticket_id: str,
        tenant_id: str,
    ) -> dict | None:

        snapshot = self.get_snapshot(
            ticket_id,
            tenant_id,
        )

        if snapshot is None:
            return None

        return snapshot["ticket"]



    def _read_ticket_by_id(
        self,
        connection,
        ticket_id: str,
    ) -> dict | None:

        row = connection.execute(
            """
            SELECT
                ticket_id,
                tenant_id,
                status,
                version,
                ticket_json,
                ticket_sha256
            FROM tickets
            WHERE ticket_id = ?
            """,
            (ticket_id,),
        ).fetchone()

        if row is None:
            return None

        return self._decode_row(row)["ticket"]

    @contextmanager
    def bind_reader(
        self,
        *,
        connection,
    ):

        if not isinstance(
            connection,
            sqlite3.Connection,
        ):
            raise TicketRepositoryError(
                "INVALID_DATABASE_CONNECTION"
            )

        if not connection.in_transaction:
            raise TicketRepositoryError(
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
            raise TicketRepositoryError(
                "DATABASE_CONTEXT_MISMATCH"
            )

        def reader(ticket_id):

            if not connection.in_transaction:
                raise TicketRepositoryError(
                    "TRANSACTION_REQUIRED"
                )

            try:
                return self._read_ticket_by_id(
                    connection,
                    ticket_id,
                )

            except sqlite3.Error as exc:
                raise TicketRepositoryError(
                    "TICKET_STORE_UNAVAILABLE"
                ) from exc

        with use_ticket_reader(reader):
            yield


    def _resolve_in_transaction(
        self,
        *,
        connection,
        ticket_id: str,
        tenant_id: str,
        expected_version: int,
        expected_sha256: str,
    ) -> dict:

        """
        Internal persistence primitive.

        This method does not authorize resolution.
        It must only be called by a trusted execution
        service inside its write transaction.
        """

        if not connection.in_transaction:
            raise TicketRepositoryError(
                "TRANSACTION_REQUIRED"
            )

        if (
            type(expected_version) is not int
            or expected_version < 1
            or not isinstance(expected_sha256, str)
            or len(expected_sha256) != 64
            or any(
                char not in "0123456789abcdef"
                for char in expected_sha256
            )
        ):
            raise TicketRepositoryError(
                "INVALID_EXPECTED_STATE"
            )

        snapshot = self._read_snapshot(
            connection,
            ticket_id,
            tenant_id,
        )

        if snapshot is None:
            raise TicketRepositoryError(
                "TICKET_NOT_FOUND"
            )

        if (
            snapshot["version"] != expected_version
            or snapshot["ticket_sha256"]
                != expected_sha256
        ):
            raise TicketRepositoryError(
                "TICKET_VERSION_CONFLICT"
            )

        ticket = snapshot["ticket"]

        if ticket["status"] != "open":
            raise TicketRepositoryError(
                "TICKET_NOT_OPEN"
            )

        updated_ticket = {
            **ticket,
            "status": "resolved",
        }

        new_hash = packet_fingerprint(
            updated_ticket
        )

        cursor = connection.execute(
            """
            UPDATE tickets
            SET
                status = ?,
                version = version + 1,
                ticket_json = ?,
                ticket_sha256 = ?
            WHERE ticket_id = ?
              AND tenant_id = ?
              AND status = 'open'
              AND version = ?
              AND ticket_sha256 = ?
            """,
            (
                "resolved",
                _serialize(updated_ticket),
                new_hash,
                ticket_id,
                tenant_id,
                expected_version,
                expected_sha256,
            ),
        )

        if cursor.rowcount != 1:
            raise TicketRepositoryError(
                "TICKET_VERSION_CONFLICT"
            )

        return {
            "ticket": updated_ticket,
            "version": expected_version + 1,
            "ticket_sha256": new_hash,
        }
