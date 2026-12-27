"""A stand-in for a PinePods server, for tests.

async with FakePinePods() as server:
    plugin = Plugin(..., api=server.api())
    ...
    result = await server.action("hello", {"kind": "settings"})
"""

from __future__ import annotations

import asyncio
import json
import threading
import unittest
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from .client import Api, Json, Plugin

TOKEN = "ppl_" + "0" * 64


class _FakeApi(Api):
    socket_port = 0

    @property
    def socket_address(self) -> str:
        return f"ws://127.0.0.1:{self.socket_port}/ws/api/plugin/connect"


def playback(episode_id: int, **changes: Any) -> Json:
    """An answer to `/playback`."""
    return {
        "url": f"https://example.com/{episode_id}.mp3",
        "path": None,
        "expires_at": None,
        "content_type": "audio/mpeg",
        "title": f"Episode {episode_id}",
        "podcast": "A podcast",
        "artwork": None,
        "duration": 1800.0,
        "resume": 0.0,
        "start_skip": 0.0,
        "end_skip": 0.0,
        "speed": 1.0,
        "skips": [],
        "ads_from_length": None,
        **changes,
    }


class FakePinePods:
    """Set what it should answer, and look at what it got."""

    def __init__(self) -> None:
        self.scopes = ["interface", "devices", "playback", "progress", "queue"]
        #: What the user entered in the form.
        self.settings: Json = {}
        #: Answers of `/playback` by episode. An `int` is an error with that status.
        self.playbacks: dict[int, Json | int] = {}
        #: Answers of `/next`, one after another. Then there's nothing.
        self.following: list[Json | None] = []
        #: Answer every request with this status.
        self.fail: int | None = None

        self.interface: Json = {}
        self.statuses: list[Json] = []
        self.progress: list[Json] = []
        #: Every request: method, path and body.
        self.requests: list[tuple[str, str, Json]] = []
        #: Every message on the socket.
        self.messages: list[Json] = []
        self.connections = 0

        self._socket: ServerConnection | None = None
        self._results: dict[str, asyncio.Future[Json]] = {}
        self._http: ThreadingHTTPServer | None = None
        self._ws: Server | None = None
        self._ports = (0, 0)

    def api(self) -> Api:
        api = _FakeApi(f"http://127.0.0.1:{self._ports[0]}", TOKEN)
        api.socket_port = self._ports[1]
        return api

    async def __aenter__(self) -> FakePinePods:
        await self.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.stop()

    async def start(self) -> None:
        """Start, or come back at the same address after `stop`."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else {}
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    status, answer = 401, {"error": "Authorization failed", "message": "Unknown token"}
                else:
                    path = urllib.parse.urlsplit(self.path).path.removeprefix("/api/plugin/v1")
                    status, answer = fake._answer(self.command, path, body)
                raw = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_POST = do_PUT = do_GET

            def log_message(self, *_: Any) -> None:
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", self._ports[0]), Handler)
        threading.Thread(target=self._http.serve_forever, args=(0.02,), daemon=True).start()
        self._ws = await serve(self._connected, "127.0.0.1", self._ports[1])
        self._ports = (self._http.server_port, next(iter(self._ws.sockets)).getsockname()[1])

    async def stop(self) -> None:
        if self._http:
            await asyncio.to_thread(self._http.shutdown)
            self._http.server_close()
        if self._ws:
            self._ws.close()
            await self._ws.wait_closed()
        self._http = self._ws = None

    def _answer(self, method: str, path: str, body: Json) -> tuple[int, Any]:
        self.requests.append((method, path, body))
        if self.fail:
            return self.fail, {"error": "refused", "message": "Refused"}
        match method, path:
            case "GET", "/me":
                return 200, {"plugin_id": 1, "name": "Test", "scopes": self.scopes, "user_id": 2}
            case "PUT", "/interface":
                self.interface = body
                for field in body["settings"]:
                    if field["type"] == "select" and self.settings.get(field["key"]) not in [
                        o["value"] for o in field["options"]
                    ]:
                        self.settings.pop(field["key"], None)
                return 200, body
            case "PUT", "/status":
                self.statuses.append(body)
                return 200, body
            case "GET", "/settings":
                fields = self.interface.get("settings", [])
                return 200, {"values": {f["key"]: self.settings.get(f["key"], f.get("default")) for f in fields}}
            case "POST", "/playback":
                answer = self.playbacks.get(body["episode_id"], 404)
                if isinstance(answer, int):
                    code = {404: "not_found", 409: "not_downloaded", 422: "unplayable"}.get(answer, "error")
                    return answer, {"error": code, "message": "Can't be played"}
                return 200, answer
            case "POST", "/progress":
                self.progress += body["updates"]
                return 200, {"results": []}
            case "POST", "/next":
                return 200, self.following.pop(0) if self.following else None
        return 404, {"error": "not_found", "message": "Not found"}

    # ---- the socket ----

    async def _connected(self, socket: ServerConnection) -> None:
        self._socket = socket
        self.connections += 1
        await socket.send(json.dumps({"type": "ready", "protocol": 1}))
        try:
            async for raw in socket:
                message = json.loads(raw)
                self.messages.append(message)
                if message["type"] == "result" and message["cmd_id"] in self._results:
                    self._results.pop(message["cmd_id"]).set_result(message)
        except ConnectionClosed:
            pass

    async def send(self, message: Json) -> None:
        assert self._socket
        await self._socket.send(json.dumps(message))

    async def _ask(self, message: Json) -> Json:
        cmd_id = uuid.uuid4().hex
        result: asyncio.Future[Json] = asyncio.get_running_loop().create_future()
        self._results[cmd_id] = result
        await self.send({**message, "cmd_id": cmd_id})
        async with asyncio.timeout(10):
            return await result

    async def action(self, action: str, target: Json) -> Json:
        """The user picks an action. Returns the plugin's result."""
        return await self._ask({"type": "action", "action": action, "target": target})

    async def command(self, device_id: str, action: str, **args: Any) -> Json:
        """The user wants something from a device. Returns the plugin's result."""
        return await self._ask({"type": "command", "device_id": device_id, "action": action, "args": args})

    async def change_settings(self, **values: Any) -> None:
        """The user saves the form."""
        self.settings |= values
        await self.send({"type": "settings_changed"})

    async def close_socket(self, code: int) -> None:
        assert self._socket
        await self._socket.close(code)

    def reports(self) -> list[Json]:
        return [m for m in self.messages if m["type"] == "report"]


async def until(condition: Any, seconds: float = 5.0) -> Any:
    """Wait until `condition()` is true, and return it."""
    async with asyncio.timeout(seconds):
        while not (value := condition()):  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    return value


class PluginTestCase(unittest.IsolatedAsyncioTestCase):
    """Runs a plugin against `self.server` in every test."""

    #: What the user entered in the form.
    settings: Json = {}

    def create(self, api: Api) -> Plugin:
        raise NotImplementedError

    def prepare(self) -> None:
        """Change `self.server` before the plugin connects."""

    async def asyncSetUp(self) -> None:
        self.server = await self.enterAsyncContext(FakePinePods())
        self.server.settings = dict(self.settings)
        self.prepare()
        self.plugin = self.create(self.server.api())
        self.running = asyncio.create_task(self.plugin.run())
        self.addAsyncCleanup(self.stop_plugin)
        await until(lambda: self.plugin.connected or self.running.done())

    async def stop_plugin(self) -> None:
        self.running.cancel()
        await asyncio.gather(self.running, return_exceptions=True)
