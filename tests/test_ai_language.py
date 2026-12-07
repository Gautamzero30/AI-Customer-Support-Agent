import base64
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

for name in (
    "GEMINI_API_KEY",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_REFRESH_TOKEN",
    "DATABASE_URL",
):
    os.environ[name] = "unit-test-placeholder"

from app import pipeline
from app.ai.classifier import classify
from app.ai.decide import decide
from app.ai.language import (
    HUMAN_ACKNOWLEDGEMENTS,
    detect_customer_language,
    detect_text_language,
)
from app.ai.schemas import AgentReply, Classification, Decision

ENGLISH_REFUND = "I want my money back, this is ridiculous."
SPANISH_REFUND = "Quiero que me devuelvan mi dinero."
ENGLISH_BAT = "I need help choosing a cricket bat."
SPANISH_BAT = "Necesito ayuda para elegir un bate de críquet."
MULTILINGUAL_SAMPLES = {
    "en": "Choose a cricket bat that you can lift and control comfortably.",
    "ne": "आफूले सजिलै उठाउन र नियन्त्रण गर्न सक्ने क्रिकेट ब्याट छान्नुहोस्।",
    "hi": "ऐसा क्रिकेट बैट चुनें जिसे आप आसानी से उठा और नियंत्रित कर सकें।",
    "de": "Wählen Sie einen Cricket-Schläger, den Sie sicher kontrollieren können.",
    "ja": "自分で安定して振れる重さのクリケットバットを選んでください。",
    "ko": "자신이 안정적으로 휘두를 수 있는 무게의 크리켓 배트를 선택하세요.",
}


def model_classification(
    *,
    section: str,
    language: str,
    needs_human: bool,
    acknowledgement: str,
) -> Classification:
    return Classification(
        section=section,
        language=language,
        needs_human=needs_human,
        reason="A request needs human review.",
        acknowledgement=acknowledgement,
    )


def model_reply(reply: str) -> AgentReply:
    return AgentReply(
        action="reply",
        reply=reply,
        reasoning="The knowledge-base answer is sufficient.",
        enough_information=True,
        promises_an_action=False,
    )


