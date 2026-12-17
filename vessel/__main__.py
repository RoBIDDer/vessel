"""Instance runner and explicit, separately billed connectivity checks."""

from __future__ import annotations

import argparse
import base64
from contextlib import nullcontext
from dataclasses import asdict, replace
from datetime import datetime, timezone
import logging
import json
import getpass
from pathlib import Path
import random
import signal
import struct
import sys
from threading import Event
import time
import zlib
from typing import Callable, cast

from vessel.adapters import build_adapter
from vessel.adapters.bilibili import BilibiliAdapter
from vessel.adapters.bilibili.auth import days_remaining, is_expired, masked_uid
from vessel.adapters.bilibili.client import BilibiliError
from vessel.adapters.telegram.client import TelegramError
from vessel.adapters.telegram.groups import check as check_telegram_groups
from vessel.adapters.x import XBrowserAdapter, XHybridAdapter
from vessel.adapters.x.auth import XAuth
from vessel.adapters.x.chat import records
from vessel.adapters.x.chat_crypto import ChatCryptoError, unlock_keys
from vessel.adapters.x.client import XClient
from vessel.adapters.x.errors import XError
from vessel.adapters.x.prices import prices as x_prices
from vessel.browser.types import BrowserError
from vessel.config import ConfigError, InstanceConfig, load_config, resolve_secret
from vessel.core.budget import format_money
from vessel.core.heartbeat import Heartbeat
from vessel.core.schedule import planned_wake
from vessel.core.state import DataLock, StateStore, atomic_write
from vessel.fakes import FakeMemory
from vessel.interfaces import Memory, Provider
from vessel.images import build_image_provider
from vessel.instance_store import LocalInstance, OpenVikingInstance, StateMirror, environment_settings, missing_environment
from vessel.ledger import Ledger
from vessel.memory.cache import CachedMemory
from vessel.memory.local import LocalMemory
from vessel.memory.openviking import OpenVikingClient, OpenVikingMemory
from vessel.memory.ov_sessions import SessionCapture
from vessel.providers import build_provider
from vessel.types import ImageError, Json, MemoryUnavailable, ProviderError, ToolSpec


def build_memory(config: InstanceConfig, data_dir: Path, *, dry_run: bool = False) -> Memory:
    settings = config.memory
    if settings["kind"] == "openviking":
        return OpenVikingMemory(settings, resolve_secret(settings["api_key_env"]))
    if settings["kind"] == "local":
        return LocalMemory(data_dir / "memory", dry_run=dry_run)
    return FakeMemory()


def required_secrets(config: InstanceConfig, *, model: bool = True, memory: bool = True,
                     adapters: bool = False, chat: bool = True, images: bool | None = None) -> list[str]:
    names = []
    if model and config.provider["vendor"] != "fake":
        names.append(config.provider["api_key_env"])
    if (images if images is not None else model):
        names.extend(settings["api_key_env"] for settings in config.images.get("models", {}).values())
    if memory and config.memory["kind"] == "openviking":
        names.append(config.memory["api_key_env"])
    if adapters:
        for settings in config.adapters.values():
            if settings.get("enabled", True):
                names.extend(value for key, value in settings.items() if key.endswith("_env") and
                             (chat or key not in {"chat_keys_env", "chat_key_version_env"}))
    missing = []
    for name in sorted(set(names)):
        try:
            resolve_secret(name)
        except ConfigError:
            missing.append(name)
    return missing


def record_check_cost(data_dir: Path, now: datetime, amount: float, category: str = "check_model") -> None:
    path = data_dir / "maintenance.jsonl"
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    line = json.dumps({"ts": now.isoformat(), "category": category, "usd": amount}, allow_nan=False)
    atomic_write(path, old + ("\n" if old and not old.endswith("\n") else "") + line + "\n")


