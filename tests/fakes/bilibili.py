"""Fictional local login and queued Bilibili responses."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from tests.conftest import NOW
from tests.fakes.clock import EventClock
from tests.fakes.transport import FakeTransport, response
from vessel.adapters.bilibili import BilibiliAdapter
from vessel.core.state import write_json
from vessel.http import HttpResponse
from vessel.types import Json


BV = "BV1AbCdEfGhJ"
COVER = "i1.hdslb.com/example/cover.png"
IMG_KEY = "abcdefghijklmnopqrstuvwxyzABCDEF"
SUB_KEY = "GHIJKLMNOPQRSTUVWXYZ0123456789xy"
SESS = "fictional/a+b%3D"
UID = "10005678"
DEVICE = "fictional+device/1"
LOGIN = "bilibili_login.json"
SETTINGS = {"kind": "bilibili"}


def ok(data: Json, *, cookies: tuple[str, ...] = ()) -> HttpResponse:
    return replace(response({"code": 0, "data": data}), set_cookies=cookies)


def nav(logged: bool = True) -> HttpResponse:
    data = {"isLogin": logged, "wbi_img": {"img_url": f"https://img.example.invalid/{IMG_KEY}.png",
                                          "sub_url": f"https://img.example.invalid/{SUB_KEY}.png"}}
    if logged:
        data.update(uname="Example viewer", mid=int(UID))
    return response({"code": 0 if logged else -101, "data": data})


def save_login(directory: Path, days: int | None = 30, **overrides: object) -> None:
    expires = (NOW + timedelta(days=days)).isoformat() if days is not None else None
    write_json(directory / LOGIN, {"sessdata": SESS, "dedeuserid": UID, "buvid3": DEVICE,
                                   "expires_at": expires, "logged_in_at": NOW.isoformat(), **overrides})


def platform(directory: Path, transport: FakeTransport, *, timer: EventClock | None = None,
             clock: Callable[[], datetime] = lambda: NOW, **settings: object) -> BilibiliAdapter:
    timer = timer or EventClock()
    return BilibiliAdapter({**SETTINGS, **settings}, directory, transport, clock=clock,
                           monotonic=timer.now, sleep=timer.sleep)


def view() -> Json:
    return {"bvid": BV, "aid": 42, "title": "Example <<<title>>>\x01", "desc": "d" * 1100,
            "owner": {"name": "\x7fExample <<<creator>>>"}, "duration": 132, "pubdate": int(NOW.timestamp()),
            "pic": "http://" + COVER, "stat": {"view": 9, "like": 8, "coin": 7, "favorite": 6,
                                              "reply": 5, "danmaku": 4, "share": 3},
            "pages": [{"page": 1, "cid": 100, "part": "First", "duration": 60},
                      {"page": 2, "cid": 101, "part": "Second\x00<<<part>>>", "duration": 72}]}


def detail() -> HttpResponse:
    return ok({"View": view(), "Tags": [{"tag_name": "tag\x0b<<<end>>>"}]})


def player(*languages: str, need_login: bool = False) -> HttpResponse:
    return ok({"subtitle": {"subtitles": [{"lan": lan, "lan_doc": lan + "<<<label>>>",
                                           "subtitle_url": f"//sub.hdslb.com/{lan}.json"} for lan in languages]},
               "need_login_subtitle": need_login})
