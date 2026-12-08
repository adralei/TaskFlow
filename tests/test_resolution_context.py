
import unittest

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.approval_issuance import AuthenticatedActor
from src.approval_store import ApprovalStore
from src.decision_binding import (
    build_bound_decision,
    packet_fingerprint,
)
from src.keyword_search import load_chunks
from src.read_ticket import get_ticket
from src.resolution_context import (
    CONTEXT_VERSION,
    RESOLUTION_ACTION,
    build_resolution_packet,
    run_execution_preflight,
)


class TestResolutionContext(unittest.TestCase):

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

        self.hit = next(
            chunk
            for chunk in load_chunks()
            if chunk["chunk_id"] == "invitations:2"
        )

        self.packet = self.build_packet()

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

    def build_packet(self, **overrides):

        arguments = {
            "principal": self.operator,
            "session_tenant_id": "tenant-001",
            "ticket_id": "TCK-001",
            "report_text": (
                "Member limit blocks invitations "
                "[invitations:2]."
            ),
            "retrieved_hits": [self.hit],
        }

        arguments.update(overrides)

        return build_resolution_packet(**arguments)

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

        result = run_execution_preflight(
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

    def test_resolution_context_captured(self):

        context = self.packet["resolution_context"]

        self.assertEqual(
            context["version"],
            CONTEXT_VERSION,
        )

        self.assertEqual(
            context["action"],
            RESOLUTION_ACTION,
        )

        self.assertEqual(
            context["ticket_id"],
            "TCK-001",
        )

        self.assertEqual(
            context["tenant_id"],
            "tenant-001",
        )

        self.assertEqual(
            context["customer_id"],
            "customer-001",
        )

        self.assertEqual(
            context["ticket_sha256"],
            packet_fingerprint(
                get_ticket("TCK-001")
            ),
        )

    def test_execution_preflight_passes(self):

        self.issue_pair()

        result = self.preflight()

        self.assertTrue(result["eligible"])

        self.assertEqual(
            result["reason"],
            "EXECUTION_PREFLIGHT_PASSED",
        )

    def test_legacy_packet_blocked(self):

        del self.packet["resolution_context"]

        self.event = self.build_event()

        self.issue_pair()

        result = self.preflight()

        self.assert_blocked(
            result,
            "RESOLUTION_CONTEXT_REQUIRED",
        )

    def test_unsupported_action_blocked(self):

        self.packet["resolution_context"]["action"] = (
            "CHANGE_SUBSCRIPTION_PLAN"
        )

        self.event = self.build_event()

        self.issue_pair()

        result = self.preflight()

        self.assert_blocked(
            result,
            "INVALID_RESOLUTION_ACTION",
        )

    def test_action_modified_after_approval_blocked(self):

        self.issue_pair()

        changed = deepcopy(self.packet)

        changed["resolution_context"]["action"] = (
            "REFUND_CUSTOMER"
        )

        result = self.preflight(packet=changed)

        self.assert_blocked(
            result,
            "DECISION_VERIFICATION_FAILED",
        )

    def test_changed_ticket_description_blocked(self):

        self.issue_pair()

        ticket = deepcopy(get_ticket("TCK-001"))

        ticket["description"] = (
            "Customer reported a new issue."
        )

        with patch(
            "src.resolution_context.get_ticket",
            return_value=ticket,
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "RESOLUTION_CONTEXT_STALE",
        )

    def test_changed_ticket_customer_blocked(self):

        self.issue_pair()

        ticket = deepcopy(get_ticket("TCK-001"))
        ticket["customer_id"] = "user-002"

        with patch(
            "src.resolution_context.get_ticket",
            return_value=ticket,
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "RESOLUTION_CONTEXT_STALE",
        )

    def test_changed_ticket_tenant_blocked(self):

        self.issue_pair()

        ticket = deepcopy(get_ticket("TCK-001"))
        ticket["tenant_id"] = "tenant-002"

        with patch(
            "src.resolution_context.get_ticket",
            return_value=ticket,
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "INVALID_CURRENT_TICKET_CONTEXT",
        )

    def test_unsupported_context_version_blocked(self):

        self.packet["resolution_context"]["version"] = 2

        self.event = self.build_event()

        self.issue_pair()

        result = self.preflight()

        self.assert_blocked(
            result,
            "UNSUPPORTED_CONTEXT_VERSION",
        )

    def test_ticket_context_unavailable(self):

        self.issue_pair()

        with patch(
            "src.resolution_context.get_ticket",
            side_effect=OSError(
                "Ticket source unavailable."
            ),
        ):
            result = self.preflight()

        self.assert_blocked(
            result,
            "TICKET_CONTEXT_UNAVAILABLE",
        )

    def test_unauthorized_packet_creation_blocked(self):

        with self.assertRaisesRegex(
            ValueError,
            "OPERATOR_TENANT_ACCESS_DENIED",
        ):
            self.build_packet(
                principal=AuthenticatedActor(
                    actor_id="operator-002"
                )
            )

    def test_ticket_changed_during_capture(self):

        original = deepcopy(get_ticket("TCK-001"))
        changed = deepcopy(original)

        changed["description"] = (
            "Ticket updated during investigation."
        )

        with patch(
            "src.resolution_context.get_ticket",
            side_effect=[original, changed],
        ):
            with self.assertRaisesRegex(
                ValueError,
                "TICKET_CHANGED_DURING_CAPTURE",
            ):
                self.build_packet()

    def test_missing_approvals_still_block_execution(self):

        result = self.preflight()

        self.assert_blocked(
            result,
            "CUSTOMER_CONFIRMATION_REQUIRED",
        )


if __name__ == "__main__":
    unittest.main()