def check_model(provider: Provider, config: InstanceConfig, data_dir: Path, now: datetime, *, skip_replay: bool) -> bool:
    tools: list[ToolSpec] = [] if skip_replay else [ToolSpec("check_echo", "Echo the supplied text.", {
        "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"],
        "additionalProperties": False})]
    messages: list[Json] = [
        {"role": "system", "content": "Reply with the single word OK." if skip_replay else
         'Call check_echo with text "ok", then reply with the single word OK after receiving the tool result.'},
        {"role": "user", "content": "ping" if skip_replay else 'Call check_echo with text "ok".'},
    ]
    thinking = config.provider.get("thinking")
    standalone = skip_replay
    if thinking is not None:
        levels = thinking["levels"]
        checks = list(levels) if skip_replay else [levels[0], levels[-1], *levels[1:-1]]
    else:
        checks = [None] * (1 if skip_replay else 2)
    for step, level in enumerate(checks):
        if step > 0 and (standalone or step > 1):
            standalone = True
            tools = []
            messages = [{"role": "system", "content": "Reply with the single word OK."},
                        {"role": "user", "content": "ping"}]
        max_tokens = thinking["max_tokens"][level] if thinking is not None else config.provider["max_tokens"]
        estimate = provider.estimate_max_cost(messages, tools, max_tokens)
        try:
            if thinking is None:
                result = provider.chat(messages, tools, max_tokens)
            else:
                result = provider.chat(messages, tools, max_tokens, thinking=level)
        except Exception as error:
            amount = estimate if not isinstance(error, ProviderError) or error.kind == "unknown" else 0
            record_check_cost(data_dir, now, amount)
            print("Replay: failed" if step == 1 and not standalone else "Model check: failed")
            return False
        amount = estimate if result.cost_usd is None else result.cost_usd
        record_check_cost(data_dir, now, amount)
        usage = result.usage
        thinking_label = f"thinking={level} " if thinking is not None else ""
        print(f"Model: protocol={getattr(provider, 'protocol', 'fake')} model={config.provider.get('model', 'fake')} "
              f"{thinking_label}"
              f"input={usage.input_tokens} output={usage.output_tokens} cached={usage.cached_tokens} "
              f"reasoning={usage.reasoning_tokens} cache_write={usage.cache_write_tokens} "
              f"cost={format_money(amount)} cost_source={result.cost_source}")
        if step > 0:
            if step == 1 and not standalone:
                print("Replay: passed")
            continue
        if skip_replay:
            print("Replay: skipped")
            if thinking is not None:
                continue
            return True
        if not result.tool_calls:
            print("Replay: not verified (the model made no tool call)")
            if thinking is not None:
                standalone = True
                continue
            return True
        if any(call.name != "check_echo" or call.arguments != {"text": "ok"} for call in result.tool_calls):
            print("Replay: failed (invalid tool call)")
            return False
        messages.append({"role": "assistant", "content": result.text,
                         "tool_calls": [asdict(call) for call in result.tool_calls],
                         "provider_state": result.provider_state})
        messages.extend({"role": "tool", "tool_call_id": call.id, "name": call.name,
                         "content": json.dumps({"echo": "ok"})} for call in result.tool_calls)
    return True


def check_image_png() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    pixels = (b"\0" + b"\xff\0\0" * 64) * 64
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))


def check_image(provider: Provider, config: InstanceConfig, data_dir: Path, now: datetime) -> bool:
    messages: list[Json] = [
        {"role": "system", "content": "Answer with one English word."},
        {"role": "user", "content": [
            {"type": "text", "text": "What is the main color of this image?"},
            {"type": "image", "mime": "image/png", "data": base64.b64encode(check_image_png()).decode("ascii")}]},
    ]
    thinking = config.provider.get("thinking")
    level = thinking["levels"][0] if thinking is not None else None
    max_tokens = thinking["max_tokens"][level] if thinking is not None else config.provider["max_tokens"]
    estimate = provider.estimate_max_cost(messages, [], max_tokens)
    try:
        if thinking is not None:
            result = provider.chat(messages, [], max_tokens, thinking=level)
        else:
            result = provider.chat(messages, [], max_tokens)
    except Exception as error:
        amount = estimate if not isinstance(error, ProviderError) or error.kind == "unknown" else 0
        record_check_cost(data_dir, now, amount)
        print("Image input: failed")
        return False
    record_check_cost(data_dir, now, estimate if result.cost_usd is None else result.cost_usd)
    if not result.text.strip():
        print("Image input: failed")
        return False
    print(f"Image input: passed (answer: {result.text[:40]})")
    return True


