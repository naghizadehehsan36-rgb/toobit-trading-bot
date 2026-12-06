import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.send_entry_notification import _read_report, build_message


class EntryNotificationTests(unittest.TestCase):
    def test_confirmed_entry_generates_explicit_telegram_message(self):
        message = build_message({
            "strategy_id": "supertrend_bollinger",
            "opened_positions": [{
                "symbol": "BTC-SWAP-USDT", "executed_quantity": "0.01",
                "average_entry_price": "65000", "action": "ENTRY",
            }],
        })
        self.assertIn("NEW POSITION CONFIRMED", message)
        self.assertIn("BTC-SWAP-USDT", message)
        self.assertIn("65000", message)

    def test_message_uses_real_newlines(self):
        message = build_message({
            "opened_positions": [{"symbol": "BTC-SWAP-USDT", "executed_quantity": "1",
                                  "average_entry_price": "65000"}],
        })
        self.assertIn("\n", message)
        self.assertNotIn("\\n", message)

    def test_no_portfolio_change_skips_notification(self):
        self.assertIsNone(build_message({"opened_positions": [], "closed_positions": []}))

    def test_report_reader_parses_pretty_printed_multiline_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "entry-report.json"
            expected = {
                "opened_positions": [{"symbol": "BTC-SWAP-USDT"}],
                "strategies": [{"strategy_id": "supertrend_bollinger", "mode": "NO_NEW_DAILY_SESSION"}],
            }
            path.write_text(json.dumps(expected, indent=2), encoding="utf-8")
            with patch("scripts.send_entry_notification.Path", return_value=path):
                self.assertEqual(_read_report(), expected)

    def test_report_reader_keeps_legacy_compact_json_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "entry-report.json"
            path.write_text('debug line\n{"opened_positions": []}\ntrailing log\n', encoding="utf-8")
            with patch("scripts.send_entry_notification.Path", return_value=path):
                self.assertEqual(_read_report(), {"opened_positions": []})


if __name__ == "__main__":
    unittest.main()
