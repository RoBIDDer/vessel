"""X Chat reads and writes through the browser's already unlocked, rendered view."""

from __future__ import annotations

import base64
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta
import hashlib
import json
import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from vessel.adapters.x import browser_selectors as selectors
from vessel.adapters.x.adapter import _normalized_text
from vessel.adapters.x.chat import api_conversation, pending_key
from vessel.browser.cdp_driver import MAX_BODY
from vessel.browser.types import BrowserError, BrowserStep, PageSnapshot
from vessel.images.common import checked_image, dimensions
from vessel.types import FetchedImage, InboundEvent, Json, OpenedConversation, ReconcileResult, Scope, ToolResult, aware

if TYPE_CHECKING:
    from vessel.adapters.x.browser_adapter import XBrowserAdapter

_LOCKED = "X Chat is locked by a passcode; unlock it manually in the browser"
_MESSAGE_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_SEEN_LIMIT = 500

# Only inspect the presence of a numeric input. Never read a credential or interact with it.
_DOM = f"""
    const root = document.querySelector('{selectors.CHAT_SHADOW_HOST}')?.shadowRoot || document;
    const overlay = document.querySelector('{selectors.CHAT_SHADOW_OVERLAYS}')?.shadowRoot;
    const inbox = () => root.querySelector('{selectors.CHAT_INBOX_PANEL}');
    const panel = () => root.querySelector('{selectors.CHAT_CONVERSATION_PANEL}');
    const list = () => panel()?.querySelector('{selectors.CHAT_MESSAGE_LIST}');
    const numeric = 'input[inputmode="numeric"], input[type="number"], input[autocomplete="one-time-code"]';
    const locked = () => !inbox() && !panel() && Boolean(
        root.querySelector(numeric) || overlay?.querySelector(numeric) || document.querySelector(numeric));
    const wait = ms => new Promise(resolve => setTimeout(resolve, ms));
    const info = () => ({{locked: locked(), url_path: location.pathname}});
"""
_PROBE = "(() => {" + _DOM + "return info();})()"
_BEFORE_SEND = "(() => {" + _DOM + """
    const ids = Array.from(list()?.querySelectorAll("[data-dm-message-row]") || [],
                           row => row.dataset.dmMessageRow);
    window.__vesselBeforeSendIds = ids;
    return {...info(), before_ids: ids};
})()"""

_INBOX = "(async () => {" + _DOM + r"""
    // The filter switches the virtual list asynchronously after the menu closes.
    await wait(400);
    if (locked() || !inbox()) return info();
    const items = [];
    for (const el of inbox().querySelectorAll('[data-testid^="dm-conversation-item-"]')) {
        const match = /^dm-conversation-item-([0-9]+:[0-9]+)$/.exec(el.dataset.testid);
        if (!match) continue;
        const link = el.closest("a") || el.querySelector("a");
        items.push({conversation: match[1], testid: el.dataset.testid, href: link?.getAttribute("href"),
                    preview: el.innerText || el.getAttribute("aria-description") || "", unread: true,
                    newest_at: el.querySelector("time")?.dateTime});
    }
    return {...info(), items};
})()"""

_ROWS = """
    const rows = () => Array.from(list()?.querySelectorAll("[data-dm-message-row]") || []);
    const images = row => Array.from(row.querySelectorAll('img[src^="blob:"]')).filter(
        img => !img.closest('[data-testid*="avatar" i], [class*="avatar" i]'));
    const size = img => ({width: img.naturalWidth || img.width, height: img.naturalHeight || img.height});
"""
_MESSAGES = "(async () => {" + _DOM + _ROWS + """
    let prev = "";
    let stable = 0;
    for (let i = 0; i < 40 && !locked(); i++) {
        await wait(150);
        const current = rows();
        const pending = current.some(row => row.dataset.sendStatus === "pending" || row.dataset.sendStatus === "sending");
        const sig = current.map(row => row.dataset.dmMessageRow).join(",");
        if (list() && !pending && sig && sig === prev) {
            stable += 1;
            if (stable >= 10) break;
        } else {
            prev = sig;
            stable = 0;
        }
    }
    if (locked() || !list()) return info();
    const bounds = list().getBoundingClientRect();
    if (!bounds.width) return info();
    const messages = [];
    for (const row of rows()) {
        const id = row.dataset.dmMessageRow;
        const text = row.querySelector('[data-testid="message-text-' + CSS.escape(id) + '"]');
        const bubble = row.querySelector('[data-testid="message-' + CSS.escape(id) + '"]') || row;
        let rect = bubble.getBoundingClientRect();
        if (rect.width >= bounds.width) rect = (text || images(row)[0] || bubble).getBoundingClientRect();
        if (!rect.width) continue;
        const time = row.querySelector("time");
        messages.push({id, own: (rect.left + rect.width / 2 - bounds.left) / bounds.width >= 0.5,
                       text: text?.innerText || "", status: row.dataset.sendStatus,
                       time_text: time?.dateTime || time?.innerText || "",
                       images: images(row).map((img, index) => ({index, ...size(img)}))});
    }
    if (rows().length && !messages.length) return info();
    return {...info(), messages};
})()"""

