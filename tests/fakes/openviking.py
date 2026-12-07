"""Stateful synthetic OV server behind the standard transport contract."""

from __future__ import annotations

from copy import deepcopy
import json
from urllib.parse import parse_qs, urlsplit

from tests.fakes.transport import FakeTransport, response
from vessel.http import HttpResponse
from vessel.types import Json

FIND_LIMIT = 100


class OpenVikingTransport(FakeTransport):
    def __init__(self, files: dict[str, str] | None = None) -> None:
        super().__init__([])
        self.files = dict(files or {})
        self.sessions: dict[str, Json] = {}
        self.failures: dict[tuple[str, str], int] = {}
        self.unavailable: set[str] = set()
        self.policy_sticks = True
        self.writes_stick = True
        self.tasks: dict[str, Json | None] = {}
        self.task_script: dict[str, list[Json | None]] = {}
        self.hits: list[Json] = []
        self.task_counter = 0
        self.images: dict[str, tuple[bytes, str]] = {}
        self.temporary_images: dict[str, tuple[str, bytes, str]] = {}

    def request(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> HttpResponse:
        self.calls.append((method, url, headers, body, timeout))
        parsed = urlsplit(url)
        path = parsed.path.removeprefix("/api/v1/")
        key = (method, path)
        if self.failures.get(key, 0):
            self.failures[key] -= 1
            return response({}, 500)
        if path == "resources/temp_upload":
            assert method == "POST" and body is not None
            boundary = headers["Content-Type"].split("boundary=", 1)[1].encode("ascii")
            heading, payload = body.split(b"\r\n\r\n", 1)
            assert b'name="file"' in heading
            filename = heading.split(b'filename="', 1)[1].split(b'"', 1)[0].decode("ascii")
            mime = heading.split(b"Content-Type: ", 1)[1].decode("ascii")
            identity = f"temp-{len(self.temporary_images) + 1}"
            self.temporary_images[identity] = (filename, payload.removesuffix(b"\r\n--" + boundary + b"--\r\n"), mime)
            return response({"status": "ok", "result": {"temp_file_id": identity}})
        values = {key: items[0] for key, items in parse_qs(parsed.query).items()} if method in {"GET", "DELETE"} else json.loads(body or b"{}")
        if path == "resources":
            assert method == "POST" and values["wait"] is False
            filename, data, mime = self.temporary_images[values["temp_file_id"]]
            self.images[values["to"].rstrip("/") + "/" + filename] = (data, mime)
            return response({"status": "ok", "result": {"uri": values["to"]}})
        if path == "content/download":
            if values["uri"] in self.unavailable:
                return response({}, 500)
            if any(uri.startswith(values["uri"].rstrip("/") + "/") for uri in self.images):
                return response({}, 400)
            image = self.images.get(values["uri"])
            return HttpResponse(200, {"Content-Type": "application/octet-stream"}, image[0]) if image else response({}, 404)
        if path == "content/read":
            uri = values["uri"]
            if uri in self.unavailable:
                return response({}, 500)
            return response({"status": "ok", "result": self.files[uri]}) if uri in self.files else response({}, 404)
        if path == "content/write":
            if self.writes_stick:
                self.files[values["uri"]] = values["content"]
            return response({"status": "ok"})
        if path == "sessions" and method == "POST":
            config: Json = {"auto_commit_policy": {"messages": 100},
                            "memory_policy": {"self": {"enabled": True}, "peer": {"enabled": True}}}
            if self.policy_sticks:
                config.update({key: deepcopy(values[key]) for key in ("auto_commit_policy", "memory_policy") if key in values})
            config["memory_policy"]["working_memory"] = {"enabled": True}
            self.sessions[values["session_id"]] = {"config": config, "messages": []}
            return response({"status": "ok"}, 201)
        if path.startswith("sessions/"):
            segments = path.split("/")
            session = self.sessions.get(segments[1])
            if session is None:
                return response({}, 404)
            if len(segments) == 2 and method == "GET":
                return response({"status": "ok", "result": deepcopy(session)})
            if segments[2:] == ["config"] and method == "PATCH":
                if self.policy_sticks:
                    session["config"].update(values)
                return response({"status": "ok"})
            if segments[2:] == ["messages", "batch"] and method == "POST":
                session["messages"].extend(values["messages"])
                return response({"status": "ok"})
            if segments[2:] == ["commit"] and method == "POST":
                self.task_counter += 1
                identity = f"task-{self.task_counter}"
                self.tasks[identity] = {"status": "running"}
                return response({"status": "ok", "result": {"task_id": identity}})
        if path.startswith("tasks/") and method == "GET":
            identity = path.split("/", 1)[1]
            script = self.task_script.get(identity, [])
            if script:
                self.tasks[identity] = script.pop(0)
            task = self.tasks.get(identity)
            return response({"status": "ok", "result": deepcopy(task)}) if task is not None else response({}, 404)
        if path == "search/find":
            if values.get("limit", 8) > FIND_LIMIT:
                return response({"detail": [{"loc": ["body", "limit"], "ctx": {"le": FIND_LIMIT}}]}, 422)
            found = [deepcopy(item) for item in self.hits if item["uri"].startswith(values["target_uri"])]
            # Stable sorting preserves the supplied order when scores are absent.
            found.sort(key=lambda item: item.get("score", float("-inf")), reverse=True)
            return response({"status": "ok", "result": {"memories": found[:values.get("limit", 8)]}})
        if path == "search/grep":
            return response({"status": "ok", "result": {}})
        if path == "fs/ls":
            root = values["uri"].rstrip("/") + "/"
            entries: dict[str, Json] = {}
            recursive = values.get("recursive") == "true"
            for uri in sorted(self.files):
                if not uri.startswith(root):
                    continue
                suffix = uri[len(root):]
                if not recursive and "/" in suffix:
                    directory = root + suffix.split("/", 1)[0] + "/"
                    entries[directory] = {"uri": directory, "isDir": True}
                else:
                    entries[uri] = {"uri": uri, "isDir": False}
            return response({"status": "ok", "result": list(entries.values())})
        if path == "fs" and method == "DELETE":
            assert values.get("recursive") == "false" and body is None
            self.files.pop(values["uri"], None)
            return response({"status": "ok"})
        raise AssertionError("Unexpected synthetic OV request")
