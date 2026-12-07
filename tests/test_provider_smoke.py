import os
import unittest
from unittest.mock import patch


class ProviderSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if os.getenv("RUN_PROVIDER_INTEGRATION_TESTS") != "1":
            raise unittest.SkipTest("Set RUN_PROVIDER_INTEGRATION_TESTS=1 to run live provider checks")
        if os.getenv("PROVIDER_TEST_CREDENTIALS_ROTATED") != "1":
            raise unittest.SkipTest(
                "Rotate provider keys first, then set PROVIDER_TEST_CREDENTIALS_ROTATED=1"
            )

        for name in (
            "GOOGLE_CLIENT_ID",
            "GOOGLE_CLIENT_SECRET",
            "GOOGLE_REFRESH_TOKEN",
            "DATABASE_URL",
        ):
            os.environ.setdefault(name, "provider-smoke-test")

        from dotenv import load_dotenv

        load_dotenv()
        missing = [name for name in ("GEMINI_API_KEY",) if not os.getenv(name)]
        if missing:
            raise unittest.SkipTest(f"Set {', '.join(missing)} in .env or the environment")
        if os.getenv("GEMINI_API_KEY") == "unit-test-placeholder":
            raise unittest.SkipTest("Run provider checks in a separate test process")

    def test_gemini_returns_structured_classification(self) -> None:
        from app.ai.classifier import classify
        from app.ai.schemas import Classification

        result = classify(
            "Subject: Choosing a cricket bat\n"
            "Customer: I am a beginner. How should I choose a bat I can control?"
        )

        self.assertIsInstance(result, Classification)
        self.assertEqual(result.section, "cricket-bats")
        self.assertFalse(result.needs_human)

    def test_gemini_uses_knowledge_tools_and_returns_agent_reply(self) -> None:
        from app.ai import agent
        from app.ai.schemas import AgentReply

        sections = {
            "brand-and-tone": "Be warm, concise, and helpful.",
            "escalation-rules": "Escalate safety, legal, refund, and person requests.",
            "cricket-bats": (
                "Choose a bat the player can lift, swing, and control repeatedly. "
                "Use the manufacturer's size guide."
            ),
        }

        def get_section(section: str) -> list[dict[str, str]]:
            return [{"title": section, "content": sections[section]}]

        with (
            patch.object(agent.db, "get_section", side_effect=get_section) as get_section_mock,
            patch.object(agent.db, "list_sections", return_value=list(sections)),
        ):
            result = agent.write_reply(
                "Subject: Choosing a cricket bat\n"
                "Customer: I am a beginner. How should I choose a bat I can control?",
                "cricket-bats",
            )

        self.assertIsInstance(result, AgentReply)
        self.assertEqual(result.action, "reply")
        self.assertTrue(result.reply.strip())
        self.assertTrue(result.enough_information)
        for section in ("brand-and-tone", "escalation-rules", "cricket-bats"):
            get_section_mock.assert_any_call(section)


if __name__ == "__main__":
    unittest.main()
