
import json
import sqlite3
import unittest

from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from src.approval_store import ApprovalStore
from src.decision_binding import packet_fingerprint
from src.read_ticket import get_ticket
from src.ticket_repository import (
    TicketRepository,
    TicketRepositoryError,
)


class TestTicketRepository(unittest.TestCase):

    def setUp(self):

        self.temp_dir = TemporaryDirectory()

        self.addCleanup(
            self.temp_dir.cleanup
        )

        self.base_path = Path(
            self.temp_dir.name
        )

        self.db_path = (
            self.base_path / "taskflow.sqlite3"
        )

        self.source_path = (
            self.base_path / "tickets.json"
        )

        self.ticket = deepcopy(
            get_ticket("TCK-001")
        )

        self.write_source([self.ticket])

        # Both repositories use the same database.
        self.approval_store = ApprovalStore(
            self.db_path
        )

        self.approval_store.initialize()

        self.repository = TicketRepository(
            self.db_path
        )

        self.repository.initialize()

    def write_source(self, data):

        self.source_path.write_text(
            json.dumps(
                data,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def migrate(self):

        return self.repository.migrate_from_json(
            self.source_path
        )

    def snapshot(self):

        return self.repository.get_snapshot(
            ticket_id="TCK-001",
            tenant_id="tenant-001",
        )

    def resolve(
        self,
        connection,
        snapshot,
        **overrides,
    ):

        arguments = {
            "connection": connection,
            "ticket_id": "TCK-001",
            "tenant_id": "tenant-001",
            "expected_version": snapshot["version"],
            "expected_sha256": snapshot["ticket_sha256"],
        }

        arguments.update(overrides)

        return self.repository._resolve_in_transaction(
            **arguments
        )

    def count_tickets(self):

        with closing(
            sqlite3.connect(self.db_path)
        ) as connection:

            return connection.execute(
                "SELECT COUNT(*) FROM tickets"
            ).fetchone()[0]

    def test_valid_migration(self):

        result = self.migrate()

        self.assertTrue(result["success"])

        self.assertEqual(
            result["reason"],
            "MIGRATION_COMPLETED",
        )

        self.assertEqual(
            result["inserted_count"],
            1,
        )

        self.assertEqual(
            self.count_tickets(),
            1,
        )

    def test_ticket_snapshot_matches_source(self):

        self.migrate()

        snapshot = self.snapshot()

        self.assertEqual(
            snapshot["ticket"],
            self.ticket,
        )

        self.assertEqual(
            snapshot["version"],
            1,
        )

        self.assertEqual(
            snapshot["ticket_sha256"],
            packet_fingerprint(self.ticket),
        )

    def test_repeated_migration_is_idempotent(self):

        self.migrate()

        result = self.migrate()

        self.assertTrue(result["success"])

        self.assertEqual(
            result["reason"],
            "ALREADY_MIGRATED",
        )

        self.assertEqual(
            result["inserted_count"],
            0,
        )

        self.assertEqual(
            self.count_tickets(),
            1,
        )

    def test_changed_migration_source_rejected(self):

        self.migrate()

        changed = deepcopy(self.ticket)

        changed["description"] = (
            "Modified source ticket."
        )

        self.write_source([changed])

        with self.assertRaisesRegex(
            TicketRepositoryError,
            "MIGRATION_SOURCE_CHANGED",
        ):
            self.migrate()

        self.assertEqual(
            self.snapshot()["ticket"],
            self.ticket,
        )

    def test_invalid_source_rejected(self):

        valid = deepcopy(self.ticket)
        invalid = deepcopy(self.ticket)

        invalid["ticket_id"] = "TCK-002"
        invalid["status"] = True

        self.write_source([
            valid,
            invalid,
        ])

        with self.assertRaisesRegex(
            TicketRepositoryError,
            "INVALID_TICKET_SOURCE",
        ):
            self.migrate()

        self.assertEqual(
            self.count_tickets(),
            0,
        )

    def test_missing_or_blank_description_rejected(self):

        missing_description = deepcopy(self.ticket)
        del missing_description["description"]

        blank_description = deepcopy(self.ticket)
        blank_description["description"] = " "

        for ticket in (
            missing_description,
            blank_description,
        ):

            with self.subTest(
                description=ticket.get("description")
            ):

                self.write_source([ticket])

                with self.assertRaisesRegex(
                    TicketRepositoryError,
                    "INVALID_TICKET_SOURCE",
                ):
                    self.migrate()

                self.assertEqual(
                    self.count_tickets(),
                    0,
                )

    def test_duplicate_ticket_ids_rejected(self):

        self.write_source([
            self.ticket,
            deepcopy(self.ticket),
        ])

        with self.assertRaisesRegex(
            TicketRepositoryError,
            "INVALID_TICKET_SOURCE",
        ):
            self.migrate()

        self.assertEqual(
            self.count_tickets(),
            0,
        )

    def test_cross_tenant_lookup_returns_none(self):

        self.migrate()

        result = self.repository.get_ticket(
            ticket_id="TCK-001",
            tenant_id="tenant-002",
        )

        self.assertIsNone(result)

    def test_missing_ticket_returns_none(self):

        self.migrate()

        result = self.repository.get_ticket(
            ticket_id="TCK-999",
            tenant_id="tenant-001",
        )

        self.assertIsNone(result)

    def test_corrupted_ticket_rejected(self):

        self.migrate()

        with closing(
            sqlite3.connect(self.db_path)
        ) as connection, connection:

            connection.execute(
                """
                UPDATE tickets
                SET ticket_sha256 = ?
                WHERE ticket_id = ?
                """,
                (
                    "0" * 64,
                    "TCK-001",
                ),
            )

        with self.assertRaisesRegex(
            TicketRepositoryError,
            "TICKET_INTEGRITY_FAILED",
        ):
            self.snapshot()

    def test_transactional_resolution_updates_version(self):

        self.migrate()

        before = self.snapshot()

        with self.repository.transaction() as connection:

            result = self.resolve(
                connection,
                before,
            )

        after = self.snapshot()

        self.assertEqual(
            after["ticket"]["status"],
            "resolved",
        )

        self.assertEqual(
            after["version"],
            2,
        )

        self.assertNotEqual(
            before["ticket_sha256"],
            after["ticket_sha256"],
        )

        self.assertEqual(
            result,
            after,
        )

    def test_stale_version_rejected(self):

        self.migrate()

        old_snapshot = self.snapshot()

        with self.repository.transaction() as connection:

            self.resolve(
                connection,
                old_snapshot,
            )

        with self.assertRaisesRegex(
            TicketRepositoryError,
            "TICKET_VERSION_CONFLICT",
        ):

            with self.repository.transaction() as connection:

                self.resolve(
                    connection,
                    old_snapshot,
                )

        self.assertEqual(
            self.snapshot()["version"],
            2,
        )

    def test_wrong_expected_hash_rejected(self):

        self.migrate()

        before = self.snapshot()

        with self.assertRaisesRegex(
            TicketRepositoryError,
            "TICKET_VERSION_CONFLICT",
        ):

            with self.repository.transaction() as connection:

                self.resolve(
                    connection,
                    before,
                    expected_sha256="0" * 64,
                )

        self.assertEqual(
            self.snapshot(),
            before,
        )

    def test_resolved_ticket_cannot_be_resolved_again(self):

        self.migrate()

        before = self.snapshot()

        with self.repository.transaction() as connection:

            self.resolve(
                connection,
                before,
            )

        current = self.snapshot()

        with self.assertRaisesRegex(
            TicketRepositoryError,
            "TICKET_NOT_OPEN",
        ):

            with self.repository.transaction() as connection:

                self.resolve(
                    connection,
                    current,
                )

        self.assertEqual(
            self.snapshot(),
            current,
        )

    def test_resolution_transaction_rolls_back(self):

        self.migrate()

        before = self.snapshot()

        with self.assertRaisesRegex(
            RuntimeError,
            "Simulated audit failure",
        ):

            with self.repository.transaction() as connection:

                self.resolve(
                    connection,
                    before,
                )

                # Simulate a failure before commit.
                raise RuntimeError(
                    "Simulated audit failure"
                )

        self.assertEqual(
            self.snapshot(),
            before,
        )

    def test_migration_cannot_overwrite_resolved_ticket(self):

        self.migrate()

        before = self.snapshot()

        with self.repository.transaction() as connection:

            self.resolve(
                connection,
                before,
            )

        result = self.migrate()

        self.assertEqual(
            result["reason"],
            "ALREADY_MIGRATED",
        )

        self.assertEqual(
            self.snapshot()["ticket"]["status"],
            "resolved",
        )

        self.assertEqual(
            self.snapshot()["version"],
            2,
        )

    def test_shared_database_contains_both_tables(self):

        self.migrate()

        with closing(
            sqlite3.connect(self.db_path)
        ) as connection:

            rows = connection.execute(
                """
                SELECT name
                FROM sqlite_master
                WHERE type = 'table'
                """
            ).fetchall()

        tables = {
            row[0]
            for row in rows
        }

        self.assertTrue(
            {
                "tickets",
                "approval_events",
                "ticket_migrations",
            }.issubset(tables)
        )

    def test_unavailable_database_fails_closed(self):

        missing_path = (
            self.base_path / "missing.sqlite3"
        )

        repository = TicketRepository(
            missing_path
        )

        with self.assertRaisesRegex(
            TicketRepositoryError,
            "TICKET_STORE_UNAVAILABLE",
        ):

            repository.get_snapshot(
                ticket_id="TCK-001",
                tenant_id="tenant-001",
            )

        self.assertFalse(
            missing_path.exists()
        )

    def test_write_without_transaction_rejected(self):

        self.migrate()

        snapshot = self.snapshot()

        with closing(
            sqlite3.connect(self.db_path)
        ) as connection:

            with self.assertRaisesRegex(
                TicketRepositoryError,
                "TRANSACTION_REQUIRED",
            ):

                self.resolve(
                    connection,
                    snapshot,
                )

        self.assertEqual(
            self.snapshot(),
            snapshot,
        )


if __name__ == "__main__":
    unittest.main()
