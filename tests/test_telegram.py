import io
import json
import os
import unittest
from unittest.mock import patch

from toobit.telegram import notify_telegram, notify_telegram_safely


class TelegramNotificationTests(unittest.TestCase):
    def test_missing_secrets_skip_notification(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                notify_telegram("test"),
                {"status": "skipped", "reason": "telegram_secrets_missing"},
            )

    @patch("toobit.telegram.urlopen")
    def test_sends_message_using_environment_secrets(self, urlopen):
        response = io.BytesIO(json.dumps({
            "ok": True, "result": {"message_id": 123},
        }).encode())
        urlopen.return_value.__enter__.return_value = response
        with patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_CHAT_ID": "12345",
        }, clear=True):
            result = notify_telegram("hello")
        self.assertEqual(result, {"status": "sent", "message_id": 123})
        request = urlopen.call_args.args[0]
        self.assertIn("test-token", request.full_url)
        self.assertEqual(json.loads(request.data)["chat_id"], "12345")
        self.assertEqual(json.loads(request.data)["text"], "hello")

    @patch("toobit.telegram.urlopen", side_effect=OSError("private transport detail"))
    def test_delivery_failure_is_sanitized_and_non_fatal(self, _urlopen):
        with patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN": "test-token",
            "TELEGRAM_CHAT_ID": "12345",
        }, clear=True):
            result = notify_telegram_safely("hello")
        self.assertEqual(result, {
            "status": "failed", "reason": "Telegram network request failed",
        })
        self.assertNotIn("test-token", str(result))


if __name__ == "__main__":
    unittest.main()
