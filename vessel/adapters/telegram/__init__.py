"""Private Telegram conversations using the standard-library transport."""

from vessel.adapters.telegram.adapter import TelegramAdapter
from vessel.adapters.telegram.client import TelegramError

__all__ = ["TelegramAdapter", "TelegramError"]