_SEND_MESSAGES = "(async () => {" + _DOM + _ROWS + """
    const before = new Set(Array.isArray(window.__vesselBeforeSendIds) ? window.__vesselBeforeSendIds : []);
    for (let i = 0; i < 100 && !locked(); i++) {
        const current = rows();
        const added = current.filter(row => row.dataset.dmMessageRow && !before.has(row.dataset.dmMessageRow));
        if (added.some(row => row.dataset.sendStatus === "failed")) break;
        if (added.some(row => row.dataset.sendStatus === "sent")) {
            // Allow X Chat's worker to flush server ACK and IndexedDB before closing the tab.
            await wait(800);
            break;
        }
        await wait(100);
    }
    if (locked() || !list()) return info();
    const bounds = list().getBoundingClientRect();
    if (!bounds.width) return info();
    const messages = [];
    for (const row of rows()) {
        const id = row.dataset.dmMessageRow;
        const text = row.querySelector('[data-testid="message-text-' + CSS.escape(id) + '"]');
        const bubble = row.querySelector('[data-testid="message-' + CSS.escape(id) + '"]') || row;
        let rect = bubble.getBoundingClientRect();
        if (rect.width >= bounds.width) rect = (text || images(row)[0] || bubble).getBoundingClientRect();
        if (!rect.width) continue;
        const time = row.querySelector("time");
        messages.push({id, own: (rect.left + rect.width / 2 - bounds.left) / bounds.width >= 0.5,
                       text: text?.innerText || "", status: row.dataset.sendStatus,
                       time_text: time?.dateTime || time?.innerText || "",
                       images: images(row).map((img, index) => ({index, ...size(img)}))});
    }
    if (rows().length && !messages.length) return info();
    return {...info(), messages};
})()"""


def _image_script(identity: str, index: int) -> str:
    return "(async () => {" + _DOM + _ROWS + f"""
    const find = () => list()?.querySelector('[data-dm-message-row="{identity}"]');
    let img;
    for (let i = 0; i < 30 && !locked(); i++) {{
        const row = find();
        if (row && (img = images(row)[{index}])) break;
        await wait(100);
    }}
    if (locked() || !img || !img.src.startsWith("blob:")) return info();
    const response = await fetch(img.src);
    if (!response.ok) return info();
    const blob = await response.blob();
    if (blob.size > {MAX_BODY}) return info();
    const bytes = new Uint8Array(await blob.arrayBuffer());
    let binary = "";
    for (let i = 0; i < bytes.length; i += 32768)
        binary += String.fromCharCode(...bytes.subarray(i, i + 32768));
    return {{...info(), data_b64: btoa(binary), mime: blob.type, ...size(img)}};
}})()"""


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            return aware(datetime.fromisoformat(value))
        except ValueError:
            pass
    return None


def _participant(conversation: object, account: str) -> str | None:
    if not isinstance(conversation, str) or not re.fullmatch(r"[0-9]+:[0-9]+", conversation):
        return None
    users = conversation.split(":")
    if users.count(account) != 1:
        return None
    return users[1] if users[0] == account else users[0]


def _matches(row: Json, text: str) -> bool:
    if not text.strip():
        return bool(row.get("images"))
    # Public-post normalization can erase a message consisting entirely of a URL or handle.
    body = row.get("text", "")
    expected = _normalized_text(text)
    return _normalized_text(body) == expected if expected else body.strip() == text.strip()


def check_scope(scope: Scope, account: str, args: Json) -> None:
    if (scope.kind != "dm" or scope.platform != "x" or not scope.user_id
            or _participant(scope.conversation_id, account) != scope.user_id
            or args.get("conversation_id", scope.conversation_id) != scope.conversation_id
            or args.get("recipient_id", scope.user_id) != scope.user_id):
        raise PermissionError("X Chat requires the current private conversation and its participant")