def check_drawings(config: InstanceConfig, data_dir: Path, now: datetime) -> bool:
    models = config.images.get("models", {})
    if not models:
        print("Drawing: no image models configured")
        return True
    passed = True
    for name, settings in models.items():
        provider = build_image_provider(name, settings)
        option = settings["options"][0]
        estimate = provider.estimate(0, option)
        try:
            result = provider.generate("A small red circle on a white background.", [], option)
        except ImageError as error:
            amount = error.cost_usd if error.cost_usd is not None else 0
            print(f"Drawing {name}: failed HTTP {error.status if error.status is not None else 'unavailable'}")
            passed = False
        except Exception:
            amount = 0
            print(f"Drawing {name}: failed HTTP unavailable")
            passed = False
        else:
            amount = result.cost_usd if result.cost_usd is not None else estimate
            print(f"Drawing {name}: passed {result.mime} {len(result.data)} bytes cost={format_money(amount)}")
        record_check_cost(data_dir, now, amount, "check_draw")
    return passed


def check_instance(config: InstanceConfig, data_dir: Path, *, skip_model: bool, skip_memory: bool,
                   skip_replay: bool = False, skip_platform: bool = False, skip_image: bool = False,
                   draw: bool = False) -> int:
    checked = replace(config, adapters={name: settings for name, settings in config.adapters.items()
                                       if settings["kind"] in {"x", "telegram", "bilibili"}})
    missing = required_secrets(checked, model=not skip_model, memory=not skip_memory,
                               adapters=not skip_platform, chat=False, images=draw)
    if missing:
        for name in missing:
            print(f"Missing environment variable: {name}")
        return 2
    now = datetime.now(timezone.utc)
    passed = True
    if not skip_model:
        provider = build_provider(config.provider)
        passed = check_model(provider, config, data_dir, now, skip_replay=skip_replay)
        if passed and not skip_image:
            passed = check_image(provider, config, data_dir, now)
    if draw:
        passed = check_drawings(config, data_dir, now) and passed
    if not skip_memory:
        memory = build_memory(config, data_dir)
        text = f"vessel check {now.isoformat()}"
        try:
            written = memory.write("public/vessel-check.md", text)
            confirmed = memory.read("public/vessel-check.md") == text and written
            print("Memory: confirmed" if confirmed else "Memory: not confirmed")
            passed = passed and confirmed
            print(f"public/ files: {len(memory.list('public/'))}")
            hits = memory.search(text, ["public/"])
            found = any(hit.path == "public/vessel-check.md" for hit in hits)
            print("Search: found the check file" if found else "Search: the index may not be updated yet")
        except Exception:
            print("Memory check: failed")
            passed = False
    if not skip_platform:
        for name, settings in config.adapters.items():
            if settings["kind"] == "bilibili" and settings.get("enabled", True):
                if bilibili_auth_command(config, data_dir, "check") != 0:
                    passed = False
                continue
            if settings["kind"] == "telegram" and settings.get("enabled", True):
                adapter = None
                result = None
                try:
                    adapter = build_adapter(name, settings, data_dir)
                    result = adapter.client.request("getMe")
                    username = result.get("username") if isinstance(result, dict) else None
                    if not isinstance(username, str) or not username or not username.isascii() or not all(
                            char.isalnum() or char == "_" for char in username):
                        raise TelegramError(200, "unparsable Telegram bot identity", unparsable=True)
                    print(f"Telegram: token works; bot @{adapter.client.clean(username)}")
                    webhook = adapter.client.request("getWebhookInfo")
                    if not isinstance(webhook, dict) or not isinstance(webhook.get("url"), str):
                        raise TelegramError(200, "unparsable Telegram webhook information", unparsable=True)
                    if webhook["url"]:
                        print("Telegram: a webhook is set, so messages cannot be collected")
                        passed = False
                except TelegramError as error:
                    status = error.status if error.status is not None else "unavailable"
                    print(f"Telegram: check failed; HTTP {status}; {error.says}")
                    passed = False
                except Exception:
                    print("Telegram: check failed; HTTP unavailable; Telegram check failed")
                    passed = False
                if adapter is not None:
                    groups_ok, lines = check_telegram_groups(adapter.client, settings.get("groups", []),
                                                           data_dir / "telegram_groups.json", result,
                                                           settings.get("blocked_groups", []),
                                                           allow_bots=settings.get("allow_bots", False))
                    for line in lines:
                        print(line)
                    passed = passed and groups_ok
                continue
            if settings["kind"] != "x" or not settings.get("enabled", True):
                continue
            fallback = None
            if settings.get("mode", "api") == "browser":
                try:
                    platform = build_adapter(name, settings, data_dir)
                    if "client_id_env" in settings:
                        hybrid = cast(XHybridAdapter, platform)
                        browser, fallback = hybrid.browser, hybrid.api
                    else:
                        browser = cast(XBrowserAdapter, platform)
                    matches, message = browser.check()
                    print(message)
                    passed = passed and matches
                except BrowserError as error:
                    print(f"X (browser): check failed; {error.says}")
                    passed = False
                except Exception:
                    print("X (browser): check failed")
                    passed = False
                if fallback is None:
                    continue
            if not (data_dir / "x_tokens.json").is_file():
                print("X: no tokens; run x-auth first")
                passed = False
                continue
            amount = x_prices(settings)["user_read"]
            try:
                adapter = fallback if fallback is not None else build_adapter(name, settings, data_dir)
                result = adapter.client.request("GET", "/2/users/me")
                matches = result.get("data", {}).get("id") == settings["account_id"]
                print("X: account matches" if matches else "X: account does not match")
                passed = passed and matches
            except XError as error:
                print(f"X: check failed; HTTP {error.status if error.status is not None else 'unavailable'}; {error.says}")
                passed = False
            except Exception:
                print("X: check failed")
                passed = False
            finally:
                record_check_cost(data_dir, now, amount, "check_x")
    return 0 if passed else 1


