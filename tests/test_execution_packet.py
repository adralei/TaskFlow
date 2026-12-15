
import json
import unittest

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.approval_issuance import AuthenticatedActor
from src.approval_store import ApprovalStore
from src.decision_binding import build_bound_decision
from src.execution_packet import (
    build_transactional_resolution_packet,
    run_transactional_execution_preflight,
)
from src.keyword_search import load_chunks
from src.read_ticket import get_ticket
from src.ticket_repository import TicketRepository


class TestExecutionPacket(unittest.TestCase):

    def setUp(self):

        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.base_path = Path(self.temp_dir.name)

        self.db_path = (
            self.base_path / "taskflow.sqlite3"
        )

        source_path = (
            self.base_path / "tickets.json"
        )

        source_path.write_text(
            json.dumps(
                [get_ticket("TCK-001")],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self.repository = TicketRepository(
            self.db_path
        )

        self.repository.initialize()

        self.repository.migrate_from_json(
            source_path
        )

        self.store = ApprovalStore(
            self.db_path
        )

        self.store.initialize()

        self.customer = AuthenticatedActor(
            actor_id="customer-001"
        )

        self.operator = AuthenticatedActor(
            actor_id="operator-001"
        )

        self.packet_id = "packet-001"

        self.hit = next(
            chunk
            for chunk in load_chunks()
            if chunk["chunk_id"] == "invitations:2"
        )

        self.packet = (
            build_transactional_resolution_packet(
                repository=self.repository,
                principal=self.operator,
                session_tenant_id="tenant-001",
                ticket_id="TCK-001",
                report_text=(
                    "Member limit blocks invitations "
                    "[invitations:2]."
                ),
                retrieved_hits=[self.hit],
            )
        )

        self.claim_request = {
            "claim": (
                "Member limit blocks invitations."
            ),
            "evidence_type": "BOTH",
            "account_fields": [
                "member_limit_reached"
            ],
            "document_ids": [
                "invitations:2"
            ],
        }

        self.event = self.build_event()

    def build_event(self):

        return build_bound_decision(
            self.claim_request,
            self.packet,
            self.packet_id,
            {
                "verdict": "SUPPORTED",
                "reason": "Synthetic review for testing.",
            },
            reviewer_id="test-reviewer",
        )

    def context(self):

        return {
            "event": self.event,
            "claim_request": self.claim_request,
            "packet": self.packet,
            "packet_id": self.packet_id,
        }

    def issue_pair(self):

        for principal, approval_type in (
            (self.customer, "CUSTOMER"),
            (self.operator, "OPERATOR"),
        ):

            result = self.store.issue(
                **self.context(),
                principal=principal,
                approval_type=approval_type,
                confirmed=True,
            )

            self.assertTrue(
                result["success"],
                result["reason"],
            )

    def preflight(
        self,
        connection,
        **overrides,
    ):

        arguments = {
            **self.context(),
            "repository": self.repository,
            "store": self.store,
            "connection": connection,
            "principal": self.operator,
            "session_tenant_id": "tenant-001",
        }

        arguments.update(overrides)

        result = (
            run_transactional_execution_preflight(
                **arguments
            )
        )

        self.assertFalse(
            result["ticket_updated"]
        )

        return result

    def assert_blocked(self, result, reason):

        self.assertFalse(result["eligible"])

        self.assertEqual(
            result["reason"],
            reason,
        )

    def test_ticket_version_bound_to_packet(self):

        snapshot = self.repository.get_snapshot(
            "TCK-001",
            "tenant-001",
        )

        self.assertEqual(
            self.packet["execution_ticket_version"],
            snapshot["version"],
        )

        self.assertEqual(
            self.packet["resolution_context"][
                "ticket_sha256"
            ],
            snapshot["ticket_sha256"],
        )

    def test_transactional_preflight_passes(self):

        self.issue_pair()

        with self.repository.transaction() as connection:

            result = self.preflight(
                connection
            )

            self.assertTrue(
                result["eligible"],
                result["reason"],
            )

            self.assertEqual(
                result["reason"],
                "TRANSACTIONAL_PREFLIGHT_PASSED",
            )

    def test_approval_evaluation_reuses_connection(self):

        self.issue_pair()

        with patch.object(
            self.store,
            "_connect",
            side_effect=AssertionError(
                "New approval connection is forbidden."
            ),
        ) as connect:

            with self.repository.transaction() as connection:

                result = self.preflight(
                    connection
                )

                self.assertTrue(
                    result["eligible"],
                    result["reason"],
                )

            connect.assert_not_called()

    def test_missing_version_blocked(self):

        del self.packet[
            "execution_ticket_version"
        ]

        self.event = self.build_event()

        self.issue_pair()

        with self.repository.transaction() as connection:

            result = self.preflight(
                connection
            )

            self.assert_blocked(
                result,
                "TICKET_VERSION_REQUIRED",
            )

    def test_invalid_version_blocked(self):

        self.packet[
            "execution_ticket_version"
        ] = True

        self.event = self.build_event()

        self.issue_pair()

        with self.repository.transaction() as connection:

            result = self.preflight(
                connection
            )

            self.assert_blocked(
                result,
                "INVALID_TICKET_VERSION",
            )

    def test_stale_version_with_same_hash_blocked(self):

        self.issue_pair()

        original = self.repository.get_snapshot(
            "TCK-001",
            "tenant-001",
        )

        # Simulate a version change without
        # changing the final ticket contents.
        with self.repository.transaction() as connection:

            connection.execute(
                """
                UPDATE tickets
                SET version = version + 1
                WHERE ticket_id = ?
                """,
                ("TCK-001",),
            )

        current = self.repository.get_snapshot(
            "TCK-001",
            "tenant-001",
        )

        self.assertEqual(
            original["ticket_sha256"],
            current["ticket_sha256"],
        )

        self.assertNotEqual(
            original["version"],
            current["version"],
        )

        with self.repository.transaction() as connection:

            result = self.preflight(
                connection
            )

            self.assert_blocked(
                result,
                "TICKET_VERSION_CONFLICT",
            )

    def test_version_modified_after_approval_blocked(self):

        self.issue_pair()

        changed = deepcopy(self.packet)

        changed["execution_ticket_version"] = 2

        with self.repository.transaction() as connection:

            result = self.preflight(
                connection,
                packet=changed,
            )

            self.assert_blocked(
                result,
                "DECISION_VERIFICATION_FAILED",
            )

    def test_different_approval_database_blocked(self):

        another_store = ApprovalStore(
            self.base_path / "another.sqlite3"
        )

        another_store.initialize()

        with self.repository.transaction() as connection:

            result = self.preflight(
                connection,
                store=another_store,
            )

            self.assert_blocked(
                result,
                "DATABASE_CONTEXT_MISMATCH",
            )

    def test_approval_binding_restored_after_exception(self):

        self.issue_pair()

        with self.assertRaisesRegex(
            RuntimeError,
            "Simulated failure",
        ):

            with self.repository.transaction() as connection:

                with self.store.bind_reader(
                    connection=connection
                ):

                    raise RuntimeError(
                        "Simulated failure"
                    )

        # Normal standalone evaluation must still work.
        result = self.store.evaluate(
            **self.context()
        )

        self.assertTrue(
            result["eligible"],
            result["reason"],
        )

    def test_approval_write_during_bound_read_blocked(self):

        with self.repository.transaction() as connection:

            with self.store.bind_reader(
                connection=connection
            ):

                result = self.store.issue(
                    **self.context(),
                    principal=self.customer,
                    approval_type="CUSTOMER",
                    confirmed=True,
                )

                self.assertFalse(
                    result["success"]
                )

                self.assertEqual(
                    result["reason"],
                    "APPROVAL_WRITE_DURING_BOUND_READ",
                )

                self.assertIsNone(
                    result["record"]
                )

    def test_missing_approvals_still_blocked(self):

        with self.repository.transaction() as connection:

            result = self.preflight(
                connection
            )

            self.assert_blocked(
                result,
                "CUSTOMER_CONFIRMATION_REQUIRED",
            )

    def test_preflight_does_not_change_ticket(self):

        self.issue_pair()

        before = self.repository.get_snapshot(
            "TCK-001",
            "tenant-001",
        )

        with self.repository.transaction() as connection:

            result = self.preflight(
                connection
            )

            self.assertTrue(
                result["eligible"]
            )

        after = self.repository.get_snapshot(
            "TCK-001",
            "tenant-001",
        )

        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
