
import sqlite3
import unittest

from contextlib import closing
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from src.approval_issuance import (
    AuthenticatedActor,
    issue_approval,
)
from src.approval_store import ApprovalStore
from src.decision_binding import build_bound_decision


PACKET = {
    "review_status": "PENDING_MANUAL_REVIEW",
    "citation_audit": {
        "references_valid": True,
    },
    "account_evidence": {
        "ticket_id": "TCK-001",
        "status": "open",
        "member_count": 5,
        "max_members": 5,
        "member_limit_reached": True,
    },
    "cited_lines_for_review": [
        {
            "citations": [
                {
                    "chunk_id": "invitations:2",
                    "source": "invitations.md",
                    "content": (
                        "Invitations disabled at member limit."
                    ),
                }
            ]
        }
    ],
}


CLAIM_REQUEST = {
    "claim": "Member limit blocks invitations.",
    "evidence_type": "BOTH",
    "account_fields": ["member_limit_reached"],
    "document_ids": ["invitations:2"],
}


class TestApprovalStore(unittest.TestCase):

    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.db_path = (
            Path(self.temp_dir.name)
            / "approvals.sqlite3"
        )

        self.store = ApprovalStore(self.db_path)
        self.store.initialize()

        self.packet = deepcopy(PACKET)
        self.claim_request = deepcopy(CLAIM_REQUEST)
        self.packet_id = "packet-001"

        self.customer = AuthenticatedActor(
            actor_id="customer-001"
        )

        self.operator = AuthenticatedActor(
            actor_id="operator-001"
        )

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

    def issue(self, **overrides):
        arguments = {
            **self.context(),
            "principal": self.customer,
            "approval_type": "CUSTOMER",
            "confirmed": True,
        }

        arguments.update(overrides)

        result = self.store.issue(**arguments)

        self.assertFalse(result["ticket_updated"])

        return result

    def issue_pair(self):
        customer = self.issue()

        operator = self.issue(
            principal=self.operator,
            approval_type="OPERATOR",
        )

        self.assertTrue(customer["success"])
        self.assertTrue(operator["success"])

        return customer, operator

    def evaluate(self, **overrides):
        arguments = self.context()
        arguments.update(overrides)

        result = self.store.evaluate(**arguments)

        self.assertFalse(result["ticket_updated"])

        return result

    def count_records(self):
        with closing(
            sqlite3.connect(self.db_path)
        ) as connection:

            return connection.execute(
                "SELECT COUNT(*) FROM approval_events"
            ).fetchone()[0]

    def assert_blocked(self, result, reason):
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], reason)

    def test_customer_approval_persisted(self):
        result = self.issue()

        self.assertTrue(result["success"])
        self.assertEqual(
            result["reason"],
            "APPROVAL_PERSISTED"
        )
        self.assertEqual(self.count_records(), 1)

    def test_persisted_pair_passes_gate(self):
        self.issue_pair()

        result = self.evaluate()

        self.assertTrue(result["eligible"])
        self.assertEqual(
            result["reason"],
            "PRECONDITIONS_MET"
        )
        self.assertEqual(self.count_records(), 2)

    def test_approvals_survive_store_reopen(self):
        self.issue_pair()

        # Simulate reopening the application.
        self.store = ApprovalStore(self.db_path)

        result = self.evaluate()

        self.assertTrue(result["eligible"])
        self.assertEqual(self.count_records(), 2)

    def test_missing_approvals_block_resolution(self):
        result = self.evaluate()

        self.assert_blocked(
            result,
            "CUSTOMER_CONFIRMATION_REQUIRED"
        )

    def test_missing_operator_blocks_resolution(self):
        self.assertTrue(self.issue()["success"])

        result = self.evaluate()

        self.assert_blocked(
            result,
            "OPERATOR_APPROVAL_REQUIRED"
        )

    def test_duplicate_approval_rejected(self):
        first = self.issue()
        second = self.issue()

        self.assertTrue(first["success"])
        self.assertFalse(second["success"])
        self.assertEqual(
            second["reason"],
            "APPROVAL_CONFLICT"
        )
        self.assertIsNone(second["record"])
        self.assertEqual(self.count_records(), 1)

    def test_new_decision_requires_new_approvals(self):
        self.issue_pair()

        new_event = self.build_event()

        self.assertNotEqual(
            self.event["event_id"],
            new_event["event_id"]
        )

        result = self.evaluate(event=new_event)

        self.assert_blocked(
            result,
            "CUSTOMER_CONFIRMATION_REQUIRED"
        )

    def test_modified_decision_rejected(self):
        self.issue_pair()

        changed = deepcopy(self.event)
        changed["reason"] = "Modified review reason."

        result = self.evaluate(event=changed)

        self.assert_blocked(
            result,
            "DECISION_CONTEXT_MISMATCH"
        )

    def test_conflicting_decision_cannot_receive_approval(self):
        self.assertTrue(self.issue()["success"])

        changed = deepcopy(self.event)
        changed["reason"] = "Different decision content."

        result = self.issue(
            event=changed,
            principal=self.operator,
            approval_type="OPERATOR",
        )

        self.assertFalse(result["success"])
        self.assertEqual(
            result["reason"],
            "DECISION_CONTEXT_MISMATCH"
        )
        self.assertEqual(self.count_records(), 1)

    def test_unauthorized_approval_not_persisted(self):
        result = self.issue(
            principal=AuthenticatedActor(
                actor_id="user-002"
            )
        )

        self.assertFalse(result["success"])
        self.assertEqual(
            result["reason"],
            "CUSTOMER_NOT_TICKET_OWNER"
        )
        self.assertEqual(self.count_records(), 0)

    def test_unpersisted_approval_cannot_be_used(self):
        result = issue_approval(
            **self.context(),
            principal=self.customer,
            approval_type="CUSTOMER",
            confirmed=True,
        )

        self.assertTrue(result["success"])

        # A valid in-memory approval is not enough.
        evaluation = self.evaluate()

        self.assert_blocked(
            evaluation,
            "CUSTOMER_CONFIRMATION_REQUIRED"
        )

        self.assertEqual(self.count_records(), 0)

    def test_append_only_records(self):
        self.assertTrue(self.issue()["success"])

        queries = [
            """
            UPDATE approval_events
            SET record_json = '{}'
            """,
            "DELETE FROM approval_events",
        ]

        for query in queries:
            with self.subTest(query=query):
                with closing(
                    sqlite3.connect(self.db_path)
                ) as connection:

                    with self.assertRaises(
                        sqlite3.IntegrityError
                    ):
                        with connection:
                            connection.execute(query)

        self.assertEqual(self.count_records(), 1)

    def test_corrupted_record_blocks_resolution(self):
        self.issue_pair()

        # Simulate privileged database tampering.
        with closing(
            sqlite3.connect(self.db_path)
        ) as connection, connection:

            connection.execute(
                "DROP TRIGGER prevent_approval_update"
            )

            connection.execute(
                """
                UPDATE approval_events
                SET record_sha256 = ?
                WHERE approval_type = 'CUSTOMER'
                """,
                ("0" * 64,),
            )

        result = self.evaluate()

        self.assert_blocked(
            result,
            "APPROVAL_INTEGRITY_FAILED"
        )

    def test_unavailable_store_fails_closed(self):
        missing_path = (
            Path(self.temp_dir.name)
            / "missing.sqlite3"
        )

        self.store = ApprovalStore(missing_path)

        issuance = self.issue()

        self.assertFalse(issuance["success"])
        self.assertEqual(
            issuance["reason"],
            "APPROVAL_STORE_UNAVAILABLE"
        )

        evaluation = self.evaluate()

        self.assert_blocked(
            evaluation,
            "APPROVAL_STORE_UNAVAILABLE"
        )

        self.assertFalse(missing_path.exists())

    def test_invalid_decision_id_rejected(self):
        changed = deepcopy(self.event)
        changed["event_id"] = "invalid-id"

        issuance = self.issue(event=changed)

        self.assertFalse(issuance["success"])
        self.assertEqual(
            issuance["reason"],
            "INVALID_DECISION_CONTEXT"
        )

        evaluation = self.evaluate(event=changed)

        self.assert_blocked(
            evaluation,
            "INVALID_DECISION_CONTEXT"
        )

        self.assertEqual(self.count_records(), 0)


if __name__ == "__main__":
    unittest.main()
