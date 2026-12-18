import unittest

from tempfile import TemporaryDirectory

from src.interactive_demo import LifecycleDemo


class TestInteractiveDemo(unittest.TestCase):

    def setUp(self):
        self.directory = TemporaryDirectory()

        self.addCleanup(
            self.directory.cleanup
        )

        self.demo = LifecycleDemo(
            self.directory.name
        )

    def prepare_reviewed_decision(self):
        investigation = self.demo.investigate()

        self.assertTrue(
            investigation["success"]
        )

        preparation = self.demo.prepare()

        self.assertTrue(
            preparation["success"]
        )

        review = self.demo.review(
            confirmed=True
        )

        self.assertTrue(
            review["success"]
        )

    def approve_pair(self):
        customer = self.demo.approve(
            "CUSTOMER",
            confirmed=True,
        )

        operator = self.demo.approve(
            "OPERATOR",
            confirmed=True,
        )

        self.assertTrue(customer["success"])
        self.assertTrue(operator["success"])

    def test_prepare_requires_investigation(self):
        result = self.demo.prepare()

        self.assertFalse(result["success"])

        self.assertEqual(
            result["reason"],
            "DEMO_INVESTIGATION_REQUIRED",
        )

        self.assertFalse(
            self.demo.status()["packet_prepared"]
        )

    def test_review_requires_explicit_confirmation(self):
        self.demo.investigate()
        self.demo.prepare()

        result = self.demo.review(
            confirmed=False
        )

        self.assertFalse(result["success"])

        self.assertEqual(
            result["reason"],
            "DEMO_REVIEW_NOT_CONFIRMED",
        )

        self.assertFalse(
            self.demo.status()["decision_bound"]
        )

    def test_approval_requires_review(self):
        result = self.demo.approve(
            "CUSTOMER",
            confirmed=True,
        )

        self.assertFalse(result["success"])

        self.assertEqual(
            result["reason"],
            "DEMO_REVIEW_REQUIRED",
        )

        self.assertEqual(
            self.demo.status()["audit"]["approvals"],
            0,
        )

    def test_resolution_requires_approvals(self):
        self.prepare_reviewed_decision()

        result = self.demo.resolve()

        self.assertFalse(result["success"])

        self.assertEqual(
            result["reason"],
            "CUSTOMER_CONFIRMATION_REQUIRED",
        )

        status = self.demo.status()

        self.assertEqual(
            status["ticket_status"],
            "open",
        )

        self.assertEqual(
            status["ticket_version"],
            1,
        )

        self.assertEqual(
            status["audit"]["resolutions"],
            0,
        )

    def test_complete_lifecycle_and_replay(self):
        self.prepare_reviewed_decision()

        declined = self.demo.approve(
            "CUSTOMER",
            confirmed=False,
        )

        self.assertFalse(declined["success"])

        self.assertEqual(
            self.demo.status()["audit"]["approvals"],
            0,
        )

        self.approve_pair()

        first = self.demo.resolve()

        self.assertTrue(first["success"])

        self.assertEqual(
            first["reason"],
            "TICKET_RESOLVED",
        )

        status = self.demo.status()

        self.assertEqual(
            status["ticket_status"],
            "resolved",
        )

        self.assertEqual(
            status["ticket_version"],
            2,
        )

        self.assertEqual(
            status["audit"],
            {
                "approvals": 2,
                "resolutions": 1,
                "consumptions": 2,
            },
        )

        replay = self.demo.resolve()

        self.assertTrue(replay["success"])

        self.assertEqual(
            replay["reason"],
            "RESOLUTION_ALREADY_EXECUTED",
        )

        self.assertTrue(
            replay["idempotent_replay"]
        )

        self.assertFalse(
            replay["ticket_updated"]
        )

        self.assertEqual(
            replay["resolution_id"],
            first["resolution_id"],
        )

        self.assertEqual(
            self.demo.status(),
            status,
        )


if __name__ == "__main__":
    unittest.main()