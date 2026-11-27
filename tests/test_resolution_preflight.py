
import unittest

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.approval_issuance import AuthenticatedActor
from src.approval_store import ApprovalStore
from src.decision_binding import build_bound_decision
from src.inspect_account import get_account
from src.keyword_search import load_chunks
from src.read_ticket import get_ticket
from src.report_review import build_review_packet
from src.resolution_preflight import run_resolution_preflight
from src.tool_runner import (
    ToolResponse,
    safe_run_investigation,
)


class TestResolutionPreflight(unittest.TestCase):

    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.store = ApprovalStore(
            Path(self.temp_dir.name)
            / "approvals.sqlite3"
        )

        self.store.initialize()

        self.customer = AuthenticatedActor(
            actor_id="customer-001"
        )

        self.operator = AuthenticatedActor(
            actor_id="operator-001"
        )

        self.packet_id = "packet-001"

        # Use actual investigation data.
        investigation = safe_run_investigation(
            request_data={"ticket_id": "TCK-001"},
            session_tenant_id="tenant-001",
        )

        self.assertTrue(investigation.success)

        # Use actual local document chunks.
        self.chunks = load_chunks()

        hit = next(
            chunk
            for chunk in self.chunks
            if chunk["chunk_id"] == "invitations:2"
        )

        self.packet = build_review_packet(
            report_text=(
                "Member limit blocks invitations "
                "[invitations:2]."
            ),
            retrieved_hits=[hit],
            investigation_data=investigation.data,
        )

        self.claim_request = {
            "claim": "Member limit blocks invitations.",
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

    def preflight(self, **overrides):

        arguments = {
            **self.context(),
            "store": self.store,
            "principal": self.operator,
            "session_tenant_id": "tenant-001",
        }

        arguments.update(overrides)

        result = run_resolution_preflight(
            **arguments
        )

        self.assertFalse(result["ticket_updated"])

        return result

    def assert_blocked(self, result, reason):

        self.assertFalse(result["eligible"])

        self.assertEqual(
            result["reason"],
            reason,
        )

    def test_all_preflight_checks_pass(self):
        self.issue_pair()

        result = self.preflight()

        self.assertTrue(result["eligible"])

        self.assertEqual(
            result["reason"],
            "PREFLIGHT_PASSED",
        )

    def test_missing_persisted_approvals_blocked(self):
        result = self.preflight()

        self.assert_blocked(
            result,
            "CUSTOMER_CONFIRMATION_REQUIRED",
        )

    def test_invalid_executor_identity_blocked(self):

        result = self.preflight(
            principal={"actor_id": "operator-001"}
        )

        self.assert_blocked(
            result,
            "INVALID_IDENTITY_CONTEXT",
        )

    def test_unauthorized_executor_blocked(self):
        self.issue_pair()

        for actor_id, reason in (
            (
                "operator-002",
                "OPERATOR_TENANT_ACCESS_DENIED",
            ),
            (
                "operator-003",
                "OPERATOR_INACTIVE",
            ),
            (
                "operator-004",
                "OPERATOR_ROLE_NOT_ALLOWED",
            ),
        ):
            with self.subTest(actor_id=actor_id):

                result = self.preflight(
                    principal=AuthenticatedActor(
                        actor_id=actor_id
                    )
                )

                self.assert_blocked(result, reason)

    def test_wrong_session_tenant_blocked(self):
        self.issue_pair()

        result = self.preflight(
            session_tenant_id="tenant-002"
        )

        self.assert_blocked(
            result,
            "ACCESS_DENIED",
        )

    def test_live_ticket_closed_blocked(self):
        self.issue_pair()

        ticket = deepcopy(get_ticket("TCK-001"))
        ticket["status"] = "resolved"

        with patch(
            "src.investigate_ticket.get_ticket",
            return_value=ticket,
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "LIVE_TICKET_NOT_OPEN",
        )

    def test_changed_member_count_blocked(self):
        self.issue_pair()

        account = deepcopy(
            get_account("tenant-001")
        )

        account["member_count"] = 4

        with patch(
            "src.investigate_ticket.get_account",
            return_value=account,
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "ACCOUNT_EVIDENCE_STALE",
        )

    def test_changed_subscription_plan_blocked(self):
        self.issue_pair()

        account = deepcopy(
            get_account("tenant-001")
        )

        account["plan_id"] = "pro"

        with patch(
            "src.investigate_ticket.get_account",
            return_value=account,
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "ACCOUNT_EVIDENCE_STALE",
        )

    def test_changed_document_content_blocked(self):
        self.issue_pair()

        chunks = deepcopy(self.chunks)

        for chunk in chunks:
            if chunk["chunk_id"] == "invitations:2":
                chunk["content"] = "Updated policy."

        with patch(
            "src.resolution_preflight.load_chunks",
            return_value=chunks,
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "DOCUMENT_EVIDENCE_STALE",
        )

    def test_missing_document_chunk_blocked(self):
        self.issue_pair()

        chunks = [
            chunk
            for chunk in self.chunks
            if chunk["chunk_id"] != "invitations:2"
        ]

        with patch(
            "src.resolution_preflight.load_chunks",
            return_value=chunks,
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "DOCUMENT_EVIDENCE_MISSING",
        )

    def test_duplicate_document_chunk_blocked(self):
        self.issue_pair()

        chunks = deepcopy(self.chunks)
        chunks.append(deepcopy(chunks[0]))

        with patch(
            "src.resolution_preflight.load_chunks",
            return_value=chunks,
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "INVALID_DOCUMENT_REGISTRY",
        )

    def test_incomplete_account_snapshot_blocked(self):

        # Simulate an older or incomplete packet.
        del self.packet["account_evidence"]["priority"]

        self.event = self.build_event()

        self.issue_pair()

        result = self.preflight()

        self.assert_blocked(
            result,
            "INVALID_ACCOUNT_EVIDENCE",
        )

    def test_live_data_unavailable_blocks_resolution(self):
        self.issue_pair()

        with patch(
            "src.resolution_preflight.safe_run_investigation",
            return_value=ToolResponse(
                success=False,
                error="DATA_ACCESS_ERROR",
            ),
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "LIVE_INVESTIGATION_FAILED",
        )

    def test_document_data_unavailable_blocks_resolution(self):
        self.issue_pair()

        with patch(
            "src.resolution_preflight.load_chunks",
            side_effect=OSError("Documents unavailable"),
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "DOCUMENT_DATA_UNAVAILABLE",
        )

    def test_revoked_customer_membership_blocked(self):
        self.issue_pair()

        account = deepcopy(
            get_account("tenant-001")
        )

        account["users"] = [
            user
            for user in account["users"]
            if user["user_id"] != "customer-001"
        ]

        with patch(
            "src.approval_authorization.get_account",
            return_value=account,
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "CUSTOMER_NOT_TENANT_MEMBER",
        )


if __name__ == "__main__":
    unittest.main()
