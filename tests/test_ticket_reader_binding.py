
import json
import unittest

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.approval_authorization import (
    authorize_approval_actor,
)
from src.approval_issuance import AuthenticatedActor
from src.approval_store import ApprovalStore
from src.decision_binding import build_bound_decision
from src.keyword_search import load_chunks
from src.read_ticket import (
    get_ticket,
    use_ticket_reader,
)
from src.resolution_context import (
    build_resolution_packet,
    run_execution_preflight,
)
from src.ticket_repository import (
    TicketRepository,
    TicketRepositoryError,
)
from src.tool_runner import safe_run_investigation


class TestTicketReaderBinding(unittest.TestCase):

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

        self.source_path.write_text(
            json.dumps(
                [self.ticket],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self.store = ApprovalStore(
            self.db_path
        )

        self.store.initialize()

        self.repository = TicketRepository(
            self.db_path
        )

        self.repository.initialize()

        self.repository.migrate_from_json(
            self.source_path
        )

    def investigate(
        self,
        tenant_id="tenant-001",
    ):

        return safe_run_investigation(
            request_data={
                "ticket_id": "TCK-001"
            },
            session_tenant_id=tenant_id,
        )

    def resolve(self, connection):

        snapshot = self.repository._read_snapshot(
            connection,
            "TCK-001",
            "tenant-001",
        )

        return self.repository._resolve_in_transaction(
            connection=connection,
            ticket_id="TCK-001",
            tenant_id="tenant-001",
            expected_version=snapshot["version"],
            expected_sha256=snapshot["ticket_sha256"],
        )

    def test_default_reader_uses_json(self):

        result = get_ticket("TCK-001")

        self.assertEqual(
            result,
            self.ticket,
        )

    def test_custom_reader_used(self):

        changed = {
            **self.ticket,
            "status": "resolved",
        }

        with use_ticket_reader(
            lambda ticket_id: changed
        ):

            result = get_ticket("TCK-001")

            self.assertEqual(
                result["status"],
                "resolved",
            )

        self.assertEqual(
            get_ticket("TCK-001")["status"],
            "open",
        )

    def test_nested_reader_context_restored(self):

        outer = {
            **self.ticket,
            "description": "Outer reader",
        }

        inner = {
            **self.ticket,
            "description": "Inner reader",
        }

        with use_ticket_reader(
            lambda ticket_id: outer
        ):

            self.assertEqual(
                get_ticket("TCK-001"),
                outer,
            )

            with use_ticket_reader(
                lambda ticket_id: inner
            ):

                self.assertEqual(
                    get_ticket("TCK-001"),
                    inner,
                )

            self.assertEqual(
                get_ticket("TCK-001"),
                outer,
            )

        self.assertEqual(
            get_ticket("TCK-001"),
            self.ticket,
        )

    def test_context_restored_after_exception(self):

        with self.assertRaisesRegex(
            RuntimeError,
            "Simulated failure",
        ):

            with use_ticket_reader(
                lambda ticket_id: None
            ):

                raise RuntimeError(
                    "Simulated failure"
                )

        self.assertEqual(
            get_ticket("TCK-001"),
            self.ticket,
        )

    def test_missing_ticket_does_not_fallback(self):

        with use_ticket_reader(
            lambda ticket_id: None
        ):

            self.assertIsNone(
                get_ticket("TCK-001")
            )

            result = self.investigate()

            self.assertFalse(result.success)

            self.assertEqual(
                result.error,
                "TICKET_NOT_FOUND",
            )

    def test_reader_error_does_not_fallback(self):

        def unavailable_reader(ticket_id):

            raise OSError(
                "Ticket source unavailable."
            )

        with use_ticket_reader(
            unavailable_reader
        ):

            result = self.investigate()

            self.assertFalse(result.success)

            self.assertEqual(
                result.error,
                "DATA_ACCESS_ERROR",
            )

            self.assertIsNone(result.data)

    def test_repository_reader_returns_ticket(self):

        with self.repository.transaction() as connection:

            with self.repository.bind_reader(
                connection=connection
            ):

                self.assertEqual(
                    get_ticket("TCK-001"),
                    self.ticket,
                )

                result = self.investigate()

                self.assertTrue(
                    result.success,
                    result.error,
                )

    def test_investigation_reads_resolved_sqlite_ticket(self):

        with self.repository.transaction() as connection:

            with self.repository.bind_reader(
                connection=connection
            ):

                self.resolve(connection)

                result = self.investigate()

                self.assertTrue(
                    result.success,
                    result.error,
                )

                self.assertEqual(
                    result.data["status"],
                    "resolved",
                )

        # Legacy JSON remains unchanged.
        self.assertEqual(
            get_ticket("TCK-001")["status"],
            "open",
        )

        # SQLite contains the committed state.
        self.assertEqual(
            self.repository.get_ticket(
                "TCK-001",
                "tenant-001",
            )["status"],
            "resolved",
        )

    def test_cross_tenant_investigation_still_blocked(self):

        with self.repository.transaction() as connection:

            with self.repository.bind_reader(
                connection=connection
            ):

                result = self.investigate(
                    tenant_id="tenant-002"
                )

                self.assertFalse(
                    result.success
                )

                self.assertEqual(
                    result.error,
                    "ACCESS_DENIED",
                )

                self.assertIsNone(
                    result.data
                )

    def test_authorization_uses_bound_reader(self):

        changed = {
            **self.ticket,
            "customer_id": "user-002",
        }

        with use_ticket_reader(
            lambda ticket_id: changed
        ):

            result = authorize_approval_actor(
                ticket_id="TCK-001",
                actor_id="customer-001",
                approval_type="CUSTOMER",
            )

            self.assertFalse(
                result["authorized"]
            )

            self.assertEqual(
                result["reason"],
                "CUSTOMER_NOT_TICKET_OWNER",
            )

    def test_reader_without_transaction_rejected(self):

        from contextlib import closing
        import sqlite3

        with closing(
            sqlite3.connect(self.db_path)
        ) as connection:

            with self.assertRaisesRegex(
                TicketRepositoryError,
                "TRANSACTION_REQUIRED",
            ):

                with self.repository.bind_reader(
                    connection=connection
                ):
                    pass

    def test_wrong_database_connection_rejected(self):

        another_repository = TicketRepository(
            self.base_path / "another.sqlite3"
        )

        another_repository.initialize()

        with another_repository.transaction() as connection:

            with self.assertRaisesRegex(
                TicketRepositoryError,
                "DATABASE_CONTEXT_MISMATCH",
            ):

                with self.repository.bind_reader(
                    connection=connection
                ):
                    pass

    def test_repository_flow_never_reads_json(self):

        with patch(
            "src.read_ticket._get_ticket_from_json",
            side_effect=AssertionError(
                "JSON reader must not be called."
            ),
        ) as json_reader:

            with self.repository.transaction() as connection:

                with self.repository.bind_reader(
                    connection=connection
                ):

                    result = self.investigate()

                    self.assertTrue(
                        result.success,
                        result.error,
                    )

                    authorization = (
                        authorize_approval_actor(
                            ticket_id="TCK-001",
                            actor_id="operator-001",
                            approval_type="OPERATOR",
                        )
                    )

                    self.assertTrue(
                        authorization["authorized"]
                    )

            json_reader.assert_not_called()

    def test_rollback_visible_after_reader_scope(self):

        with self.assertRaisesRegex(
            RuntimeError,
            "Simulated failure",
        ):

            with self.repository.transaction() as connection:

                with self.repository.bind_reader(
                    connection=connection
                ):

                    self.resolve(connection)

                    self.assertEqual(
                        get_ticket("TCK-001")["status"],
                        "resolved",
                    )

                    raise RuntimeError(
                        "Simulated failure"
                    )

        with self.repository.transaction() as connection:

            with self.repository.bind_reader(
                connection=connection
            ):

                self.assertEqual(
                    get_ticket("TCK-001")["status"],
                    "open",
                )

    def test_execution_preflight_uses_sqlite_state(self):

        customer = AuthenticatedActor(
            actor_id="customer-001"
        )

        operator = AuthenticatedActor(
            actor_id="operator-001"
        )

        hit = next(
            chunk
            for chunk in load_chunks()
            if chunk["chunk_id"] == "invitations:2"
        )

        with self.repository.transaction() as connection:

            with self.repository.bind_reader(
                connection=connection
            ):

                packet = build_resolution_packet(
                    principal=operator,
                    session_tenant_id="tenant-001",
                    ticket_id="TCK-001",
                    report_text=(
                        "Member limit blocks invitations "
                        "[invitations:2]."
                    ),
                    retrieved_hits=[hit],
                )

        claim_request = {
            "claim": "Member limit blocks invitations.",
            "evidence_type": "BOTH",
            "account_fields": [
                "member_limit_reached"
            ],
            "document_ids": [
                "invitations:2"
            ],
        }

        event = build_bound_decision(
            claim_request,
            packet,
            "packet-001",
            {
                "verdict": "SUPPORTED",
                "reason": "Synthetic review for testing.",
            },
            reviewer_id="test-reviewer",
        )

        context = {
            "event": event,
            "claim_request": claim_request,
            "packet": packet,
            "packet_id": "packet-001",
        }

        for principal, approval_type in (
            (customer, "CUSTOMER"),
            (operator, "OPERATOR"),
        ):

            result = self.store.issue(
                **context,
                principal=principal,
                approval_type=approval_type,
                confirmed=True,
            )

            self.assertTrue(
                result["success"],
                result["reason"],
            )

        with self.repository.transaction() as connection:

            with self.repository.bind_reader(
                connection=connection
            ):

                result = run_execution_preflight(
                    **context,
                    store=self.store,
                    principal=operator,
                    session_tenant_id="tenant-001",
                )

                self.assertTrue(
                    result["eligible"],
                    result["reason"],
                )

                self.resolve(connection)

                result = run_execution_preflight(
                    **context,
                    store=self.store,
                    principal=operator,
                    session_tenant_id="tenant-001",
                )

                self.assertFalse(
                    result["eligible"]
                )

                self.assertEqual(
                    result["reason"],
                    "LIVE_TICKET_NOT_OPEN",
                )

                self.assertFalse(
                    result["ticket_updated"]
                )


if __name__ == "__main__":
    unittest.main()