class LanguageDecisionTests(unittest.TestCase):
    def test_english_refund_is_escalated_with_english_acknowledgement(self) -> None:
        output = model_classification(
            section="returns-and-warranty",
            language="en",
            needs_human=True,
            acknowledgement=HUMAN_ACKNOWLEDGEMENTS["en"],
        )
        with (
            self.assertLogs("app.ai.decide", level="INFO") as captured,
            patch("app.ai.classifier.classifier.run_sync", return_value=SimpleNamespace(output=output)),
            patch("app.ai.decide.write_reply") as write_reply,
        ):
            result = decide(ENGLISH_REFUND)

        self.assertEqual(result.action, "escalate")
        self.assertEqual(result.section, "returns-and-warranty")
        self.assertEqual(result.reply, HUMAN_ACKNOWLEDGEMENTS["en"])
        write_reply.assert_not_called()
        self.assertNotIn(ENGLISH_REFUND, "\n".join(captured.output))

    def test_detects_language_from_latest_customer_message_only(self) -> None:
        thread = (
            "Subject: Question\n\n"
            "Customer (cliente@example.com):\n"
            "Necesito ayuda para elegir un bate de críquet.\n\n"
            "Cricket supplier support (support@example.com):\n"
            "Please share your preferred bat size.\n\n"
            "Customer (cliente@example.com):\n"
            "I need help choosing a cricket bat."
        )

        detected = detect_customer_language(thread)

        self.assertIsNotNone(detected)
        self.assertEqual(detected.code, "en")

    def test_detects_short_english_bat_grip_email_from_customer_content(self) -> None:
        email = (
            "Subject: Bat grip\n\n"
            "Customer (sam@example.com):\n"
            "Hi, my bat grip needs replacing. What should I check?"
        )

        detected = detect_customer_language(email)

        self.assertIsNotNone(detected)
        self.assertEqual(detected.code, "en")

    def test_detects_german_customer_email(self) -> None:
        email = (
            "Subject: Welche Schlägergröße?\n\n"
            "Customer (lena@example.com):\n"
            "Hallo, ich bin Anfängerin. Welche Cricket-Schlägergröße passt zu mir?"
        )

        detected = detect_customer_language(email)

        self.assertIsNotNone(detected)
        self.assertEqual(detected.code, "de")
        acknowledgement_language = detect_text_language(HUMAN_ACKNOWLEDGEMENTS["de"])
        self.assertIsNotNone(acknowledgement_language)
        self.assertEqual(acknowledgement_language.code, "de")

    def test_short_language_markers_resolve_english_german_and_spanish(self) -> None:
        samples = {
            "The bat grip is missing.": "en",
            "Bat grip missing": "en",
            "Guten Tag": "de",
            "Hallo, welche Schlägergröße passt?": "de",
            "Hola, ¿cómo elijo un bate de críquet?": "es",
        }

        for text, expected_code in samples.items():
            with self.subTest(text=text):
                detected = detect_text_language(text)

                self.assertIsNotNone(detected)
                self.assertEqual(detected.code, expected_code)
                self.assertTrue(detected.high_confidence)

    def test_detects_all_required_cricket_support_languages(self) -> None:
        for expected_code, message in MULTILINGUAL_SAMPLES.items():
            with self.subTest(language=expected_code):
                detected = detect_text_language(message)
                self.assertIsNotNone(detected)
                self.assertEqual(detected.code, expected_code)

    def test_classifier_fallback_acknowledgements_cover_required_languages(self) -> None:
        for language, message in MULTILINGUAL_SAMPLES.items():
            with self.subTest(language=language):
                output = model_classification(
                    section="cricket-bats",
                    language=language,
                    needs_human=False,
                    acknowledgement="OK",
                )
                thread = f"Customer (buyer@example.com):\n{message}"
                with patch(
                    "app.ai.classifier.classifier.run_sync",
                    return_value=SimpleNamespace(output=output),
                ):
                    result = classify(thread)

                self.assertEqual(result.language, language)
                self.assertEqual(result.acknowledgement, HUMAN_ACKNOWLEDGEMENTS[language])

    def test_support_reply_language_is_verified_for_required_languages(self) -> None:
        from app.ai.agent import write_reply

        for language, message in MULTILINGUAL_SAMPLES.items():
            with self.subTest(language=language):
                thread = f"Customer (buyer@example.com):\n{message}"
                with patch(
                    "app.ai.agent.support_agent.run_sync",
                    return_value=SimpleNamespace(output=model_reply(message)),
                ):
                    result = write_reply(thread, "cricket-bats", language)

                self.assertEqual(result.action, "reply")
                self.assertEqual(result.reply, message)

    def test_parallel_first_use_keeps_language_detection_stable(self) -> None:
        emails = (
            (
                "Subject: Welche Schlägergröße?\n\n"
                "Customer (lena@example.com):\n"
                "Hallo, ich bin Anfängerin. Welche Cricket-Schlägergröße passt zu mir?"
            ),
            (
                "Subject: Bat grip\n\n"
                "Customer (sam@example.com):\n"
                "Hi, my bat grip needs replacing. What should I check?"
            ),
        )
        with (
            patch("app.ai.language._DETECTOR_FACTORY", None),
            ThreadPoolExecutor(max_workers=4) as executor,
        ):
            detections = list(executor.map(detect_customer_language, emails * 8))

        self.assertEqual([d.code for d in detections], ["de", "en"] * 8)

    def test_uncertain_short_text_remains_unidentified(self) -> None:
        self.assertIsNone(detect_text_language("OK"))
        self.assertIsNone(detect_text_language("Hallo"))

    def test_spanish_refund_is_escalated_with_spanish_acknowledgement(self) -> None:
        output = model_classification(
            section="returns-and-warranty",
            language="es",
            needs_human=True,
            acknowledgement=HUMAN_ACKNOWLEDGEMENTS["es"],
        )
        with (
            patch("app.ai.classifier.classifier.run_sync", return_value=SimpleNamespace(output=output)),
            patch("app.ai.decide.write_reply") as write_reply,
        ):
            result = decide(SPANISH_REFUND)

        self.assertEqual(result.action, "escalate")
        self.assertEqual(result.section, "returns-and-warranty")
        self.assertEqual(result.reply, HUMAN_ACKNOWLEDGEMENTS["es"])
        write_reply.assert_not_called()

    def test_english_bat_question_returns_english_support_reply(self) -> None:
        classification = model_classification(
            section="cricket-bats",
            language="en",
            needs_human=False,
            acknowledgement=HUMAN_ACKNOWLEDGEMENTS["en"],
        )
        with (
            patch("app.ai.classifier.classifier.run_sync", return_value=SimpleNamespace(output=classification)),
            patch(
                "app.ai.agent.support_agent.run_sync",
                return_value=SimpleNamespace(
                    output=model_reply("Choose a bat you can lift and control comfortably.")
                ),
            ),
        ):
            result = decide(ENGLISH_BAT)

        self.assertEqual(result.action, "reply")
        self.assertIn("control", result.reply.lower())

    def test_spanish_bat_question_returns_spanish_support_reply(self) -> None:
        classification = model_classification(
            section="cricket-bats",
            language="es",
            needs_human=False,
            acknowledgement=HUMAN_ACKNOWLEDGEMENTS["es"],
        )
        with (
            patch("app.ai.classifier.classifier.run_sync", return_value=SimpleNamespace(output=classification)),
            patch(
                "app.ai.agent.support_agent.run_sync",
                return_value=SimpleNamespace(
                    output=model_reply(
                        "Elija un bate de críquet que pueda levantar y controlar cómodamente."
                    )
                ),
            ),
        ):
            result = decide(SPANISH_BAT)

        self.assertEqual(result.action, "reply")
        self.assertIn("bate", result.reply.lower())

    def test_wrong_language_classifier_ack_uses_english_fallback(self) -> None:
        output = model_classification(
            section="returns-and-warranty",
            language="es",
            needs_human=True,
            acknowledgement=HUMAN_ACKNOWLEDGEMENTS["es"],
        )
        with patch(
            "app.ai.classifier.classifier.run_sync",
            return_value=SimpleNamespace(output=output),
        ) as run_sync:
            result = classify(ENGLISH_REFUND)

        self.assertEqual(result.acknowledgement, HUMAN_ACKNOWLEDGEMENTS["en"])
        self.assertEqual(result.language, "en")
        self.assertTrue(result.needs_human)
        run_sync.assert_called_once()

    def test_refund_handoff_is_preserved_in_english_and_spanish(self) -> None:
        cases = (
            (ENGLISH_REFUND, "en", HUMAN_ACKNOWLEDGEMENTS["en"]),
            (SPANISH_REFUND, "es", HUMAN_ACKNOWLEDGEMENTS["es"]),
        )
        for customer_message, language, acknowledgement in cases:
            with self.subTest(language=language):
                classification = model_classification(
                    section="returns-and-warranty",
                    language=language,
                    needs_human=True,
                    acknowledgement=acknowledgement,
                )
                with (
                    patch(
                        "app.ai.classifier.classifier.run_sync",
                        return_value=SimpleNamespace(output=classification),
                    ),
                    patch("app.ai.decide.write_reply") as write_reply,
                ):
                    result = decide(customer_message)

                self.assertEqual(result.action, "escalate")
                write_reply.assert_not_called()

    def test_mismatched_support_reply_escalates_using_verified_ack(self) -> None:
        classification = model_classification(
            section="cricket-bats",
            language="en",
            needs_human=False,
            acknowledgement=HUMAN_ACKNOWLEDGEMENTS["en"],
        )
        with (
            patch("app.ai.classifier.classifier.run_sync", return_value=SimpleNamespace(output=classification)),
            patch(
                "app.ai.agent.support_agent.run_sync",
                return_value=SimpleNamespace(output=model_reply("Compruebe la válvula.")),
            ),
        ):
            result = decide(ENGLISH_BAT)

        self.assertEqual(result.action, "escalate")
        self.assertEqual(result.reply, HUMAN_ACKNOWLEDGEMENTS["en"])

    def test_unidentified_language_escalates_without_sending_an_email(self) -> None:
        with patch("app.ai.classifier.classifier.run_sync") as run_sync:
            result = decide("OK")
        run_sync.assert_not_called()
        self.assertEqual(result.action, "escalate")
        self.assertIsNone(result.reply)

        payload = {
            "headers": [
                {"name": "From", "value": "Customer <customer@example.com>"},
                {"name": "Subject", "value": "Question"},
            ],
            "mimeType": "text/plain",
            "body": {"data": base64.urlsafe_b64encode(b"OK").decode()},
        }
        message = {"id": "message-id", "threadId": "thread-id", "payload": payload}

        class FakeGmail:
            address = "support@example.com"

            def get_message(self, message_id: str) -> dict:
                return message

            def get_thread(self, thread_id: str) -> dict:
                return {"messages": [message]}

            def is_escalated(self, thread: dict) -> bool:
                return False

            def add_label(self, message_id: str, label: str) -> None:
                pass

            def send_reply(self, message: dict, body: str) -> dict:
                raise AssertionError("No email may be sent without a verified-language reply.")

        with (
            patch("app.pipeline.db.upsert_ticket", return_value=1),
            patch("app.pipeline.db.save_message") as save_message,
            patch("app.pipeline.db.update_ticket") as update_ticket,
            patch(
                "app.pipeline.decide",
                return_value=Decision(
                    action="escalate",
                    section="other",
                    reply=None,
                    reason="Customer language could not be identified.",
                ),
            ),
        ):
            status, _ = pipeline.process(FakeGmail(), "message-id")

        self.assertEqual(status, "processed")
        self.assertEqual(save_message.call_count, 1)
        update_ticket.assert_called_once_with(1, "escalated", "other", None)


if __name__ == "__main__":
    unittest.main()
