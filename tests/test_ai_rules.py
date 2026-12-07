import unittest

from app.ai.rules import CUSTOMER_STEPS, resolve_issue
from app.ai.schemas import Issue


class ResolveIssueTests(unittest.TestCase):
    def test_slow_leak_requires_valve_check_before_escalation(self) -> None:
        issue = Issue(product="paddle-board", problem="slow-leak")

        self.assertEqual(resolve_issue(issue), "valve-check")
        self.assertIn("valve-check", CUSTOMER_STEPS)

    def test_slow_leak_recommendation_changes_after_30_days(self) -> None:
        within_30_days = Issue(
            product="paddle-board",
            problem="slow-leak",
            order_number="order-1",
            days_since_delivery=30,
            valve_checked=True,
        )
        after_30_days = Issue(
            product="paddle-board",
            problem="slow-leak",
            order_number="order-2",
            days_since_delivery=31,
            valve_checked=True,
        )

        self.assertEqual(resolve_issue(within_30_days), "new-board")
        self.assertEqual(resolve_issue(after_30_days), "patch-kit")

    def test_damaged_panel_count_determines_replacement_action(self) -> None:
        two_panels = Issue(
            product="shelving",
            problem="damaged-panels",
            order_number="order-3",
            part_numbers=["HP-S3-01", "HP-S3-02"],
        )
        three_panels = Issue(
            product="shelving",
            problem="damaged-panels",
            order_number="order-4",
            part_numbers=["HP-S3-01", "HP-S3-02", "HP-S3-03"],
        )

        self.assertEqual(resolve_issue(two_panels), "ship-panels")
        self.assertEqual(resolve_issue(three_panels), "full-replacement")

    def test_missing_order_or_part_details_stays_customer_action(self) -> None:
        issue = Issue(
            product="shelving",
            problem="missing-hardware",
            part_numbers=["HK-S"],
        )

        self.assertEqual(resolve_issue(issue), "ask-details")
        self.assertIn("ask-details", CUSTOMER_STEPS)

    def test_missing_pump_asks_for_order_number_when_not_provided(self) -> None:
        issue = Issue(product="paddle-board", problem="missing-accessory")

        self.assertEqual(resolve_issue(issue), "ask-details")

    def test_missing_pump_with_order_is_handed_to_colleague(self) -> None:
        issue = Issue(
            product="paddle-board",
            problem="missing-accessory",
            order_number="112-4839201-5528341",
        )

        self.assertEqual(resolve_issue(issue), "ship-part")


if __name__ == "__main__":
    unittest.main()