def bilibili_auth_command(config: InstanceConfig, data_dir: Path, command: str) -> int:
    settings = config.adapters.get("bilibili", {})
    if settings.get("kind") != "bilibili":
        print("Bilibili: the instance has no Bilibili adapter")
        return 1
    try:
        adapter = cast(BilibiliAdapter, build_adapter("bilibili", settings, data_dir))
        auth, client = adapter.auth, adapter.client
        if command == "logout":
            auth.logout()
            print("Bilibili: logged out locally")
            return 0
        if command == "login":
            if not auth.login(print, sleep=client.sleep):
                return 1
            print("Bilibili: login saved")
            return 0
        data = client.nav()
        cred = auth.load()
        now = client.clock()
        renew = f"vessel bilibili-auth login --data {data_dir}"
        if not cred:
            print("Bilibili: not logged in")
            if command == "check":
                print(f"To log in, run {renew}")
        elif is_expired(cred, now) or data.get("isLogin") is not True:
            print("Bilibili: login expired")
            if command == "check":
                print(f"Scan again with {renew}")
        else:
            uid = masked_uid(str(data.get("mid") or cred["dedeuserid"]))
            name = "".join(c for c in client.clean(str(data.get("uname", ""))) if c.isprintable())[:100]
            days = days_remaining(cred, now)
            expiry = f"; expires in {days} days" if days is not None else ""
            print(f"Bilibili: logged in as {name} ({uid}){expiry}")
            if command == "check" and days is not None and days <= 14:
                print(f"Bilibili: login expires soon. Scan again with {renew}")
        return 0
    except BilibiliError as error:
        status = error.status if error.status is not None else "unavailable"
        print(f"Bilibili: {command} failed; HTTP {status}; {error.says}")
    except (OSError, ValueError, TypeError):
        print(f"Bilibili: {command} failed; check the response and local data directory")
    return 1


