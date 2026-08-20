import importlib.util
import json
import unittest
from copy import deepcopy
from pathlib import Path


ROOT = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location(
    "estimate_ops04_monthly_cost", ROOT / "estimate-ops04-monthly-cost.py"
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class Ops04CostEstimateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.snapshot = json.loads(
            (ROOT / "ops04-cost-assumptions.json").read_text(encoding="utf-8")
        )

    def ready_snapshot(self) -> dict:
        value = deepcopy(self.snapshot)
        value["deploymentGate"]["priceEligibilitySignal"] = "AVAILABLE"
        for metric in value["p2NewObservability"]["metricInventory"]:
            metric["seriesPerRelease"] = 1
        for log_group in value["p2NewObservability"]["centralLogInventory"]:
            log_group["ingestionGbPerGroupMonth"] = "0.10"
        value["p2NewObservability"]["metricApiSamples"] = 1_000_000
        return value

    def test_current_inventory_blocks_deployment_and_does_not_claim_t5_pass(self) -> None:
        result = MODULE.estimate(self.snapshot)

        self.assertEqual("BLOCKED_REAPPROVAL", result["status"])
        self.assertFalse(result["deploymentAllowed"])
        self.assertIsNone(result["estimatedMonthlyCostUsd"])
        self.assertIn("PRICE_ELIGIBILITY_SIGNAL_MISSING", result["reasons"])
        self.assertIn("METRIC_SERIES_NOT_BOUNDED", result["reasons"])
        self.assertIn("METRIC_SERIES_LIMIT_EXCEEDED", result["reasons"])
        self.assertIn("LOG_INGESTION_NOT_MEASURED", result["reasons"])
        self.assertIn("KNOWN_MONTHLY_COST_LOWER_BOUND_EXCEEDED", result["reasons"])
        self.assertGreater(
            float(result["p2NewObservability"]["knownMonthlyCostLowerBoundUsd"]),
            10.0,
        )
        self.assertGreater(
            result["p2NewObservability"]["knownApplicationMetricSeries"],
            result["p2NewObservability"]["maximumApplicationMetricSeries"],
        )
        self.assertFalse(result["existingHostObservability"]["includedInP2Budget"])

    def test_complete_bounded_inventory_can_pass_t5(self) -> None:
        result = MODULE.estimate(self.ready_snapshot())

        self.assertEqual("PASS", result["status"])
        self.assertTrue(result["deploymentAllowed"])
        self.assertEqual([], result["reasons"])
        self.assertIsNotNone(result["estimatedMonthlyCostUsd"])
        self.assertLessEqual(float(result["estimatedMonthlyCostUsd"]), 10.0)

    def test_t5_budget_overrun_requires_reapproval(self) -> None:
        value = self.ready_snapshot()
        value["p2NewObservability"]["totalDashboardCount"] = 10
        value["p2NewObservability"]["freeDashboardCount"] = 0

        result = MODULE.estimate(value)

        self.assertEqual("BLOCKED_REAPPROVAL", result["status"])
        self.assertFalse(result["deploymentAllowed"])
        self.assertIn("MONTHLY_BUDGET_EXCEEDED", result["reasons"])
        self.assertGreater(float(result["estimatedMonthlyCostUsd"]), 10.0)

    def test_t4_missing_assumption_is_not_reported_as_zero(self) -> None:
        value = self.ready_snapshot()
        del value["p2NewObservability"]["bytesPerDataPoint"]

        result = MODULE.estimate(value)

        self.assertEqual("NO_OBSERVATION", result["status"])
        self.assertFalse(result["deploymentAllowed"])
        self.assertIsNone(result["estimatedMonthlyCostUsd"])

    def test_boolean_metric_series_is_rejected(self) -> None:
        value = self.ready_snapshot()
        value["p2NewObservability"]["metricInventory"][0]["seriesPerRelease"] = True

        result = MODULE.estimate(value)

        self.assertEqual("NO_OBSERVATION", result["status"])
        self.assertEqual(["METRIC_INVENTORY_INVALID"], result["reasons"])


if __name__ == "__main__":
    unittest.main()
