"""Best-effort Telegram notifications; secrets are read only from the environment."""
from __future__ import annotations

import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TelegramNotificationError(RuntimeError):
    """A sanitized Telegram delivery error that never exposes the bot token."""


def notify_telegram(message: str, *, timeout: float = 10.0) -> dict[str, object]:
    """Send one plain-text Telegram message without affecting trading execution."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return {"status": "skipped", "reason": "telegram_secrets_missing"}

    payload = json.dumps({"chat_id": chat_id, "text": str(message)}).encode("utf-8")
    request = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raise TelegramNotificationError(f"Telegram HTTP error {exc.code}") from None
    except (URLError, TimeoutError, OSError):
        raise TelegramNotificationError("Telegram network request failed") from None
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise TelegramNotificationError("Telegram returned an invalid response") from None

    if not isinstance(result, dict) or result.get("ok") is not True:
        raise TelegramNotificationError("Telegram rejected the notification")
    message_id = (result.get("result") or {}).get("message_id")
    return {"status": "sent", "message_id": message_id}


def notify_telegram_safely(message: str) -> dict[str, object]:
    """Return a sanitized status; notification failures must never stop risk management."""
    try:
        return notify_telegram(message)
    except TelegramNotificationError as exc:
        return {"status": "failed", "reason": str(exc)}
