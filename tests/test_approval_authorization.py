
import unittest

from unittest.mock import patch

from src.approval_authorization import (
    authorize_approval_pair,
)


class TestApprovalAuthorization(unittest.TestCase):

    def authorize(self, **overrides):
        arguments = {
            "ticket_id": "TCK-001",
            "customer_actor_id": "customer-001",
            "operator_actor_id": "operator-001",
        }

        arguments.update(overrides)

        return authorize_approval_pair(**arguments)

    def assert_denied(self, result, reason):
        self.assertFalse(result["authorized"])
        self.assertEqual(result["reason"], reason)

    def test_authorized_approval_pair(self):
        result = self.authorize()

        self.assertTrue(result["authorized"])
        self.assertEqual(
            result["reason"],
            "APPROVAL_ACTORS_AUTHORIZED"
        )

    def test_customer_not_ticket_owner(self):
        for actor_id in (
            "user-002",
            "customer-002",
        ):
            with self.subTest(actor_id=actor_id):
                result = self.authorize(
                    customer_actor_id=actor_id
                )

                self.assert_denied(
                    result,
                    "CUSTOMER_NOT_TICKET_OWNER"
                )

    def test_customer_removed_from_tenant(self):
        account = {
            "tenant_id": "tenant-001",
            "users": [
                {
                    "user_id": "user-002",
                    "role": "member",
                }
            ],
        }

        with patch(
            "src.approval_authorization.get_account",
            return_value=account,
        ):
            result = self.authorize()

        self.assert_denied(
            result,
            "CUSTOMER_NOT_TENANT_MEMBER"
        )

    def test_missing_account_rejected(self):
        with patch(
            "src.approval_authorization.get_account",
            return_value=None,
        ):
            result = self.authorize()

        self.assert_denied(
            result,
            "ACCOUNT_NOT_FOUND"
        )

    def test_unknown_operator_rejected(self):
        result = self.authorize(
            operator_actor_id="operator-999"
        )

        self.assert_denied(
            result,
            "OPERATOR_NOT_FOUND"
        )

    def test_cross_tenant_operator_rejected(self):
        result = self.authorize(
            operator_actor_id="operator-002"
        )

        self.assert_denied(
            result,
            "OPERATOR_TENANT_ACCESS_DENIED"
        )

    def test_inactive_operator_rejected(self):
        result = self.authorize(
            operator_actor_id="operator-003"
        )

        self.assert_denied(
            result,
            "OPERATOR_INACTIVE"
        )

    def test_viewer_role_rejected(self):
        result = self.authorize(
            operator_actor_id="operator-004"
        )

        self.assert_denied(
            result,
            "OPERATOR_ROLE_NOT_ALLOWED"
        )

    def test_missing_ticket_rejected(self):
        result = self.authorize(
            ticket_id="TCK-999"
        )

        self.assert_denied(
            result,
            "TICKET_NOT_FOUND"
        )

    def test_invalid_operator_registry_rejected(self):
        valid_operator = {
            "actor_id": "operator-001",
            "role": "SUPPORT_OPERATOR",
            "active": True,
            "tenant_ids": ["tenant-001"],
        }

        invalid_registries = [
            {"invalid": "registry"},
            [
                {
                    **valid_operator,
                    "active": "true",
                }
            ],
            [
                valid_operator,
                valid_operator.copy(),
            ],
        ]

        for registry in invalid_registries:
            with self.subTest(registry=registry):
                with patch(
                    "src.approval_authorization.load_json",
                    return_value=registry,
                ):
                    result = self.authorize()

                self.assert_denied(
                    result,
                    "INVALID_AUTHORIZATION_DATA"
                )

    def test_unavailable_authorization_data(self):
        with patch(
            "src.approval_authorization.load_json",
            side_effect=OSError("Registry unavailable"),
        ):
            result = self.authorize()

        self.assert_denied(
            result,
            "AUTHORIZATION_DATA_UNAVAILABLE"
        )


if __name__ == "__main__":
    unittest.main()
