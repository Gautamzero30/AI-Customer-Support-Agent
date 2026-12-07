import os
import unittest
from unittest.mock import patch

for name in (
    "GEMINI_API_KEY",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_REFRESH_TOKEN",
    "DATABASE_URL",
):
    os.environ[name] = "unit-test-placeholder"

from app.ai.decide import decide
from app.ai.schemas import AgentReply, Classification, Issue


def classification(*, needs_human: bool = False) -> Classification:
    return Classification(
        section="cricket-bats",
        language="en",
        needs_human=needs_human,
        reason="The customer asks about a product.",
        acknowledgement="A colleague will reply within one business day.",
    )


class DecideTests(unittest.TestCase):
    @patch("app.ai.decide.write_reply")
    @patch("app.ai.decide.classify")
    def test_human_request_escalates_without_running_support_agent(
        self, classify_mock, write_reply_mock
    ) -> None:
        classify_mock.return_value = classification(needs_human=True)

        result = decide("Please connect me with a person.")

        self.assertEqual(result.action, "escalate")
        self.assertEqual(result.reply, classification(needs_human=True).acknowledgement)
        write_reply_mock.assert_not_called()

    @patch("app.ai.decide.write_reply")
    @patch("app.ai.decide.classify")
    def test_attachments_escalate_without_running_support_agent(
        self, classify_mock, write_reply_mock
    ) -> None:
        classify_mock.return_value = classification()

        result = decide("See attached photo.", has_attachments=True)

        self.assertEqual(result.action, "escalate")
        self.assertEqual(result.reason, "The email has attachments")
        write_reply_mock.assert_not_called()

    @patch("app.ai.decide.write_reply")
    @patch("app.ai.decide.classify")
    def test_reply_promising_an_action_is_escalated(
        self, classify_mock, write_reply_mock
    ) -> None:
        classify_mock.return_value = classification()
        write_reply_mock.return_value = AgentReply(
            action="reply",
            reply="We will ship a replacement.",
            reasoning="The customer reported a leak.",
            enough_information=True,
            promises_an_action=True,
        )

        result = decide("My board has a leak.")

        self.assertEqual(result.action, "escalate")
        self.assertEqual(result.reason, "The reply promises an action")

    @patch("app.ai.decide.write_reply")
    @patch("app.ai.decide.classify")
    def test_replacement_decision_is_escalated_with_proposed_action(
        self, classify_mock, write_reply_mock
    ) -> None:
        classify_mock.return_value = classification()
        write_reply_mock.return_value = AgentReply(
            action="reply",
            reply="We can help with this.",
            reasoning="The leak continued after the valve check.",
            enough_information=True,
            promises_an_action=False,
            issue=Issue(
                product="paddle-board",
                problem="slow-leak",
                order_number="order-1",
                days_since_delivery=30,
                valve_checked=True,
            ),
        )

        result = decide("The leak continued after the valve check.")

        self.assertEqual(result.action, "escalate")
        self.assertEqual(result.proposed_action, "new-board")

    @patch("app.ai.decide.write_reply")
    @patch("app.ai.decide.classify")
    def test_missing_pump_without_order_can_request_details(
        self, classify_mock, write_reply_mock
    ) -> None:
        classify_mock.return_value = classification()
        write_reply_mock.return_value = AgentReply(
            action="reply",
            reply="Please share your order number so we can assist.",
            reasoning="The order number is needed to arrange help.",
            enough_information=True,
            promises_an_action=False,
            issue=Issue(product="paddle-board", problem="missing-accessory"),
        )

        result = decide("Hi, the pump was not in the box. What now?")

        self.assertEqual(result.action, "reply")
        self.assertEqual(result.section, "cricket-bats")

    @patch("app.ai.decide.write_reply")
    @patch("app.ai.decide.classify")
    def test_first_contact_slow_leak_can_use_valve_check_guidance(
        self, classify_mock, write_reply_mock
    ) -> None:
        classify_mock.return_value = classification()
        write_reply_mock.return_value = AgentReply(
            action="reply",
            reply="Please follow these steps to check the valve.",
            reasoning="The paddle-board guidance answers a first-contact slow leak.",
            enough_information=True,
            promises_an_action=False,
            issue=Issue(product="paddle-board", problem="slow-leak"),
        )

        result = decide("My board is soft every morning. I think it has a leak.")

        self.assertEqual(result.action, "reply")
        self.assertEqual(result.section, "cricket-bats")

    @patch("app.ai.decide.write_reply")
    @patch("app.ai.decide.classify")
    def test_missing_pump_with_order_escalates_for_human_action(
        self, classify_mock, write_reply_mock
    ) -> None:
        classify_mock.return_value = classification()
        write_reply_mock.return_value = AgentReply(
            action="reply",
            reply="Thank you for the details. A colleague will review this.",
            reasoning="A colleague must arrange any shipment.",
            enough_information=True,
            promises_an_action=False,
            issue=Issue(
                product="paddle-board",
                problem="missing-accessory",
                order_number="112-4839201-5528341",
            ),
        )

        result = decide("My board arrived without the pump. Order 112-4839201-5528341.")

        self.assertEqual(result.action, "escalate")
        self.assertEqual(result.proposed_action, "ship-part")

    @patch("app.ai.decide.write_reply")
    @patch("app.ai.decide.classify")
    def test_unconfigured_return_policy_escalates_without_running_support_agent(
        self, classify_mock, write_reply_mock
    ) -> None:
        classify_mock.return_value = Classification(
            section="returns-and-warranty",
            language="en",
            needs_human=False,
            reason="The customer asks how to return an item.",
            acknowledgement="",
        )

        result = decide("I bought a cricket bat and want to return it. How does that work?")

        self.assertEqual(result.action, "escalate")
        self.assertEqual(result.section, "returns-and-warranty")
        write_reply_mock.assert_not_called()

    @patch("app.ai.decide.write_reply")
    @patch("app.ai.decide.classify")
    def test_unconfigured_shipping_policy_escalates_without_running_support_agent(
        self, classify_mock, write_reply_mock
    ) -> None:
        classify_mock.return_value = Classification(
            section="shipping",
            language="en",
            needs_human=False,
            reason="The customer asks about delivery.",
            acknowledgement="",
        )

        result = decide("How much does shipping cost?")

        self.assertEqual(result.action, "escalate")
        self.assertEqual(result.section, "shipping")
        write_reply_mock.assert_not_called()

    def test_deterministic_escalations_override_a_non_escalating_classification(self) -> None:
        cases = (
            "Please process a refund.",
            "What is your return period?",
            "Can I return this bat?",
            "How long does shipping take?",
            "When will my order be shipped?",
            "When will my cricket kit arrive?",
            "Can you verify my payment?",
            "I want to make a complaint.",
            "I was injured using the equipment.",
            "I will sue you.",
            "Can I have a special discount?",
            "I need a custom order.",
            "Please connect me with a person.",
            "Connect me to a human.",
            "I want to speak to someone.",
            "Let me talk to a real person.",
            "Where is my order?",
        )
        for message in cases:
            with self.subTest(message=message):
                with (
                    patch("app.ai.decide.classify", return_value=classification()),
                    patch("app.ai.decide.write_reply") as write_reply_mock,
                ):
                    result = decide(message)

                self.assertEqual(result.action, "escalate")
                write_reply_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
