"""Configurable conservative X prices, in US dollars."""

from vessel.types import Json

DEFAULT_PRICES = {
    "mention_read": 0.005, "dm_event_read": 0.010, "post_read": 0.005, "user_read": 0.010,
    "post_create": 0.015, "post_create_link": 0.200, "like": 0.015, "repost": 0.015, "dm_create": 0.015,
    "media_upload": 0.015, "chat_event_read": 0.010, "chat_send": 0.015,
    "image_lookup_post": 0.010, "chat_media_download": 0.0,
}


def prices(settings: Json) -> dict[str, float]:
    return {**DEFAULT_PRICES, **settings.get("prices", {})}