def x_auth_command(config: InstanceConfig, data_dir: Path, command: str, url: str | None) -> int:
    settings = config.adapters.get("x", {})
    if settings.get("kind") != "x":
        print("X: the instance has no X adapter")
        return 1
    if settings.get("mode", "api") == "browser" and "client_id_env" not in settings:
        print("X: x-auth is only for API mode; browser mode uses the logged-in browser at cdp_url")
        return 1
    missing = []
    for key in ("client_id_env", "client_secret_env"):
        try:
            resolve_secret(settings[key])
        except ConfigError:
            missing.append(settings[key])
    if missing:
        for name in sorted(set(missing)):
            print(f"Missing environment variable: {name}")
        return 2
    auth = XAuth(settings, data_dir, resolve_secret(settings["client_id_env"]), resolve_secret(settings["client_secret_env"]))
    try:
        if command == "init":
            print(auth.init())
            print("Sign in as the bot account. The redirect page will not load; that is expected. "
                  "Paste the full URL from the address bar into x-auth paste.")
        elif command == "paste":
            scope = auth.paste(url if url is not None else sys.stdin.readline().strip())
            print(f"Authorized; scope: {scope}")
        else:
            print(auth.status())
        return 0
    except XError as error:
        print(f"X: authorization failed; HTTP {error.status if error.status is not None else 'unavailable'}; {error.says}; run x-auth init again")
        return 1
    except Exception:
        print("X: authorization failed; run x-auth init again")
        return 1


def x_chat_command(config: InstanceConfig, data_dir: Path, append_env: Path, *, force: bool = False) -> int:
    settings = config.adapters.get("x", {})
    if settings.get("kind") == "x" and settings.get("mode") == "browser" and "client_id_env" not in settings:
        print("X: x-chat is not supported in browser mode")
        return 1
    if not sys.stdin.isatty():
        print("X Chat: unlock only works in an interactive terminal")
        return 1
    if settings.get("kind") != "x":
        print("X: the instance has no X adapter")
        return 1
    keys: bytearray | None = None
    try:
        original = append_env.read_text(encoding="utf-8") if append_env.exists() else ""
        import re

        assignment = re.compile(r"^\s*(?:export\s+)?VESSEL_X_CHAT_(?:KEYS|KEY_VERSION)\s*=.*$", re.MULTILINE)
        if assignment.search(original) and not force:
            print("X Chat: the file already has key variables; use --force to overwrite")
            return 1
        auth = XAuth(settings, data_dir, resolve_secret(settings["client_id_env"]), resolve_secret(settings["client_secret_env"]))
        result = XClient(auth).request("GET", f"/2/users/{settings['account_id']}/public_keys")
        public = records(result)
        if not public:
            print("X Chat is not set up for this account")
            return 1
        record = max(public, key=lambda item: int(item["public_key_version"]))
        juicebox = record.get("juicebox_config")
        if not isinstance(juicebox, dict):
            print("X Chat: no PIN backup is configured")
            return 1
        if "max_guess_count" in juicebox:
            print(f"X Chat: max_guess_count={juicebox['max_guess_count']}")
        version = str(record["public_key_version"])
        if not version.isdigit():
            raise ValueError
        pin = getpass.getpass("X Chat PIN (asked once; not retried after an error): ")
        try:
            keys = unlock_keys(json.dumps(juicebox), pin, settings["account_id"], version)
        finally:
            pin = ""
        if force:
            original = "\n".join(line for line in original.splitlines() if not assignment.fullmatch(line))
        content = original + ("\n" if original and not original.endswith("\n") else "")
        content += "VESSEL_X_CHAT_KEYS=" + base64.b64encode(keys).decode("ascii") + "\n"
        content += "VESSEL_X_CHAT_KEY_VERSION=" + version + "\n"
        atomic_write(append_env, content)
        print("X Chat: keys saved")
        return 0
    except ChatCryptoError as error:
        if "pin" in error.kind.lower() and "invalid" in error.kind.lower():
            print(f"Wrong PIN; {error.guesses_remaining} attempts left" if error.guesses_remaining is not None
                  else "Wrong PIN; attempts left unknown")
        else:
            print("X Chat: " + error.kind)
        return 1
    except ConfigError as error:
        print(str(error))
        return 2
    except (XError, OSError, ValueError, ImportError, KeyError, TypeError, EOFError):
        print("X Chat: unlock failed")
        return 1
    finally:
        if keys is not None:
            keys[:] = b"\0" * len(keys)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def load_remote_configuration(source: OpenVikingInstance, *, sleep: Callable[[float], object],
                              should_stop: Callable[[], bool]) -> InstanceConfig | None:
    while not should_stop():
        try:
            return source.configuration()
        except MemoryUnavailable:
            logging.getLogger(__name__).info("action=instance_unavailable")
            sleep(60)
    return None