def _messages(data: Json) -> list[Json]:
    rows = data.get("messages")
    if not isinstance(rows, list):
        raise BrowserError("unparsable", "Missing X Chat message list")
    messages: dict[str, Json] = {}
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not _MESSAGE_ID.fullmatch(row["id"]) or type(row.get("own")) is not bool
                or not isinstance(row.get("text", ""), str) or not isinstance(row.get("images", []), list)):
            raise BrowserError("unparsable", "Invalid X Chat message")
        messages[row["id"]] = row
    return list(messages.values())


class XBrowserChat:
    def __init__(self, owner: XBrowserAdapter) -> None:
        self.owner = owner

    @property
    def data(self) -> Json:
        data = self.owner.data.setdefault("browser_chat", {})
        data.setdefault("listing", [])
        data.setdefault("conversations", {})
        data.setdefault("seen_requests", {})
        data.setdefault("received", [])
        data.setdefault("paused_until", None)
        return data

    def checkpoint(self) -> None:
        if self.owner.media_checkpoint is not None:
            self.owner.media_checkpoint()

    def _state(self, conversation: str) -> Json:
        return self.data["conversations"].setdefault(conversation, {
            "seen_ids": [], "pending_ids": [], "last_fingerprint": None, "is_request": False,
        })

    def _visit(self, kind: str, script: str, *, conversation: str = "", steps: tuple[BrowserStep, ...] = (),
               text: str = "", send_key: str | None = None) -> Json:
        url = selectors.CHAT_URL
        if conversation:
            if not _participant(conversation, self.owner.account_id):
                raise BrowserError("unparsable", "Invalid X Chat conversation")
            url = selectors.CHAT_CONVERSATION_URL.format(conversation=api_conversation(conversation))
        expected = urlsplit(url)

        def verify(page: PageSnapshot) -> None:
            result = page.evaluated if isinstance(page.evaluated, dict) else {}
            try:
                current = urlsplit(page.url)
            except ValueError:
                raise BrowserError("unparsable", "Invalid X Chat URL") from None
            path = current.path.rstrip("/")
            if (path.lower().startswith(selectors.CHAT_PIN_PATHS) or result.get("locked") is True
                    or any(marker in field.casefold() for marker in selectors.CHAT_LOCK_MARKERS
                           for field in (page.title, page.text, page.html_excerpt))):
                raise BrowserError("chat_locked", _LOCKED)
            self.owner._preflight_account(page)
            allowed_paths = {expected.path}
            if kind == "chat_inbox":
                allowed_paths.add(expected.path + "/requests")
            url_path = str(result.get("url_path", current.path)).rstrip("/")
            if (current.scheme != expected.scheme or current.netloc != expected.netloc
                    or path not in allowed_paths or url_path not in allowed_paths):
                raise BrowserError("unparsable", "Unexpected X Chat conversation URL")
            if send_key and "before_ids" in result:
                # Keep the baseline with the attempt even if the socket closes on mousePressed.
                state = self._state(conversation)
                baseline = {"key": send_key, "ids": result["before_ids"]}
                if state.get("before_send") != baseline:
                    state["before_send"] = baseline
                    self.checkpoint()

        page = self.owner.browser.run_steps(
            url, steps, wait_patterns=selectors.WAIT_PATTERNS[kind], capture_patterns=selectors.CAPTURE_PATTERNS[kind],
            login_paths=selectors.LOGIN_PATHS, challenge_paths=selectors.CHALLENGE_PATHS,
            challenge_markers=selectors.CHALLENGE_MARKERS, preflight=verify, evaluate=script,
            secrets=(text,) if text else (),
        )
        try:
            verify(page)
            if send_key and page.committed is False:
                raise BrowserError("unavailable", "X Chat send button was not clicked")
            if not isinstance(page.evaluated, dict):
                if send_key:
                    raise BrowserError("unparsable", "Missing X Chat send confirmation")
                raise BrowserError("unparsable", "Missing X Chat view")
            if kind == "chat_inbox" and page.skipped_steps:
                # No evidence that the intended filter was applied. Never treat all chats as requests.
                return {"items": []}
            return page.evaluated
        except BrowserError as error:
            error.committed = page.committed if page.committed is not None else bool(send_key)
            raise

    def _inbox(self, option: str) -> dict[str, Json]:
        data = self._visit("chat_inbox", _INBOX, steps=(
            BrowserStep("wait_selector", selectors.CHAT_INBOX_PANEL, preflight_evaluate=_PROBE),
            BrowserStep("click", selectors.CHAT_DROPDOWN_TRIGGER, optional=True, preflight_evaluate=_PROBE),
            BrowserStep("click", option, optional=True, preflight_evaluate=_PROBE),
        ))
        if not isinstance(data.get("items"), list):
            raise BrowserError("unparsable", "Missing X Chat inbox")
        items: dict[str, Json] = {}
        previous = {item["conversation"]: item for item in self.data["listing"]}
        for item in data["items"]:
            if not isinstance(item, dict):
                continue
            conversation = item.get("conversation")
            participant = _participant(conversation, self.owner.account_id)
            if not participant or (item.get("unread") is False and option == selectors.CHAT_DROPDOWN_UNREAD):
                continue
            testid = "dm-conversation-item-" + conversation
            if item.get("testid", testid) != testid:
                continue
            expected = selectors.CHAT_CONVERSATION_URL.format(conversation=api_conversation(conversation))
            href = item.get("href")
            if href and href not in (expected, urlsplit(expected).path):
                continue
            fingerprint = hashlib.sha256(str(item.get("preview") or "").encode("utf-8")).hexdigest()
            created = _timestamp(item.get("newest_at"))
            old = previous.get(conversation)
            if created is None and old and old.get("fingerprint") == fingerprint:
                created = _timestamp(old.get("newest_at"))
            if created is None:
                created = aware(self.owner.clock())
            items[conversation] = {"conversation": conversation, "participant": participant,
                                   "newest_at": created.isoformat(), "unread": True, "fingerprint": fingerprint}
        return items

    def _read(self, conversation: str, *, earlier: bool = False) -> list[Json]:
        steps = [BrowserStep("wait_selector", selectors.CHAT_MESSAGE_LIST, preflight_evaluate=_PROBE)]
        if earlier:
            steps.append(BrowserStep("scroll_top", selectors.CHAT_MESSAGE_SCROLLER, optional=True))
        return _messages(self._visit("chat_conversation", _MESSAGES, conversation=conversation, steps=tuple(steps)))

    def _events(self, conversation: str, rows: list[Json], *, request: bool = False) -> list[InboundEvent]:
        participant = _participant(conversation, self.owner.account_id)
        if not participant:
            raise ValueError("Invalid X Chat participant")
        state = self._state(conversation)
        seen = set(state.get("seen_ids", [])) | set(self.data["seen_requests"].get(conversation, []))
        events = []
        for row in rows:
            identity = row["id"]
            if row["own"] or identity in seen:
                continue
            media = []
            for index, image in enumerate(row.get("images", [])):
                if not isinstance(image, dict):
                    continue
                media.append({"kind": "x_chat", "source": "browser", "conversation_id": conversation,
                              "event_id": identity, "index": image.get("index", index),
                              "width": image.get("width", 0), "height": image.get("height", 0)})
            raw: Json = {"media": media}
            text = row.get("text", "")
            if request:
                text = "[message request] " + text
                raw["message_request"] = True
            created = _timestamp(row.get("time_text")) or aware(self.owner.clock())
            events.append(InboundEvent("x", identity, "dm", conversation, participant, text, created, raw=raw))
        return events

    def poll(self) -> list[InboundEvent]:
        listing = self._inbox(selectors.CHAT_DROPDOWN_UNREAD)
        requests = self._inbox(selectors.CHAT_DROPDOWN_REQUESTS)
        for conversation in requests:
            listing.pop(conversation, None)
        for item in self.data["listing"]:
            if self._state(item["conversation"]).get("pending_ids"):
                listing.setdefault(item["conversation"], item)
        # Finish reads before advancing any request marker. A failed sweep must be retryable.
        batches: dict[str, list[InboundEvent]] = {}
        for conversation, item in requests.items():
            state = self._state(conversation)
            if state.get("last_fingerprint") == item["fingerprint"] and conversation in self.data["seen_requests"]:
                continue
            batches[conversation] = self._events(conversation, self._read(conversation), request=True)
            if len(batches) == 10:
                break
        output: list[InboundEvent] = []
        for conversation, events in batches.items():
            seen = self.data["seen_requests"].setdefault(conversation, [])
            seen.extend(event.event_id for event in events)
            self._state(conversation).update(is_request=True, last_fingerprint=requests[conversation]["fingerprint"])
            output.extend(events)
        for conversation in listing:
            self._state(conversation)["is_request"] = conversation in requests
        self.data["listing"] = list(listing.values())
        self.checkpoint()
        return output

    def fingerprints(self) -> dict[str, str]:
        return {item["conversation"]: item["fingerprint"] for item in self.data["listing"]
                if item.get("fingerprint")}

    def listing(self) -> list[Json]:
        output = []
        for item in self.data["listing"]:
            state = self._state(item["conversation"])
            earlier = bool(state.get("pending_ids"))
            fresh = item.get("unread") and (not item.get("fingerprint")
                                           or item["fingerprint"] != state.get("last_fingerprint"))
            if earlier or fresh:
                output.append({"conversation": item["conversation"], "participant": item["participant"],
                               "newest_at": item.get("newest_at"), "earlier_unread": earlier})
        return output

    def _take(self, conversation: str, count: int, *, earlier: bool) -> tuple[tuple[InboundEvent, ...], bool]:
        if type(count) is not int or count < 1:
            raise ValueError("Invalid X Chat count")
        incoming = self._events(conversation, self._read(conversation, earlier=earlier))
        selected = tuple(incoming[-count:])
        state = self._state(conversation)
        ids = [event.event_id for event in selected]
        state["seen_ids"] = (state.get("seen_ids", []) + ids)[-_SEEN_LIMIT:]
        # Virtualized rows may disappear from the viewport between reads.
        pending = dict.fromkeys(state.get("pending_ids", []))
        pending.update(dict.fromkeys(event.event_id for event in incoming[:-count]))
        for identity in ids:
            pending.pop(identity, None)
        state["pending_ids"] = list(pending)
        if not pending:
            for item in self.data["listing"]:
                if item["conversation"] == conversation:
                    item["unread"] = False
                    state["last_fingerprint"] = item.get("fingerprint")
        for event in selected:
            self.data["received"].append({**asdict(event), "created_at": event.created_at.isoformat()})
        self.checkpoint()
        return selected, bool(pending)

    def open(self, conversation: str, count: int) -> ToolResult:
        item = next((item for item in self.listing() if item["conversation"] == conversation), None)
        if item is None:
            return ToolResult("This conversation is not in this round's list", error=True, cost_usd=0.0)
        events, pending = self._take(conversation, count, earlier=False)
        return ToolResult({"opened": True, "messages": len(events), "earlier_unread": pending}, cost_usd=0.0,
                          opened=(OpenedConversation(conversation, item["participant"]),))

    def read_more(self, scope: Scope, count: int) -> ToolResult:
        check_scope(scope, self.owner.account_id, {})
        events, pending = self._take(scope.conversation_id, count, earlier=True)
        return ToolResult({"read": len(events), "earlier_unread": pending}, events=events, cost_usd=0.0)

    def unclaimed_events(self) -> tuple[InboundEvent, ...]:
        return tuple(InboundEvent(**{**item, "created_at": aware(datetime.fromisoformat(item["created_at"]))})
                     for item in deepcopy(self.data["received"]))

    def acknowledge_events(self, events: tuple[InboundEvent, ...]) -> None:
        if events:
            claimed = {event.event_id for event in events}
            self.data["received"] = [item for item in self.data["received"] if item["event_id"] not in claimed]
            self.checkpoint()

    def conversation_done(self, scope: Scope) -> None:
        # Opening the rendered view already marks the conversation read in the browser.
        if scope.kind == "dm" and scope.platform == "x" and scope.conversation_id in self.data["conversations"]:
            self.checkpoint()

    def reply(self, scope: Scope, text: str, images: list[str]) -> ToolResult:
        check_scope(scope, self.owner.account_id, {})
        if not self.owner.allow_writes:
            raise ValueError("X writes are disabled")
        if not isinstance(text, str) or not (text.strip() or images):
            raise ValueError("Text is required without images")
        if (not isinstance(images, list) or len(images) > 4
                or any(not isinstance(identity, str) or not identity.strip() for identity in images)):
            raise ValueError("Expected at most four drawing IDs")
        if self.owner.dry_run:
            return ToolResult({"dry_run": True}, cost_usd=0.0)
        files = self.owner._load_images(images)
        conversation = scope.conversation_id
        state = self._state(conversation)
        steps = [BrowserStep("wait_selector", selectors.CHAT_CONVERSATION_PANEL, preflight_evaluate=_PROBE)]
        if state.get("is_request") or conversation in self.owner.data.get("chat", {}).get("requests", {}):
            steps.append(BrowserStep("click", selectors.CHAT_ACCEPT_BUTTON, optional=True, preflight_evaluate=_PROBE))
        steps.extend([
            BrowserStep("wait_selector", selectors.CHAT_TEXTAREA, preflight_evaluate=_PROBE),
            BrowserStep("insert_text" if text.strip() else "click", selectors.CHAT_TEXTAREA,
                        text=text, preflight_evaluate=_PROBE),
        ])
        if files:
            steps.extend([
                BrowserStep("attach_files", selectors.CHAT_FILE_INPUT, files=files, preflight_evaluate=_PROBE),
                BrowserStep("wait_selector", selectors.CHAT_ATTACHMENT_PREVIEW, preflight_evaluate=_PROBE),
            ])
        steps.append(BrowserStep("click", selectors.CHAT_SEND_BUTTON, commit=True, preflight_evaluate=_BEFORE_SEND))
        key = pending_key(conversation, text, images)
        data = self._visit("chat_send", _SEND_MESSAGES, conversation=conversation, steps=tuple(steps),
                           text=text, send_key=key)
        try:
            rows = _messages(data)
        except BrowserError:
            rows = []
        before = set(state.get("before_send", {}).get("ids", []))
        for row in reversed(rows):
            if not row["own"] or row.get("status") != "sent" or row["id"] in before or not _matches(row, text):
                continue
            state.update(is_request=False)
            state.pop("before_send", None)
            self.owner.data.get("chat", {}).get("requests", {}).pop(conversation, None)
            return ToolResult({"id": row["id"]}, cost_usd=0.0)
        raise BrowserError("unparsable", "Missing X Chat send confirmation", committed=True)

    def reconcile(self, attempt: Json, now: datetime, *, propagate: bool = False) -> ReconcileResult:
        unknown = ReconcileResult("unknown", cost_usd=0.0)
        try:
            record = attempt["record"]
            args = record["payload"]["call"]["arguments"]
            conversation = args["conversation_id"]
            participant = _participant(conversation, self.owner.account_id)
            if not participant or args.get("recipient_id", participant) != participant:
                return unknown
            text, images = args.get("text", ""), args.get("images", [])
            if not text.strip() and not images:
                return unknown
            attempted = _timestamp(record.get("ts")) or aware(now)
            rows = self._read(conversation)
            state = self._state(conversation)
            baseline = state.get("before_send", {})
            before = set(baseline["ids"]) if baseline.get("key") == pending_key(conversation, text, images) else set()
            for row in reversed(rows[-10:]):
                if not row["own"] or row["id"] in before:
                    continue
                created = _timestamp(row.get("time_text"))
                if created and created < attempted - timedelta(minutes=1):
                    continue
                if row.get("status") in {"pending", "sending"}:
                    return unknown
                if not _matches(row, text) or (not text.strip() and created and created < attempted):
                    continue
                if row.get("status") == "sent":
                    state.pop("before_send", None)
                    state["is_request"] = False
                    self.owner.data.get("chat", {}).get("requests", {}).pop(conversation, None)
                    return ReconcileResult("sent", row["id"], 0.0)
                if row.get("status") != "failed":
                    return unknown
            state.pop("before_send", None)
            return ReconcileResult("not_sent", cost_usd=0.0)
        except BrowserError as error:
            if propagate or error.kind in {"auth", "challenge", "rate_limited"}:
                raise
            if error.kind == "chat_locked":
                self.owner.pause_chat(now)
            return unknown
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            return unknown

    def fetch_image(self, source: Json, *, original: bool = False) -> FetchedImage:
        conversation, identity = source.get("conversation_id"), source.get("event_id")
        index = source.get("index")
        if (not _participant(conversation, self.owner.account_id) or not isinstance(identity, str)
                or not _MESSAGE_ID.fullmatch(identity) or type(index) is not int or not 0 <= index < 2**32):
            raise BrowserError("unparsable", "Invalid X Chat image reference")
        data = self._visit("chat_media", _image_script(identity, index), conversation=conversation,
                           steps=(BrowserStep("wait_selector", selectors.CHAT_MESSAGE_LIST,
                                              preflight_evaluate=_PROBE),))
        try:
            encoded = data.get("data_b64")
            if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_BODY + 2) // 3):
                raise ValueError
            image = base64.b64decode(encoded, validate=True)
            mime = checked_image(image)
            width, height = dimensions(image)
            if not width or not height:
                raise ValueError
            return FetchedImage(image, mime, "photo", None, 0.0, width, height)
        except ValueError:
            raise BrowserError("unparsable", "Invalid or unavailable X Chat image") from None
