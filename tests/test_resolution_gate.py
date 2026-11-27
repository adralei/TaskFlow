import unittest
from copy import deepcopy

from src.approval_records import create_approval_record
from src.decision_binding import (
    build_bound_decision,
    packet_fingerprint,
)
from src.resolution_gate import evaluate_resolution_eligibility

from unittest.mock import patch


PACKET = {
    "review_status": "PENDING_MANUAL_REVIEW",
    "citation_audit": {
        "references_valid": True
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
                    "content": "Invitations disabled at member limit.",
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


class TestResolutionGate(unittest.TestCase):


    def setUp(self):
        self.packet = deepcopy(PACKET)
        self.claim_request = deepcopy(CLAIM_REQUEST)

        # Synthetic review decision.
        self.event = build_bound_decision(
            self.claim_request,
            self.packet,
            "packet-001",
            {
                "verdict": "SUPPORTED",
                "reason": "Synthetic review for unit testing.",
            },
            reviewer_id="test-reviewer",
        )

        packet_hash = packet_fingerprint(self.packet)

        # Synthetic customer approval.
        self.customer_record = create_approval_record(
            approval_type="CUSTOMER",
            actor_id="customer-001",
            ticket_id="TCK-001",
            packet_id="packet-001",
            packet_sha256=packet_hash,
        )

        # Synthetic operator approval.
        self.operator_record = create_approval_record(
            approval_type="OPERATOR",
            actor_id="operator-001",
            ticket_id="TCK-001",
            packet_id="packet-001",
            packet_sha256=packet_hash,
        )

    def evaluate(self, **overrides):
        arguments = {
            "event": self.event,
            "claim_request": self.claim_request,
            "packet": self.packet,
            "packet_id": "packet-001",
            "customer_record": self.customer_record,
            "operator_record": self.operator_record,
        }

        arguments.update(overrides)

        result = evaluate_resolution_eligibility(
            **arguments
        )

        self.assertFalse(result["ticket_updated"])

        return result
   
    def test_all_preconditions_met(self):
        result = self.evaluate()

        self.assertEqual(
            result["reason"],
            "PRECONDITIONS_MET"
        )
        self.assertTrue(result["eligible"])
        self.assertFalse(result["ticket_updated"])

    def test_unsupported_review_blocked(self):
        event = build_bound_decision(
            self.claim_request,
            self.packet,
            "packet-001",
            {
                "verdict": "UNSUPPORTED",
                "reason": "Synthetic unsupported claim.",
            },
            reviewer_id="test-reviewer",
        )

        result = self.evaluate(event=event)

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "REVIEW_NOT_SUPPORTED"
        )

    
    def test_customer_confirmation_required(self):
        result = self.evaluate(
            customer_record=None
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "CUSTOMER_CONFIRMATION_REQUIRED"
        )

    def test_operator_approval_required(self):
        result = self.evaluate(
            operator_record=None
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "OPERATOR_APPROVAL_REQUIRED"
        )

    def test_invalid_approval_input_rejected(self):
        for field in ("customer_record", "operator_record"):
            for invalid_value in (True, False, "true", 1, []):
                with self.subTest(
                    field=field,
                    value=invalid_value
                ):
                    result = self.evaluate(
                        **{field: invalid_value}
                    )

                    self.assertFalse(result["eligible"])
                    self.assertEqual(
                        result["reason"],
                        "INVALID_APPROVAL_INPUT"
                    )

    def test_changed_packet_blocked(self):
        updated = deepcopy(self.packet)
        updated["account_evidence"]["member_count"] = 4

        result = self.evaluate(packet=updated)

        self.assertEqual(
            result["reason"],
            "DECISION_VERIFICATION_FAILED"
        )

    def test_different_ticket_blocked(self):
        updated = deepcopy(self.packet)
        updated["account_evidence"]["ticket_id"] = "TCK-002"

        result = self.evaluate(packet=updated)

        self.assertEqual(
            result["reason"],
            "DECISION_VERIFICATION_FAILED"
        )

    def test_ticket_not_open(self):
        packet = deepcopy(self.packet)
        packet["account_evidence"]["status"] = "resolved"

        # Bind the event to the same resolved packet
        # to isolate the ticket-status condition.
        event = build_bound_decision(
            self.claim_request,
            packet,
            "packet-001",
            {
                "verdict": "SUPPORTED",
                "reason": "Synthetic review for testing.",
            },
            reviewer_id="test-reviewer",
        )

        result = self.evaluate(
            packet=packet,
            event=event
        )

        self.assertEqual(
            result["reason"],
            "TICKET_NOT_OPEN"
        )

    
    def test_wrong_approval_ticket_blocked(self):
        changed = {
            **self.customer_record,
            "ticket_id": "TCK-002",
        }

        result = self.evaluate(
            customer_record=changed
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "APPROVAL_CONTEXT_MISMATCH"
        )

    def test_wrong_approval_packet_blocked(self):
        changed = {
            **self.operator_record,
            "packet_id": "packet-002",
        }

        result = self.evaluate(
            operator_record=changed
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "APPROVAL_CONTEXT_MISMATCH"
        )

    def test_wrong_approval_hash_blocked(self):
        changed = {
            **self.customer_record,
            "packet_sha256": "b" * 64,
        }

        result = self.evaluate(
            customer_record=changed
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "APPROVAL_CONTEXT_MISMATCH"
        )

    def test_same_approval_actor_blocked(self):
        changed = {
            **self.operator_record,
            "actor_id": self.customer_record["actor_id"],
        }

        result = self.evaluate(
            operator_record=changed
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "SAME_ACTOR"
        )

    def test_duplicate_approval_event_blocked(self):
        changed = {
            **self.operator_record,
            "event_id": self.customer_record["event_id"],
        }

        result = self.evaluate(
            operator_record=changed
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "DUPLICATE_APPROVAL_EVENT"
        )

    def test_swapped_approval_roles_blocked(self):
        result = self.evaluate(
            customer_record=self.operator_record,
            operator_record=self.customer_record,
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "APPROVAL_TYPE_MISMATCH"
        )

    def test_false_approval_blocked(self):
        changed = {
            **self.customer_record,
            "approved": False,
        }

        result = self.evaluate(
            customer_record=changed
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "INVALID_APPROVAL_RECORD"
        )

    def test_incomplete_approval_record_blocked(self):
        changed = deepcopy(self.operator_record)
        del changed["actor_id"]

        result = self.evaluate(
            operator_record=changed
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "INVALID_APPROVAL_RECORD"
        )

    def test_stale_approvals_blocked_after_new_review(self):
        updated_packet = deepcopy(self.packet)
        updated_packet["account_evidence"]["member_count"] = 4

        # Create a new valid decision for the updated packet.
        updated_event = build_bound_decision(
            self.claim_request,
            updated_packet,
            "packet-001",
            {
                "verdict": "SUPPORTED",
                "reason": "Synthetic updated review.",
            },
            reviewer_id="test-reviewer",
        )

        # Keep the original approval records.
        result = self.evaluate(
            event=updated_event,
            packet=updated_packet,
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "APPROVAL_CONTEXT_MISMATCH"
        )

    
    def test_unauthorized_customer_blocked(self):
        changed = {
            **self.customer_record,
            "actor_id": "user-002",
        }

        result = self.evaluate(
            customer_record=changed
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "CUSTOMER_NOT_TICKET_OWNER"
        )

    def test_cross_tenant_operator_blocked(self):
        changed = {
            **self.operator_record,
            "actor_id": "operator-002",
        }

        result = self.evaluate(
            operator_record=changed
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "OPERATOR_TENANT_ACCESS_DENIED"
        )

    def test_unknown_operator_blocked(self):
        changed = {
            **self.operator_record,
            "actor_id": "operator-999",
        }

        result = self.evaluate(
            operator_record=changed
        )

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "OPERATOR_NOT_FOUND"
        )

    def test_authorization_unavailable_blocks_resolution(self):
        with patch(
            "src.approval_authorization.load_json",
            side_effect=OSError("Registry unavailable"),
        ):
            result = self.evaluate()

        self.assertFalse(result["eligible"])
        self.assertEqual(
            result["reason"],
            "AUTHORIZATION_DATA_UNAVAILABLE"
        )


if __name__ == "__main__":
    unittest.main()
