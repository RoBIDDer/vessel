"""One heartbeat, ordered archive-before-queue ingestion and session scheduling."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timedelta
import json
import logging
import math
from pathlib import Path
from typing import Callable

from vessel.config import InstanceConfig
from vessel.core.backoff import Backoff
from vessel.core.budget import Budget
from vessel.core.dream import Dreamer, DreamMaterial, should_dream
from vessel.core.history import recent_history
from vessel.core.drawings import DrawingStore, ReferenceImages
from vessel.core.lifecycle import Lifecycle
from vessel.core.intuition import Intuition
from vessel.core.isolation import authorize
from vessel.core.reminders import pending_due
from vessel.core.prompt import SELF_DOCUMENT_PATHS, system_prompt, user_prompt, who
from vessel.core.session import Limits, SessionRunner, validate_group_events
from vessel.core.schedule import Wake, plan_sleeps, wake_text
from vessel.core.state import StateStore
from vessel.interfaces import Adapter, Guard, ImageProvider, InstanceSource, Provider
from vessel.images import build_image_provider
from vessel.instance_store import StateMirror, TakenOver
from vessel.ledger import Ledger
from vessel.memory.cache import CachedMemory
from vessel.memory.ov_sessions import SessionCapture, capture_messages, event_message
from vessel.memory.openviking import OpenVikingClient
from vessel.types import InboundEvent, Json, MemoryUnavailable, Scope, SessionRecord, ToolCall, aware

log = logging.getLogger(__name__)


def event_key(event: Json) -> str:
    return json.dumps([event["platform"], event["event_id"]], separators=(",", ":"))


def event_data(event: InboundEvent) -> Json:
    data = asdict(event)
    data["created_at"] = event.created_at.isoformat()
    return data


def _later(latest: str | None, earlier: str | None) -> bool:
    return bool(latest and (not earlier or aware(datetime.fromisoformat(latest)) > aware(datetime.fromisoformat(earlier))))


class Heartbeat:
    def __init__(self, config: InstanceConfig, store: StateStore, provider: Provider,
                 adapters: dict[str, Adapter], memory: CachedMemory, ledger: Ledger,
                 guards: list[Guard] | None = None, documents: dict[str, str] | None = None,
                 *, source: InstanceSource | None = None, capture: SessionCapture | None = None,
                 mirror: StateMirror | None = None, updates_path: Path | None = None,
                 clock: Callable[[], datetime] | None = None,
                 should_stop: Callable[[], bool] = lambda: False,
                 image_providers: dict[str, ImageProvider] | None = None,
                 instance_dir: Path | None = None) -> None:
        self.config = config
        self.store = store
        self.provider = provider
        self.adapters = {name: adapter for name, adapter in adapters.items()
                         if config.adapters.get(name, {}).get("enabled", True)}
        if any(name != adapter.name for name, adapter in self.adapters.items()):
            raise ValueError("Adapter registration name must match its platform")
        self.memory = memory
        self.memory.dry_run_log = store.dry_run_log
        self.ledger = ledger
        self.budget = Budget(store, config.usd_per_month, config.zone)
        self.backoff = Backoff(store, config.backoff, list(self.adapters))
        self.last_collected: dict[str, datetime] = {}
        self.last_watched: dict[str, datetime] = {}
        self._watched: set[str] = set()
        self._watched_events = 0
        self.image_client = (capture.client if capture else
                             memory.backend if isinstance(memory.backend, OpenVikingClient) else None)
        self.drawings = DrawingStore(store.path.parent,
            (lambda relative: self.image_client.download_uri(self.image_client.root_uri + "media/" +
                ("collected/" if relative.startswith("c") else "drawings/") + relative))
            if self.image_client and not store.dry_run else None,
            load_index=(lambda: self.image_client.read_text(self.image_client.root_uri + "media/drawings.json"))
            if self.image_client and not store.dry_run else None, clock=clock, zone=config.zone, read_only=store.dry_run)
        self.references = ReferenceImages(config.images.get("references", {}),
            instance_dir or getattr(source, "directory", None),
            (lambda relative: self.image_client.download_uri(self.image_client.root_uri + relative))
            if self.image_client and not store.dry_run else None)
        selected_images = image_providers if image_providers is not None else {
            name: build_image_provider(name, settings) for name, settings in config.images.get("models", {}).items()}
        for adapter in self.adapters.values():
            if hasattr(adapter, "dry_run"):
                adapter.dry_run = store.dry_run
            if hasattr(adapter, "owner_id"):
                adapter.owner_id = config.owner.get(adapter.name)
            if hasattr(adapter, "media_source"):
                adapter.media_source = self.drawings.image
            if hasattr(adapter, "media_checkpoint"):
                adapter.media_checkpoint = store.save
        self.sessions = SessionRunner(config, store, provider, self.adapters, memory, ledger,
                                      self.budget, self.backoff, guards, drawings=self.drawings,
                                      references=self.references, image_providers=selected_images)
        self.sessions.ingest = lambda events, at, *, enqueue: self._ingest(events, at, Limits(), enqueue=enqueue)
        self.documents = documents or {}
        self.self_documents: dict[str, str] = {}
        self.source = source
        self.capture = capture
        self.mirror = mirror
        self.clock = clock
        self.sessions.clock = clock
        self.lifecycle = Lifecycle(config, store, self.sessions, updates_path)
        self.taken_over = False
        self.should_stop = should_stop
        self.sessions.should_stop = lambda: self.should_stop() or self.taken_over
        self.dreamer = Dreamer(config, capture.client, provider, self.budget, store, clock,
                               lambda: self.should_stop() or self.taken_over, drawings=self.drawings) if capture and config.dream.enabled else None
        self.intuition = Intuition(capture.client, config, drawings=lambda: self.drawings) if self.dreamer and capture else None
        if config.dream.enabled and not capture:
            log.info("action=dream_unavailable reason=local_memory")

    def _self_documents(self) -> dict[str, str]:
        own: dict[str, str] = {}
        for name, path in SELF_DOCUMENT_PATHS.items():
            try:
                self.self_documents[path] = self.memory.read(path) or ""
            except MemoryUnavailable:
                log.info("action=self_document_unavailable path=%s", path)
            own[name] = self.self_documents.get(path, "")
        return own

    def _summaries(self, scope: Scope, now: datetime) -> dict[str, str]:
        local = now.astimezone(self.config.zone)
        prefixes = [scope.bucket + "/"]
        if scope.kind == "dm" and scope.is_owner:
            prefixes.append("private/")
        paths: list[str] = []
        for prefix in prefixes:
            paths.extend([f"{prefix}monthly/{local:%Y-%m}.md", f"{prefix}yearly/{local:%Y}.md"])
            previous_month = local.replace(day=1) - timedelta(days=1)
            paths.extend([f"{prefix}monthly/{previous_month:%Y-%m}.md", f"{prefix}yearly/{local.year - 1}.md"])
            for days in range(1, 4):
                paths.append(f"{prefix}daily/{(local - timedelta(days=days)):%Y-%m-%d}.md")
            for weeks in range(2):
                stamp = local - timedelta(weeks=weeks)
                year, week, _ = stamp.isocalendar()
                paths.append(f"{prefix}weekly/{year}-w{week:02d}.md")
        result: dict[str, str] = {}
        for path in paths:
            try:
                text = self.memory.read(authorize(path, scope))
            except MemoryUnavailable:
                log.info("action=memory_read_failed")
                continue
            if text is not None:
                result[path] = text
        return result

    def _prune_seen(self, now: datetime) -> None:
        seen = self.store.data["seen"]
        # Version 1 stored bare keys, so start their retention window on migration.
        if isinstance(seen, list):
            retained = dict.fromkeys(seen, now.isoformat())
        else:
            cutoff = now - timedelta(days=self.config.heartbeat.seen_retention_days)
            retained = {key: stamp for key, stamp in seen.items()
                        if aware(datetime.fromisoformat(stamp)) > cutoff}
        if retained != seen:
            self.store.data["seen"] = retained
            self.store.save()

    def _poll_one(self, name: str, adapter: Adapter, now: datetime, limits: Limits) -> str:
        if self.backoff.platform_paused(name, now):
            return "skipped"
        adapter.data = self.store.data["adapter_data"].setdefault(name, {})
        unclaimed = getattr(adapter, "unclaimed_events", None)
        if unclaimed is not None:
            recovered = unclaimed()
            if any(event.platform != name for event in recovered):
                raise ValueError("Recovered event platform does not match the adapter")
            self._ingest(recovered, now, limits)
            adapter.acknowledge_events(recovered)
        if self.backoff.paused(now) or self.budget.exhausted(now):
            if self.budget.remaining(now) <= 0:
                limits.budget_blocked = True
            return "blocked"
        call = ToolCall("poll", f"{name}_poll", {"streams": None})
        estimate = adapter.price(call)
        token = self.budget.reserve(f"{name}_poll", estimate, now)
        assert token is not None
        try:
            adapter.data = self.store.data["adapter_data"].setdefault(name, {})
            result = adapter.poll({"cursor": self.store.data["cursors"].get(name),
                                   "progress": self.store.data["poll_progress"].get(name, {}),
                                   "max_cost": math.inf, "data": adapter.data, "streams": None})
        except Exception as exc:
            self.budget.settle(token, getattr(exc, "cost_usd", None), now)
            signal = adapter.classify_error(exc)
            self.backoff.apply(signal, name, now)
            self.backoff.notice(signal, name, "poll", now, self.backoff.action(
                signal, name, now, self.config.zone, label=getattr(adapter, "label", name)))
            log.info("action=poll_failed")
            return "failed"
        finally:
            self.store.save()
        self.budget.settle(token, result.cost_usd, now)
        if any(event.platform != name for event in result.events):
            raise ValueError("Polled event platform does not match the adapter")
        self._ingest(result.events, now, limits)
        self.store.data["poll_progress"][name] = result.progress
        if result.reached_cursor and result.cursor:
            self.store.data["cursors"][name] = result.cursor
        self.store.save()
        return "ok"

    def _poll(self, now: datetime, limits: Limits) -> bool:
        self._prune_seen(now)
        limits.new_events += self._watched_events
        for name, adapter in self.adapters.items():
            if name not in self._watched and self._poll_one(name, adapter, now, limits) == "blocked":
                return False
        return True

    def _watchable_adapters(self) -> dict[str, Adapter]:
        groups = self.sessions.group_adapters()
        return {name: adapter for name, adapter in self.adapters.items()
                if adapter.streams or hasattr(adapter, "private_listing") or name in groups}

    def _adapter_snapshot(self, name: str, adapter: Adapter) -> Json:
        """Keep only identifiers and activity markers, never display text."""
        adapter.data = self.store.data["adapter_data"].setdefault(name, {})
        pending = [event_key(event) for event in self.store.data["pending"] if event["platform"] == name]
        private: dict[str, Json] = {}
        fingerprints = getattr(adapter, "private_fingerprints", lambda: {})()
        for item in getattr(adapter, "private_listing", lambda: [])():
            identity = item["conversation"]
            private[identity] = {key: item[key] for key in ("unread_count", "newest_event_id", "newest_at", "unread")
                                 if key in item}
            if identity in fingerprints:
                private[identity]["fingerprint"] = fingerprints[identity]
        groups: dict[str, Json] = {}
        if name in self.sessions.group_adapters():
            for item in getattr(adapter, "group_listing")():
                mentions = item.get("mentions", 0)
                marker: Json = {"muted": item.get("muted", False), "mentions": mentions,
                                "newest_mention_at": item.get("newest_mention_at")}
                if not marker["muted"]:
                    marker.update(unread=item.get("unread", mentions), newest_at=item.get("newest_at"))
                if marker.get("unread", mentions) > 0:
                    groups[item["conversation"]] = marker
        return {"pending": pending, "private": private, "groups": groups}

    def _watch_baseline(self) -> Json:
        return {name: self._adapter_snapshot(name, adapter) for name, adapter in self._watchable_adapters().items()}

    @staticmethod
    def _has_new_activity(before: Json, after: Json) -> bool:
        if set(after.get("pending", ())).difference(before.get("pending", ())):
            return True
        for identity, item in after.get("private", {}).items():
            old = before.get("private", {}).get(identity)
            if old is None or (item.get("unread_count") or 0) > (old.get("unread_count") or 0):
                return True
            earlier, latest = old.get("newest_at"), item.get("newest_at")
            if earlier and _later(latest, earlier):
                return True
            last, newest = old.get("newest_event_id"), item.get("newest_event_id")
            if str(last).isdecimal() and str(newest).isdecimal() and int(newest) > int(last):
                return True
            if old.get("unread") is False and item.get("unread") is True:
                return True
            if (old.get("fingerprint") and item.get("fingerprint")
                    and item["fingerprint"] != old["fingerprint"]):
                return True
        for identity, item in after.get("groups", {}).items():
            old = before.get("groups", {}).get(identity, {})
            previous_mention = old.get("newest_mention_at")
            if not item.get("muted"):
                unread = item.get("unread", item.get("mentions", 0))
                if not unread:
                    continue
                if unread > old.get("unread", old.get("mentions", 0)) or _later(item.get("newest_at"), old.get("newest_at")):
                    return True
                # M21 stored the latest mention time as newest_at.
                if "unread" not in old and "newest_mention_at" not in old:
                    previous_mention = old.get("newest_at")
            if (item.get("mentions", 0) > old.get("mentions", 0)
                    or _later(item.get("newest_mention_at"), previous_mention)):
                return True
        return False

    def _watch_times(self, now: datetime, wake: Wake) -> dict[str, datetime]:
        if (self.store.dry_run or wake.reason != "planned" or plan_sleeps(wake.plan) or now >= wake.at
                or self.backoff.paused(now) or self.budget.exhausted(now)):
            return {}
        times: dict[str, datetime] = {}
        for name, adapter in self._watchable_adapters().items():
            if self.backoff.platform_paused(name, now):
                continue
            previous = self.last_watched.get(name)
            interval = timedelta(minutes=getattr(adapter, "watch_minutes", 1))
            times[name] = now if previous is None else previous + max(interval, timedelta.resolution)
        return times

    def next_watch_at(self, now: datetime, wake: Wake) -> datetime | None:
        return min(self._watch_times(now, wake).values(), default=None)

    def watch(self, now: datetime, wake: Wake) -> Wake | None:
        """Poll due inboxes without calling the model or moving the plan's baseline."""
        due = [name for name, at in self._watch_times(now, wake).items() if at <= now]
        if not due or wake.plan is None:
            return None
        baseline = wake.plan.get("baseline")
        if baseline is None:
            # A restart can find a completed main session without its final snapshot.
            baseline = wake.plan["baseline"] = self._watch_baseline()
            saved = self.store.data.get("schedule")
            if saved and saved.get("at") == wake.plan.get("at") and not plan_sleeps(saved):
                saved["baseline"] = baseline
                self.store.save()
        self._prune_seen(now)
        limits = Limits()
        polled: set[str] = set()
        triggered: list[str] = []
        for name in due:
            adapter = self.adapters[name]
            self.last_watched[name] = now
            if hasattr(adapter, "collect"):
                self.last_collected[name] = now
            start_wake = getattr(adapter, "start_wake", None)
            if start_wake is not None:
                start_wake()
            status = self._poll_one(name, adapter, now, limits)
            if status == "blocked":
                return None
            if status == "ok":
                polled.add(name)
                if self._has_new_activity(baseline.get(name, {}), self._adapter_snapshot(name, adapter)):
                    triggered.append(name)
        if not triggered:
            return None
        self._watched = polled
        self._watched_events = limits.new_events
        log.info("action=watch_triggered platforms=%s", ",".join(triggered))
        return Wake(now, "message", wake.plan, tuple(triggered))

    def collect(self, now: datetime) -> None:
        """Collect sleeping inboxes without waking or applying backoff."""
        aware(now)
        if self.store.dry_run:
            return
        for name, adapter in self.adapters.items():
            hook = getattr(adapter, "collect", None)
            if hook is None:
                continue
            previous = self.last_collected.get(name)
            minutes = getattr(adapter, "collect_minutes", 10)
            if previous is not None and (now - previous).total_seconds() < minutes * 60:
                continue
            self.last_collected[name] = now
            adapter.data = self.store.data["adapter_data"].setdefault(name, {})
            try:
                hook(now)
                self.store.save()
            except Exception:
                log.info("action=collect_failed platform=%s", name)

    def _ingest(self, events: tuple[InboundEvent, ...], now: datetime, limits: Limits, *, enqueue: bool = True) -> None:
        pending_keys = {event_key(event) for event in self.store.data["pending"]}
        group_records: dict[str, list[Json]] = {}
        group_keys: set[str] = set()
        for event in events:
            data = event_data(event)
            key = event_key(data)
            if key in self.store.data["seen"]:
                continue
            if event.kind == "group":
                if not event.is_group:
                    raise ValueError("Group events must be marked as group messages")
                if event.raw.get("own") or key in group_keys:
                    continue
                bucket = Scope("group", event.platform, event.conversation_id).bucket
                group_records.setdefault(bucket, []).append({"id": f"in:{key}", "direction": "in",
                    "platform": event.platform, "ts": event.created_at.isoformat(), "payload": data})
                group_keys.add(key)
                continue
            limits.new_events += 1
            bucket = Scope("dm", event.platform, user_id=event.author_id).bucket if event.kind == "dm" or event.is_group else Scope("main").bucket
            self.ledger.append(bucket, {"id": f"in:{key}:{now.isoformat()}", "direction": "in", "platform": event.platform,
                                        "ts": event.created_at.isoformat(), "payload": data})
            self.store.data["seen"][key] = now.isoformat()
            if enqueue and event.kind in {"mention", "dm"} and not event.is_group and key not in pending_keys:
                self.store.data["pending"].append(data)
                pending_keys.add(key)
            self.store.save()
        for bucket, records in group_records.items():
            self.ledger.append_many(bucket, records)
        if group_keys:
            self.store.data["seen"].update(dict.fromkeys(group_keys, now.isoformat()))
            self.store.save()

    def _group_listing(self) -> list[Json]:
        listing = []
        for name, adapter in self.sessions.group_adapters().items():
            adapter.data = self.store.data["adapter_data"].setdefault(name, {})
            listing.extend({**item, "platform": name} for item in getattr(adapter, "group_listing")())
        return listing

    def _private_listing(self) -> list[Json]:
        listing = []
        for name, adapter in self.adapters.items():
            get_listing = getattr(adapter, "private_listing", None)
            if get_listing is not None:
                adapter.data = self.store.data["adapter_data"].setdefault(name, {})
                listing.extend({**item, "platform": name, "author": who(name, item["participant"], self.config)}
                               for item in get_listing())
        listing.sort(key=lambda item: item.get("newest_at") or "", reverse=True)
        listing.sort(key=lambda item: self.config.owner.get(item["platform"]) != item["participant"])
        return listing

    def run(self, now: datetime, wake: Wake | None = None) -> Limits:
        aware(now)
        limits = Limits()
        self.store.dry_run_log.reset()
        failed = True
        wake = wake or Wake(now, "default")
        if self.intuition:
            self.intuition.reset()
        self.planned_minutes = 0
        log.info("action=wake reason=%s", wake.reason)
        try:
            self.lifecycle.start(now)
            self._run(now, limits, wake)
            failed = False
            return limits
        finally:
            self._watched.clear()
            self._watched_events = 0
            if not limits.main_completed:
                self.store.data["schedule"] = None
                self.store.data["schedule_pending"] = False
            saved = self.store.data.get("schedule")
            finished = self.clock() if self.clock else now
            self.last_watched.clear()
            if saved and not plan_sleeps(saved):
                # Include the effects of every private and group session before mirroring.
                saved["baseline"] = self._watch_baseline()
                self.last_watched = dict.fromkeys(saved["baseline"], finished)
            elif saved:
                self.planned_minutes = saved.get("minutes", 0)
            self.store.data["last_alive"] = finished.isoformat()
            try:
                self.store.save()
            finally:
                self.synchronize(self.clock() if self.clock else now, limits)
            if self.dreamer and not self.taken_over and not failed:
                dream_now = self.clock() if self.clock else now
                try:
                    if not self.should_stop() and should_dream(self.store, self.config, dream_now, self.planned_minutes):
                        self.dreamer.run(dream_now)
                        self._synchronize_images()
                    if self.mirror and not self.store.dry_run:
                        self.mirror.sync(self.clock() if self.clock else now)
                except TakenOver:
                    self.taken_over = True
                except Exception:
                    log.info("action=dream_failed step=habits")
            remaining = self.budget.remaining(now)
            if failed:
                reason = "error"
            elif self.backoff.paused(now):
                reason = "pause"
            elif limits.budget_blocked or remaining <= 0:
                reason = "budget"
            elif limits.blocked:
                reason = "blocked"
            else:
                reason = "completed"
            log.info("action=heartbeat new_events=%d sessions=%d tool_calls=%d actions=%d "
                     "remaining_usd=%s early_stop=%s reason=%s",
                     limits.new_events, limits.sessions, limits.tool_calls, limits.actions,
                     remaining, str(reason != "completed").lower(), reason)

    def synchronize(self, now: datetime, limits: Limits | None = None) -> None:
        if self.store.dry_run:
            return
        if self.capture:
            try:
                self.capture.sync(limits.captures if limits else [], now)
            except Exception:
                log.info("action=capture_failed")
        try:
            self.memory.flush()
        except Exception:
            log.info("action=memory_flush_failed")
        self._synchronize_images()
        if self.mirror:
            try:
                self.mirror.sync(now)
            except TakenOver:
                self.taken_over = True
            except Exception:
                log.info("action=mirror_failed")

    def _synchronize_images(self) -> None:
        if self.image_client and not self.store.dry_run:
            for item in self.drawings.pending_uploads():
                try:
                    data, mime = self.drawings.image(item["id"])
                    self.image_client.upload_drawing(item["id"], data, mime)
                    self.drawings.mark_uploaded(item["id"])
                except Exception:
                    log.info("action=drawing_upload_failed id=%s", item["id"])
            for identity in self.drawings.pending_card_deletions():
                try:
                    if not self.image_client.delete_uri(self.image_client.root_uri + f"media/cards/{identity}.md"):
                        raise MemoryUnavailable("Card deletion was not confirmed")
                    self.drawings.mark_card_deleted(identity)
                except Exception:
                    log.info("action=card_delete_failed id=%s", identity)
            for item in self.drawings.pending_cards():
                try:
                    text = self.drawings.card_text(item["id"])
                    if not self.image_client.write_text(self.image_client.root_uri + f"media/cards/{item['id']}.md", text):
                        raise MemoryUnavailable("Card upload was not confirmed")
                    self.drawings.mark_card_uploaded(item["id"])
                except Exception:
                    log.info("action=card_upload_failed id=%s", item["id"])
            try:
                index = self.drawings.index_for_upload()
                if index is not None:
                    if not self.image_client.write_text(self.image_client.root_uri + "media/drawings.json", index, index=False):
                        raise MemoryUnavailable("Drawing index upload was not confirmed")
                    self.drawings.mark_index_uploaded(index)
            except Exception:
                log.info("action=drawing_index_upload_failed")

    def stop(self, now: datetime) -> None:
        log.info("action=stopping")
        self.store.data["stopped_at"] = now.isoformat()
        try:
            self.store.save()
        finally:
            self.synchronize(now)

    def _captures(self, scope: Scope, events: list[Json], user: str, recorded: list[Json]) -> list[SessionRecord]:
        if scope.kind == "group":
            return []
        assistants = capture_messages([message for message in recorded if message["role"] not in {"system", "user"}
                                       or message["role"] == "user" and isinstance(message.get("content"), list)])
        if scope.kind == "dm":
            personal = [event_message(event, "dm") for event in events if not event.get("is_group")]
            return [SessionRecord("dm", [*personal, *assistants], scope.platform, scope.user_id)] if personal or assistants else []
        records = [SessionRecord("main", [*capture_messages([{"role": "user", "content": user}]), *assistants])]
        people: dict[tuple[str, str], list[Json]] = {}
        for event in events:
            if not event.get("is_group"):
                people.setdefault((event["platform"], event["author_id"]), []).append(event)
        _, bindings = self.sessions.tools(scope)
        for (platform, person), mentions in people.items():
            personal = [event_message(event, "public") for event in mentions]
            targets = {event["event_id"] for event in mentions}
            for message in assistants:
                for part in message["parts"]:
                    if part["type"] != "tool" or part["tool_name"] not in bindings:
                        continue
                    adapter, spec = bindings[part["tool_name"]]
                    args = part["tool_input"]
                    target = args.get(spec.target_arg) if isinstance(args, dict) and spec.target_arg else None
                    if (adapter.name == platform and spec.writes and spec.target_arg and isinstance(args, dict)
                            and isinstance(target, str) and target in targets):
                        personal.append({"role": "assistant", "parts": [part]})
            records.append(SessionRecord("public", personal, platform, person))
        return records

    def _run(self, now: datetime, limits: Limits, wake: Wake) -> None:
        for adapter in self.adapters.values():
            start_wake = getattr(adapter, "start_wake", None)
            if start_wake is not None:
                start_wake()
        hb = self.config.heartbeat
        if self.backoff.paused(now):
            log.info("action=global_pause")
            return
        if self.budget.exhausted(now):
            return
        self.memory.retry_dirty()
        self.sessions.recover(now)
        if not self._poll(now, limits):
            limits.blocked = True
            return
        if self.backoff.paused(now) or self.budget.exhausted(now):
            return
        if self.source:
            try:
                self.documents = self.source.documents()
            except (MemoryUnavailable, OSError, UnicodeError):
                log.info("action=instance_unavailable")
                return
        back_online = self.lifecycle.notice(self.documents)
        mentions = sorted((event for event in self.store.data["pending"] if event["kind"] == "mention"),
                          key=lambda event: aware(datetime.fromisoformat(event["created_at"])))
        targets = {(event["platform"], identity) for event in mentions
                   for identity in (event["event_id"], event.get("ref_id")) if identity}
        authors = {(event["platform"], event["author_id"]) for event in mentions if event.get("author_id")}
        for event in mentions:
            for context in event.get("raw", {}).get("context", []):
                if context.get("id"):
                    targets.add((event["platform"], context["id"]))
                if context.get("author_id"):
                    authors.add((event["platform"], context["author_id"]))
        main_scope = Scope("main", targets=targets | authors, author_targets=authors)
        schedule: list[tuple[Scope, list[Json], str | None]] = [(main_scope, mentions, None)]
        reminders = pending_due(self.store, now, self.config.zone, hb.settlement_time)
        reports = list(self.store.data["conversation_reports"])
        labels = {name: getattr(adapter, "label", name) for name, adapter in self.adapters.items()}
        wake_description = wake_text(wake, self.config.zone, labels)

        def ingest(events: tuple[InboundEvent, ...], at: datetime, *, enqueue: bool) -> None:
            self._ingest(events, at, limits, enqueue=enqueue)

        self.sessions.ingest = ingest
        for scope, events, note in schedule:
            if self.should_stop() or self.taken_over:
                limits.blocked = True
                break
            if limits.reached or self.backoff.paused(now) or self.budget.exhausted(now):
                break
            if scope.kind != "main" and self.backoff.platform_paused(scope.platform, now):
                continue
            if scope.kind == "group":
                adapter = self.adapters[scope.platform]
                adapter.data = self.store.data["adapter_data"].setdefault(scope.platform, {})
                try:
                    messages = getattr(adapter, "group_messages")(scope)
                    validate_group_events(messages, scope)
                    self._ingest(messages, now, limits, enqueue=False)
                    events = [event_data(event) for event in messages]
                except Exception:
                    log.info("action=group_messages_failed platform=%s", scope.platform)
                    continue
            prompt_config = self.config if self.dreamer else replace(self.config, dream=replace(self.config.dream, enabled=False))
            group_adapters = list(self.sessions.group_adapters().values())
            system = system_prompt(self.documents, scope, prompt_config, self._self_documents(), has_groups=bool(group_adapters))
            conversations = self._private_listing() if scope.kind != "group" else []
            groups = self._group_listing() if group_adapters else []
            prompt_args = (scope, now, self.config.zone, self.budget.view(now), self._summaries(scope, now),
                           recent_history(self.ledger, self.memory, scope, events, now, self.config), events,
                           conversations, reports, reminders, self.store.data["platform_notices"])
            prompt_options = {"config": self.config, "wake": wake_description, "back_online": back_online,
                              "note": note, "private_adapters": [adapter for adapter in self.adapters.values()
                                                                 if adapter.conversation_tools()],
                              "groups": groups, "group_adapters": group_adapters}
            if self.intuition and scope.kind != "group":
                try:
                    prompt_options["intuition"] = self.intuition.render(scope, events)
                except Exception:
                    log.info("action=intuition_unavailable")
            prepared_events = self.sessions.prepare_events(events)
            user = user_prompt(*prompt_args[:6], prepared_events, *prompt_args[7:], **prompt_options)
            captured_user = user_prompt(*prompt_args, **prompt_options, memory_paths_only=True)
            keys = [event_key(event) for event in events if scope.kind != "group" or event.get("raw", {}).get("mention")]
            if scope.kind == "main":
                self.store.data["schedule"] = None
                self.store.data["schedule_pending"] = False
                self.store.save()
            self.sessions.recorded = []
            try:
                outcome = self.sessions.run(scope, system, user, keys, now, limits, reminders)
            finally:
                events.extend(self.sessions.additional_events)
                recorded = self.sessions.recorded
                if recorded:
                    if scope.kind == "main":
                        del self.store.data["conversation_reports"][:len(reports)]
                        self.store.save()
                    limits.captures.extend(self._captures(scope, events, captured_user, recorded))
                    if self.dreamer and scope.kind != "group":
                        try:
                            DreamMaterial(self.store).append(scope, events, recorded, now, wake.reason, limits.new_events)
                        except Exception:
                            log.info("action=dream_failed step=habits")
            if outcome.completed:
                if scope.kind == "main":
                    limits.main_completed = True
                    self.store.data["schedule_pending"] = False
                    self.lifecycle.acknowledge()
                self.store.data["pending"] = [event for event in self.store.data["pending"] if event_key(event) not in keys]
                self.store.data["session_rounds"].pop(scope.key, None)
                self.store.data["session_sent"].pop(scope.key, None)
                self.store.save()
                if scope.kind in {"dm", "group"}:
                    label = "Group" if scope.kind == "group" else "Conversation"
                    self.store.data["conversation_reports"].append(
                        f"{label} {scope.platform}:{scope.conversation_id}: processed, sent {outcome.sent} messages")
                    self.store.save()
            if scope.kind == "main":
                private_groups: dict[tuple[str, str], tuple[str, list[Json]]] = {}
                for event in self.store.data["pending"]:
                    if event["kind"] == "dm":
                        _, messages = private_groups.setdefault((event["platform"], event["conversation_id"]), (event["author_id"], []))
                        messages.append(event)
                for (kind, platform, conversation), opened in self.sessions.opened.items():
                    if kind == "dm":
                        private_groups.setdefault((platform, conversation), (opened.user_id, []))
                for (platform, conversation), (user, messages) in private_groups.items():
                    private = Scope("dm", platform, conversation, user, self.config.owner.get(platform) == user)
                    opened = self.sessions.opened.get(("dm", platform, conversation))
                    schedule.append((private, sorted(messages, key=lambda event: aware(datetime.fromisoformat(event["created_at"]))),
                                     opened.note if opened else None))
                for (kind, platform, conversation), opened in self.sessions.opened.items():
                    if kind == "group" and platform in self.sessions.group_adapters():
                        schedule.append((Scope("group", platform, conversation), [], opened.note))

