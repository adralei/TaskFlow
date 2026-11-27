
import unittest

from copy import deepcopy
from unittest.mock import patch

from src.approval_issuance import (
    AuthenticatedActor,
    issue_approval,
)
from src.decision_binding import (
    build_bound_decision,
    packet_fingerprint,
)
from src.resolution_gate import (
    evaluate_resolution_eligibility,
)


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


class TestApprovalIssuance(unittest.TestCase):

    def setUp(self):
        self.packet = deepcopy(PACKET)
        self.claim_request = deepcopy(CLAIM_REQUEST)

        self.packet_id = "packet-001"

        # Synthetic identities for unit testing only.
        self.customer = AuthenticatedActor(
            actor_id="customer-001"
        )

        self.operator = AuthenticatedActor(
            actor_id="operator-001"
        )

        self.event = self.build_event()

    def build_event(
        self,
        packet=None,
        verdict="SUPPORTED",
    ):
        if packet is None:
            packet = self.packet

        return build_bound_decision(
            self.claim_request,
            packet,
            self.packet_id,
            {
                "verdict": verdict,
                "reason": "Synthetic review for unit testing.",
            },
            reviewer_id="test-reviewer",
        )

    def issue(self, **overrides):
        arguments = {
            "principal": self.customer,
            "approval_type": "CUSTOMER",
            "confirmed": True,
            "event": self.event,
            "claim_request": self.claim_request,
            "packet": self.packet,
            "packet_id": self.packet_id,
        }

        arguments.update(overrides)

        result = issue_approval(**arguments)

        self.assertFalse(result["ticket_updated"])

        return result

    def assert_rejected(self, result, reason):
        self.assertFalse(result["success"])
        self.assertEqual(result["reason"], reason)
        self.assertIsNone(result["record"])

    def test_customer_approval_issued(self):
        result = self.issue()

        self.assertTrue(result["success"])
        self.assertEqual(
            result["reason"],
            "APPROVAL_ISSUED"
        )

        record = result["record"]

        self.assertEqual(
            record["approval_type"],
            "CUSTOMER"
        )
        self.assertEqual(
            record["actor_id"],
            self.customer.actor_id
        )
        self.assertEqual(record["ticket_id"], "TCK-001")
        self.assertEqual(record["packet_id"], self.packet_id)
        self.assertEqual(
            record["packet_sha256"],
            packet_fingerprint(self.packet)
        )
        self.assertIs(record["approved"], True)

    def test_operator_approval_issued(self):
        result = self.issue(
            principal=self.operator,
            approval_type="OPERATOR",
        )

        self.assertTrue(result["success"])
        self.assertEqual(
            result["record"]["approval_type"],
            "OPERATOR"
        )
        self.assertEqual(
            result["record"]["actor_id"],
            "operator-001"
        )

    def test_invalid_identity_context_rejected(self):
        for identity in (
            None,
            "customer-001",
            {"actor_id": "customer-001"},
        ):
            with self.subTest(identity=identity):
                result = self.issue(
                    principal=identity
                )

                self.assert_rejected(
                    result,
                    "INVALID_IDENTITY_CONTEXT"
                )

    def test_invalid_actor_id_rejected(self):
        for actor_id in ("", "   ", 123):
            with self.subTest(actor_id=actor_id):
                result = self.issue(
                    principal=AuthenticatedActor(
                        actor_id=actor_id
                    )
                )

                self.assert_rejected(
                    result,
                    "INVALID_IDENTITY_CONTEXT"
                )

    def test_explicit_confirmation_required(self):
        for value in (False, None, 1, "true", "yes"):
            with self.subTest(value=value):
                result = self.issue(
                    confirmed=value
                )

                self.assert_rejected(
                    result,
                    "EXPLICIT_CONFIRMATION_REQUIRED"
                )

    def test_invalid_approval_type_rejected(self):
        result = self.issue(
            approval_type="ADMIN"
        )

        self.assert_rejected(
            result,
            "INVALID_APPROVAL_TYPE"
        )

    def test_unauthorized_customer_rejected(self):
        result = self.issue(
            principal=AuthenticatedActor(
                actor_id="user-002"
            )
        )

        self.assert_rejected(
            result,
            "CUSTOMER_NOT_TICKET_OWNER"
        )

    def test_cross_tenant_operator_rejected(self):
        result = self.issue(
            principal=AuthenticatedActor(
                actor_id="operator-002"
            ),
            approval_type="OPERATOR",
        )

        self.assert_rejected(
            result,
            "OPERATOR_TENANT_ACCESS_DENIED"
        )

    def test_viewer_cannot_issue_operator_approval(self):
        result = self.issue(
            principal=AuthenticatedActor(
                actor_id="operator-004"
            ),
            approval_type="OPERATOR",
        )

        self.assert_rejected(
            result,
            "OPERATOR_ROLE_NOT_ALLOWED"
        )

    def test_changed_packet_rejected(self):
        changed = deepcopy(self.packet)
        changed["account_evidence"]["member_count"] = 4

        result = self.issue(packet=changed)

        self.assert_rejected(
            result,
            "DECISION_VERIFICATION_FAILED"
        )

    def test_unsupported_review_rejected(self):
        event = self.build_event(
            verdict="UNSUPPORTED"
        )

        result = self.issue(event=event)

        self.assert_rejected(
            result,
            "REVIEW_NOT_SUPPORTED"
        )

    def test_closed_ticket_packet_rejected(self):
        packet = deepcopy(self.packet)
        packet["account_evidence"]["status"] = "resolved"

        event = self.build_event(packet=packet)

        result = self.issue(
            packet=packet,
            event=event,
        )

        self.assert_rejected(
            result,
            "TICKET_NOT_OPEN"
        )

    def test_authorization_failure_skips_record_creation(self):
        with patch(
            "src.approval_authorization.load_operator_registry",
            side_effect=OSError("Registry unavailable"),
        ):
            with patch(
                "src.approval_issuance.create_approval_record"
            ) as factory:

                result = self.issue(
                    principal=self.operator,
                    approval_type="OPERATOR",
                )

                factory.assert_not_called()

        self.assert_rejected(
            result,
            "AUTHORIZATION_DATA_UNAVAILABLE"
        )

    def test_issued_approvals_pass_resolution_gate(self):
        customer_result = self.issue()

        operator_result = self.issue(
            principal=self.operator,
            approval_type="OPERATOR",
        )

        self.assertTrue(customer_result["success"])
        self.assertTrue(operator_result["success"])

        customer_record = customer_result["record"]
        operator_record = operator_result["record"]

        self.assertNotEqual(
            customer_record["event_id"],
            operator_record["event_id"]
        )

        result = evaluate_resolution_eligibility(
            event=self.event,
            claim_request=self.claim_request,
            packet=self.packet,
            packet_id=self.packet_id,
            customer_record=customer_record,
            operator_record=operator_record,
        )

        self.assertTrue(result["eligible"])
        self.assertEqual(
            result["reason"],
            "PRECONDITIONS_MET"
        )
        self.assertFalse(result["ticket_updated"])


if __name__ == "__main__":
    unittest.main()