def run_loop(engine: Heartbeat, *, once: bool = False, clock: Callable[[], datetime] = utcnow,
             sleep: Callable[[float], object] = time.sleep,
             should_stop: Callable[[], bool] = lambda: False,
             jitter: Callable[[float, float], float] = random.uniform) -> int:
    engine.should_stop = should_stop
    now = clock()
    engine.lifecycle.start(now)
    engine.synchronize(now)
    wake = planned_wake(engine.store.data, now, engine.config.heartbeat, startup=True,
                        exhausted=engine.budget.remaining(now) <= 0, platforms=list(engine.adapters))
    try:
        while not should_stop() and not engine.taken_over:
            now = clock()
            early = engine.watch(now, wake) if now < wake.at else None
            if early is not None:
                wake = early
            else:
                engine.collect(now)
                if now < wake.at:
                    next_watch = engine.next_watch_at(now, wake)
                    deadline = wake.at
                    if next_watch is not None:
                        deadline = min(deadline, next_watch)
                        # Browser checks can consume part of another platform's interval.
                        now = clock()
                    if now < deadline:
                        sleep(min(60.0, (deadline - now).total_seconds()))
                    continue
            engine.run(now, wake)
            if once or engine.taken_over:
                return 0
            now = clock()
            hb = engine.config.heartbeat
            wake = planned_wake(engine.store.data, now, hb,
                                jitter_factor=jitter(1 - hb.jitter, 1 + hb.jitter),
                                exhausted=engine.budget.remaining(now) <= 0, platforms=list(engine.adapters))
        return 0
    finally:
        if should_stop() and not engine.taken_over:
            engine.stop(clock())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vessel")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Run an instance")
    run.add_argument("--instance", type=Path)
    run.add_argument("--data", type=Path)
    run.add_argument("--takeover", action="store_true")
    run.add_argument("--once", action="store_true")
    run.add_argument("--dry-run", action="store_true")
    check = commands.add_parser("check", help="Check connectivity and record maintenance costs")
    check.add_argument("--instance", type=Path)
    check.add_argument("--data", type=Path)
    check.add_argument("--skip-model", action="store_true")
    check.add_argument("--skip-memory", action="store_true")
    check.add_argument("--skip-replay", action="store_true")
    check.add_argument("--skip-platform", action="store_true")
    check.add_argument("--skip-image", action="store_true")
    check.add_argument("--draw", action="store_true")
    bili = commands.add_parser("bilibili-auth", help="Manage local Bilibili login")
    bili_commands = bili.add_subparsers(dest="auth_command", required=True)
    for command in ("login", "status", "logout"):
        subcommand = bili_commands.add_parser(command)
        subcommand.add_argument("--instance", type=Path)
        subcommand.add_argument("--data", type=Path)
    auth = commands.add_parser("x-auth", help="Authorize the X adapter")
    auth_commands = auth.add_subparsers(dest="auth_command", required=True)
    for command in ("init", "paste", "status"):
        subcommand = auth_commands.add_parser(command)
        subcommand.add_argument("--instance", type=Path)
        subcommand.add_argument("--data", type=Path)
        if command == "paste":
            subcommand.add_argument("url", nargs="?")
    instance = commands.add_parser("instance", help="Import an instance into OpenViking")
    chat = commands.add_parser("x-chat", help="Unlock existing X Chat keys")
    chat_commands = chat.add_subparsers(dest="chat_command", required=True)
    unlock = chat_commands.add_parser("unlock")
    unlock.add_argument("--instance", type=Path)
    unlock.add_argument("--data", type=Path)
    unlock.add_argument("--append-env", type=Path, required=True)
    unlock.add_argument("--force", action="store_true")
    instance_commands = instance.add_subparsers(dest="instance_command", required=True)
    importing = instance_commands.add_parser("import")
    importing.add_argument("directory", type=Path)
    importing.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stopped = Event()
    previous_handlers = {}

    def stopping(signum: int, frame: object) -> None:
        stopped.set()

    try:
        if args.command == "run":
            for name in (signal.SIGTERM, signal.SIGINT):
                previous_handlers[name] = signal.signal(name, stopping)
        ov_mode = args.command == "instance" or args.instance is None
        if ov_mode:
            missing = missing_environment()
            if args.command != "instance" and args.data is None:
                missing.append("--data")
            if missing:
                for name in missing:
                    print(f"Missing: {name}")
                return 2
            settings = environment_settings()
            source = OpenVikingInstance(OpenVikingClient(settings, resolve_secret("VESSEL_OV_API_KEY")))
            if args.command == "instance":
                existing = source.import_instance(args.directory, force=args.force)
                if existing:
                    print("Already exists: " + ", ".join(existing))
                    return 1
                print("Instance import confirmed: every file was read back")
                return 0
            config = load_remote_configuration(source, sleep=stopped.wait, should_stop=stopped.is_set)
            if config is None:
                return 0
            data_dir = args.data
        else:
            config = load_config(args.instance)
            source = LocalInstance(args.instance)
            configured_dir = Path(config.data_dir)
            data_dir = args.data or (configured_dir if configured_dir.is_absolute() else args.instance / configured_dir)
        if args.command == "check":
            return check_instance(config, data_dir, skip_model=args.skip_model, skip_memory=args.skip_memory,
                                  skip_replay=args.skip_replay, skip_platform=args.skip_platform,
                                  skip_image=args.skip_image, draw=args.draw)
        if args.command == "bilibili-auth":
            return bilibili_auth_command(config, data_dir, args.auth_command)
        if args.command == "x-auth":
            return x_auth_command(config, data_dir, args.auth_command, getattr(args, "url", None))
        if args.command == "x-chat":
            return x_chat_command(config, data_dir, args.append_env, force=args.force)
        missing = required_secrets(config, adapters=True)
        if missing:
            for name in missing:
                logging.getLogger(__name__).error("action=missing_secret variable=%s", name)
            return 1
        provider = build_provider(config.provider)
        # A read-only dry run creates no lock file and works from a private state snapshot.
        lock = nullcontext() if args.dry_run else DataLock(data_dir)
        with lock:
            store = StateStore(data_dir, dry_run=args.dry_run)
            mirror = StateMirror(source, store, config) if ov_mode else None
            if mirror:
                mirror.start(utcnow(), takeover=args.takeover)
            backend = build_memory(config, data_dir, dry_run=args.dry_run)
            memory = CachedMemory(backend, data_dir, dry_run=args.dry_run)
            ledger = Ledger(data_dir, memory, config.zone, dry_run=args.dry_run)
            adapters = {}
            for name, settings in config.adapters.items():
                if settings.get("enabled", True):
                    adapters[name] = build_adapter(name, settings, data_dir)
            capture = SessionCapture(source.client, store, config.name, config.zone) if ov_mode else None
            engine = Heartbeat(config, store, provider, adapters, memory, ledger, source=source,
                               capture=capture, mirror=mirror, clock=utcnow)
            return run_loop(engine, once=args.once, clock=utcnow, sleep=stopped.wait, should_stop=stopped.is_set)
    except KeyboardInterrupt:
        stopped.set()
        return 0
    except MemoryUnavailable:
        logging.getLogger(__name__).error("action=instance_unavailable")
        return 1
    except ConfigError as error:
        print(str(error))
        logging.getLogger(__name__).error("action=startup_or_storage_failed")
        return 1
    except (OSError, ValueError, RuntimeError) as error:
        if str(error) == "Another host may be running; use --takeover":
            print("Another machine may still be running this bot; use --takeover once you are sure it has stopped")
        logging.getLogger(__name__).error("action=startup_or_storage_failed")
        return 1
    finally:
        for name, handler in previous_handlers.items():
            signal.signal(name, handler)


if __name__ == "__main__":
    raise SystemExit(main())

