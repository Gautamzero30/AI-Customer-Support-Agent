import os
import unittest
from unittest.mock import MagicMock, patch

for name in (
    "GEMINI_API_KEY",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_REFRESH_TOKEN",
    "DATABASE_URL",
):
    os.environ[name] = "unit-test-placeholder"

from app import pipeline
from app.gmail import PROCESSED_LABEL


class HandleMessageTests(unittest.TestCase):
    def test_in_progress_event_is_not_marked_processed(self) -> None:
        gmail = MagicMock()
        event = {
            "id": 12,
            "attempts": 1,
            "status": "processing",
            "claimed": False,
        }

        with (
            patch.object(pipeline.db, "start_event", return_value=event),
            patch.object(pipeline, "process") as process,
        ):
            pipeline.handle_message(gmail, "message-1")

        gmail.add_label.assert_not_called()
        process.assert_not_called()

    def test_completed_event_gets_processed_label(self) -> None:
        gmail = MagicMock()
        event = {
            "id": 12,
            "attempts": 1,
            "status": "processed",
            "claimed": False,
        }

        with (
            patch.object(pipeline.db, "start_event", return_value=event),
            patch.object(pipeline, "process") as process,
        ):
            pipeline.handle_message(gmail, "message-1")

        gmail.add_label.assert_called_once_with("message-1", PROCESSED_LABEL)
        process.assert_not_called()

    def test_persists_completion_before_adding_processed_label(self) -> None:
        calls = []
        gmail = MagicMock()
        gmail.add_label.side_effect = lambda *args: calls.append("label")
        event = {
            "id": 12,
            "attempts": 1,
            "status": "processing",
            "claimed": True,
        }

        with (
            patch.object(pipeline.db, "start_event", return_value=event),
            patch.object(
                pipeline,
                "process",
                return_value=("processed", {"action": "reply", "section": "cricket-bats"}),
            ),
            patch.object(
                pipeline.db,
                "finish_event",
                side_effect=lambda *args: calls.append("finish"),
            ),
        ):
            pipeline.handle_message(gmail, "message-1")

        self.assertEqual(calls, ["finish", "label"])

    def test_processed_label_failure_does_not_fail_completed_event(self) -> None:
        gmail = MagicMock()
        gmail.add_label.side_effect = RuntimeError("Gmail label update failed")
        event = {
            "id": 12,
            "attempts": 1,
            "status": "processing",
            "claimed": True,
        }

        with (
            patch.object(pipeline.db, "start_event", return_value=event),
            patch.object(
                pipeline,
                "process",
                return_value=("processed", {"action": "reply", "section": "cricket-bats"}),
            ),
            patch.object(pipeline.db, "finish_event") as finish_event,
            patch.object(pipeline.db, "fail_event") as fail_event,
            self.assertRaisesRegex(RuntimeError, "Gmail label update failed"),
        ):
            pipeline.handle_message(gmail, "message-1")

        finish_event.assert_called_once_with(
            12,
            "processed",
            {"action": "reply", "section": "cricket-bats"},
        )
        fail_event.assert_not_called()


if __name__ == "__main__":
    unittest.main()
