"""Tests for end-to-end lifecycle evaluation scenarios."""

import unittest

from unittest.mock import patch

from src.evaluate_lifecycle import (
    SCENARIOS,
    run_evaluation,
)


class TestLifecycleEvaluation(unittest.TestCase):

    def test_all_lifecycle_scenarios_pass(self):
        result = run_evaluation()

        self.assertEqual(result["total"], 6)

        self.assertEqual(
            result["passed"],
            result["total"],
            result["results"],
        )

        self.assertEqual(result["failed"], 0)
        self.assertEqual(result["pass_rate"], 1.0)

    @patch("src.evaluate_lifecycle.run_scenario")
    def test_failed_scenario_is_counted(self, mock_run):
        mock_run.side_effect = [
            {
                "scenario": scenario.name,
                "passed": index != 0,
            }
            for index, scenario in enumerate(SCENARIOS)
        ]

        result = run_evaluation()

        self.assertEqual(result["total"], 6)
        self.assertEqual(result["passed"], 5)
        self.assertEqual(result["failed"], 1)

        self.assertAlmostEqual(
            result["pass_rate"],
            5 / 6,
        )


if __name__ == "__main__":
    unittest.main()