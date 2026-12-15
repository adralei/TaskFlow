
import json
import sqlite3
import unittest

from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.application import TaskFlowApplication
from src.approval_issuance import AuthenticatedActor
from src.decision_binding import build_bound_decision
from src.keyword_search import load_chunks
from src.read_ticket import get_ticket


class TestTaskFlowApplication(unittest.TestCase):

    def setUp(self):

        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.base_path = Path(
            self.temp_dir.name
        )

        self.db_path = (
            self.base_path / "taskflow.sqlite3"
        )

        self.source_path = (
            self.base_path / "tickets.json"
        )

        self.source_path.write_text(
            json.dumps(
                [get_ticket("TCK-001")],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        self.app = TaskFlowApplication(
            self.db_path
        )

        self.initialization = self.app.initialize(
            self.source_path
        )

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

        self.packet = self.app.prepare_resolution(
            principal=self.operator,
            session_tenant_id="tenant-001",
            ticket_id="TCK-001",
            report_text=(
                "Member limit blocks invitations "
                "[invitations:2]."
            ),
            retrieved_hits=[self.hit],
        )

        self.claim_request = {
            "claim": "Member limit blocks invitations.",
            "evidence_type": "BOTH",
            "account_fields": [
                "member_limit_reached",
            ],
            "document_ids": [
                "invitations:2",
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
                "reason": (
                    "Synthetic human review for testing."
                ),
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

    def investigate(self, **overrides):

        arguments = {
            "principal": self.operator,
            "session_tenant_id": "tenant-001",
            "ticket_id": "TCK-001",
        }

        arguments.update(overrides)

        return self.app.investigate(
            **arguments
        )

    def approve(self, **overrides):

        arguments = {
            **self.context(),
            "principal": self.customer,
            "session_tenant_id": "tenant-001",
            "approval_type": "CUSTOMER",
            "confirmed": True,
        }

        arguments.update(overrides)

        result = self.app.submit_approval(
            **arguments
        )

        self.assertFalse(
            result["ticket_updated"]
        )

        return result

    def approve_pair(self):

        customer = self.approve()

        operator = self.approve(
            principal=self.operator,
            approval_type="OPERATOR",
        )

        self.assertTrue(
            customer["success"],
            customer["reason"],
        )

        self.assertTrue(
            operator["success"],
            operator["reason"],
        )

        return customer, operator

    def resolve(self, **overrides):

        arguments = {
            **self.context(),
            "principal": self.operator,
            "session_tenant_id": "tenant-001",
            "idempotency_key": "request-001",
        }

        arguments.update(overrides)

        return self.app.resolve(
            **arguments
        )

    def snapshot(self):

        return self.app.repository.get_snapshot(
            "TCK-001",
            "tenant-001",
        )

    def count_approvals(self):

        with closing(
            sqlite3.connect(self.db_path)
        ) as connection:

            return connection.execute(
                """
                SELECT COUNT(*)
                FROM approval_events
                """
            ).fetchone()[0]

    def assert_approval_rejected(
        self,
        result,
        reason,
    ):

        self.assertFalse(
            result["success"]
        )

        self.assertEqual(
            result["reason"],
            reason,
        )

        self.assertIsNone(
            result["record"]
        )

    def test_application_initializes_database(self):

        self.assertTrue(
            self.initialization["success"]
        )

        self.assertEqual(
            self.initialization["reason"],
            "MIGRATION_COMPLETED",
        )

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
                "ticket_migrations",
                "approval_events",
                "resolution_events",
                "approval_consumptions",
            }.issubset(tables)
        )

    def test_application_investigation(self):

        result = self.investigate()

        self.assertTrue(
            result["success"],
            result["reason"],
        )

        self.assertEqual(
            result["data"]["ticket_id"],
            "TCK-001",
        )

        self.assertEqual(
            result["data"]["status"],
            "open",
        )

    def test_complete_application_lifecycle(self):

        before = self.investigate()

        self.assertTrue(
            before["success"]
        )

        self.assertEqual(
            before["data"]["status"],
            "open",
        )

        self.approve_pair()

        result = self.resolve()

        self.assertTrue(
            result["success"],
            result["reason"],
        )

        self.assertTrue(
            result["ticket_updated"]
        )

        after = self.investigate()

        self.assertTrue(
            after["success"],
            after["reason"],
        )

        self.assertEqual(
            after["data"]["status"],
            "resolved",
        )

        self.assertEqual(
            self.snapshot()["version"],
            2,
        )

        # Legacy source remains unchanged.
        self.assertEqual(
            get_ticket("TCK-001")["status"],
            "open",
        )

    def test_application_reinitialization_preserves_state(self):

        self.approve_pair()

        self.assertTrue(
            self.resolve()["success"]
        )

        self.app = TaskFlowApplication(
            self.db_path
        )

        result = self.app.initialize(
            self.source_path
        )

        self.assertEqual(
            result["reason"],
            "ALREADY_MIGRATED",
        )

        current = self.investigate()

        self.assertTrue(
            current["success"]
        )

        self.assertEqual(
            current["data"]["status"],
            "resolved",
        )

    def test_cross_tenant_investigation_rejected(self):

        result = self.investigate(
            session_tenant_id="tenant-002"
        )

        self.assertFalse(
            result["success"]
        )

        self.assertEqual(
            result["reason"],
            "TICKET_NOT_FOUND_OR_ACCESS_DENIED",
        )

        self.assertIsNone(
            result["data"]
        )

    def test_viewer_cannot_investigate(self):

        result = self.investigate(
            principal=AuthenticatedActor(
                actor_id="operator-004"
            )
        )

        self.assertFalse(
            result["success"]
        )

        self.assertEqual(
            result["reason"],
            "OPERATOR_ROLE_NOT_ALLOWED",
        )

    def test_cross_tenant_approval_rejected(self):

        result = self.approve(
            session_tenant_id="tenant-002"
        )

        self.assert_approval_rejected(
            result,
            "TICKET_NOT_FOUND_OR_ACCESS_DENIED",
        )

        self.assertEqual(
            self.count_approvals(),
            0,
        )

    def test_stale_version_blocks_approval(self):

        with self.app.repository.transaction() as connection:

            connection.execute(
                """
                UPDATE tickets
                SET version = version + 1
                WHERE ticket_id = ?
                """,
                ("TCK-001",),
            )

        result = self.approve()

        self.assert_approval_rejected(
            result,
            "TICKET_VERSION_CONFLICT",
        )

        self.assertEqual(
            self.count_approvals(),
            0,
        )

    def test_closed_sqlite_ticket_cannot_receive_approval(self):

        self.approve_pair()

        self.assertTrue(
            self.resolve()["success"]
        )

        # A newly generated review decision
        # must not reopen the approval workflow.
        self.event = self.build_event()

        result = self.approve()

        self.assert_approval_rejected(
            result,
            "LIVE_TICKET_NOT_OPEN",
        )

        self.assertEqual(
            self.count_approvals(),
            2,
        )

    def test_unsupported_action_blocks_approval(self):

        self.packet["resolution_context"]["action"] = (
            "REFUND_CUSTOMER"
        )

        self.event = self.build_event()

        result = self.approve()

        self.assert_approval_rejected(
            result,
            "RESOLUTION_CONTEXT_MISMATCH",
        )

        self.assertEqual(
            self.count_approvals(),
            0,
        )

    def test_stale_document_blocks_approval(self):

        chunks = deepcopy(
            load_chunks()
        )

        for chunk in chunks:

            if chunk["chunk_id"] == "invitations:2":

                chunk["content"] = (
                    "The invitation policy changed."
                )

        with patch(
            "src.resolution_preflight.load_chunks",
            return_value=chunks,
        ):

            result = self.approve()

        self.assert_approval_rejected(
            result,
            "DOCUMENT_EVIDENCE_STALE",
        )

        self.assertEqual(
            self.count_approvals(),
            0,
        )

    def test_approval_uses_shared_transaction(self):

        with patch.object(
            self.app.approval_store,
            "_connect",
            side_effect=AssertionError(
                "Separate connection is forbidden."
            ),
        ) as connect:

            result = self.approve()

            self.assertTrue(
                result["success"],
                result["reason"],
            )

            connect.assert_not_called()

        self.assertEqual(
            self.count_approvals(),
            1,
        )

    def test_approval_failure_rolls_back_insert(self):

        original_issue = (
            self.app.approval_store._issue
        )

        def persist_then_fail(**arguments):

            result = original_issue(
                **arguments
            )

            self.assertTrue(
                result["success"],
                result["reason"],
            )

            raise sqlite3.OperationalError(
                "Simulated application failure."
            )

        with patch.object(
            self.app.approval_store,
            "_issue",
            side_effect=persist_then_fail,
        ):

            result = self.approve()

        self.assert_approval_rejected(
            result,
            "APPLICATION_STORAGE_FAILURE",
        )

        self.assertEqual(
            self.count_approvals(),
            0,
        )

        self.assertEqual(
            self.snapshot()["ticket"]["status"],
            "open",
        )

    def test_application_idempotent_retry(self):

        self.approve_pair()

        first = self.resolve()
        second = self.resolve()

        self.assertTrue(first["success"])
        self.assertTrue(second["success"])

        self.assertTrue(
            second["idempotent_replay"]
        )

        self.assertFalse(
            second["ticket_updated"]
        )

        self.assertEqual(
            first["resolution_id"],
            second["resolution_id"],
        )

        self.assertEqual(
            self.snapshot()["version"],
            2,
        )


if __name__ == "__main__":
    unittest.main()
