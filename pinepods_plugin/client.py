"""The connection to PinePods: HTTP requests, the socket, settings, actions and devices."""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
import os
import random
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Sequence
from pathlib import Path
from typing import Any, TypedDict

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

log = logging.getLogger("pinepods")

Json = dict[str, Any]
Action = Callable[[Json], Awaitable[str | None]]

HTTP_TIMEOUT = 20.0
#: The server gives a device 45 seconds and an action 20. Answering first gives a better message.
COMMAND_TIMEOUT = 40.0
ACTION_TIMEOUT = 18.0
#: How long to wait when trying again soon can't help.
LONG_WAIT = 60.0
MAX_WAIT = 60.0
#: A connection that lasted this long was a good one: start again with short waits.
GOOD_AFTER = 30.0

REPLACED, REVOKED, TOO_FAST, TOO_MANY_DEVICES, TOO_LARGE = 4000, 4001, 4002, 4004, 1009


class Refused(Exception):
    """Raise this from an action or a device command that can't be done.

    `message` is shown to the user, for actions only. `reason` picks what the apps say about a
    device: offline, in_use, unplayable, not_found, not_downloaded, cannot_reach_server,
    no_server_address, nothing_next or refused.
    """

    def __init__(self, message: str | None = None, *, reason: str = "refused"):
        super().__init__(message or reason)
        self.message = message
        self.reason = reason


class ApiError(Exception):
    """The server understood the request and said no. Asking the same again won't help."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{status}: {message}")
        self.status = status
        self.code = code
        self.message = message


class Unreachable(Exception):
    """The server can't be reached, or can't answer right now. Try again later.

    `arrived` is true when the server may have done what it was asked: only the answer was lost.
    """

    def __init__(self, message: str, *, arrived: bool = False):
        super().__init__(message)
        self.arrived = arrived


class Stopped(Exception):
    """The plugin can't go on until a person changes something."""


class Secret(str):
    """A text that hides itself when it's logged as part of something else."""

    def __repr__(self) -> str:
        return "'***'"


class EpisodeRef(TypedDict):
    episode_id: int
    is_youtube: bool


class Skip(TypedDict):
    start: float
    end: float
    ad: bool


class Playback(TypedDict):
    """The answer to `Api.playback`. The documentation explains each field."""

    url: str | None
    path: str | None
    expires_at: int | None
    content_type: str
    title: str
    podcast: str
    artwork: str | None
    duration: float
    resume: float
    start_skip: float
    end_skip: float
    speed: float
    skips: list[Skip]
    ads_from_length: float | None


class NextEpisode(TypedDict):
    """The answer to `Api.next`."""

    episode_id: int
    is_youtube: bool
    playlist_id: int | None
    source: str
    anchor: EpisodeRef | None


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib would send the token along to wherever it's redirected."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class _Connect(connect):
    def process_redirect(self, exc: Exception) -> Exception | str:
        return exc


class Api:
    """The requests a plugin can make. Each needs the scope named in its description."""

    def __init__(self, server: str, token: str):
        parts = urllib.parse.urlsplit(server)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise Stopped("PINEPODS_URL has to be an address like http://192.168.1.10:8040")
        self.server = server.rstrip("/")
        self._token = token
        self._opener = urllib.request.build_opener(_NoRedirects)

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}", "User-Agent": "PinePods plugin"}

    @property
    def socket_address(self) -> str:
        return "ws" + self.server.removeprefix("http") + "/ws/api/plugin/connect"

    async def request(self, method: str, path: str, body: Any = None) -> Any:
        """Ask the server something. Raises `ApiError` or `Unreachable`."""
        return await asyncio.to_thread(self._request, method, path, body)

    def _request(self, method: str, path: str, body: Any) -> Any:
        request = urllib.request.Request(
            f"{self.server}/api/plugin/v1{path}",
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={**self.headers, "Content-Type": "application/json"},
        )
        try:
            with self._opener.open(request, timeout=HTTP_TIMEOUT) as response:
                return json.load(response)
        except urllib.error.HTTPError as e:
            with e:
                raise self._error(e) from None
        except urllib.error.URLError as e:
            raise Unreachable(f"Can't reach PinePods: {e.reason}") from None
        except (OSError, http.client.HTTPException) as e:
            raise Unreachable(f"PinePods didn't answer: {e}", arrived=True) from None
        except ValueError:
            raise Unreachable("What answers at PINEPODS_URL isn't PinePods", arrived=True) from None

    @staticmethod
    def _error(e: urllib.error.HTTPError) -> Exception:
        if 300 <= e.code < 400:
            to = urllib.parse.urlsplit(e.headers.get("Location") or "")
            return Unreachable(f"PINEPODS_URL leads on to {to.scheme}://{to.netloc}. Use that address")
        if e.code >= 500 or e.code == 429:
            return Unreachable(f"PinePods can't answer right now ({e.code})", arrived=e.code >= 500)
        try:
            answer = json.loads(e.read(64 * 1024))
            code, message = str(answer["error"]), str(answer.get("message") or answer["error"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            code, message = "error", e.reason or "refused"
        return ApiError(e.code, code, message)

    async def me(self) -> Json:
        """Who the token is for. Any scope."""
        answer: Json = await self.request("GET", "/me")
        return answer

    async def playback(
        self, episode_id: int, is_youtube: bool = False, *, via_server: bool = False, video: bool = False
    ) -> Playback:
        """Where the audio is, where to start and what to skip. Scope `playback`."""
        body = {"episode_id": episode_id, "is_youtube": is_youtube, "via_server": via_server, "video": video}
        answer: Playback = await self.request("POST", "/playback", body)
        return answer

    async def progress(self, updates: list[Json], client: str = "speaker") -> list[Json]:
        """Save how far the user listened. `at` in an update is this computer's time in
        milliseconds. Scope `progress`."""
        body = {"sent_at": int(time.time() * 1000), "client": client, "updates": updates}
        results: list[Json] = (await self.request("POST", "/progress", body))["results"]
        return results

    async def next(
        self,
        episode: EpisodeRef,
        *,
        playlist_id: int | None = None,
        skip: bool = False,
        anchor: EpisodeRef | None = None,
        passed_over: Sequence[EpisodeRef] = (),
    ) -> NextEpisode | None:
        """What plays after `episode`. Scope `queue`."""
        body = {**episode, "playlist_id": playlist_id, "skip": skip, "anchor": anchor, "passed_over": list(passed_over)}
        answer: NextEpisode | None = await self.request("POST", "/next", body)
        return answer


class Device:
    """Something that plays, shown in the user's device list. Subclass it and give it to
    `Plugin.add_device`."""

    #: Yours to choose, and the same every time: up to 100 visible characters without spaces.
    id: str = "device"
    name: str = "Device"
    #: "speaker" or "tv"
    kind: str = "speaker"
    #: What it can do, such as "play", "pause" and "volume_set".
    capabilities: Sequence[str] = ()
    #: Extra controls for the apps to show.
    controls: Sequence[Json] = ()

    async def command(self, action: str, args: Json) -> None:
        """The user wants something. Return when it's done, or raise `Refused`.
        `args` come from the user's app as they are."""
        raise Refused()

    def report(self) -> Json:
        """What it's doing now. Call `Plugin.report` whenever this changes."""
        return {"episode_id": 0}

    async def release(self) -> None:
        """The plugin may not act for its user any more: stop playing."""


class Plugin:
    """One plugin: what it shows in the apps, and its connection to the server.

        plugin = Plugin(description="Says hello", settings=[...], scopes=["interface"])

        @plugin.action("hello", "Say hello", icon="bell", places=["episode"])
        async def hello(target):
            return "Hello!"

        run(plugin.run())

    The address and token come from the environment. Tests can pass their own `api`.
    """

    def __init__(
        self,
        *,
        description: str | None = None,
        settings: Iterable[Json] = (),
        scopes: Iterable[str] = ("interface",),
        api: Api | None = None,
    ):
        self.api = api or api_from_env()
        self.description = description
        self.setting_fields: list[Json] = list(settings)
        self.scopes = set(scopes)
        #: What the user entered, by key. Filled in before the first action or command.
        self.settings: Json = {}
        self._actions: dict[str, tuple[Json, Action]] = {}
        self._devices: dict[str, Device] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._settings_handler: Callable[[Json], Awaitable[None]] | None = None
        self._connect_handler: Callable[[], Awaitable[None]] | None = None
        self._background: list[Callable[[], Coroutine[Any, Any, None]]] = []
        self._status: Json | None = None
        self._health = Path(os.environ.get("HEALTH_FILE") or "/tmp/pinepods-plugin-health")

        self._socket: ClientConnection | None = None
        self._ready = asyncio.Event()
        self._changed = asyncio.Event()
        self._tasks: set[asyncio.Task[None]] = set()
        self._problem: Exception | None = None

    @property
    def connected(self) -> bool:
        """Connected, and everything is set up."""
        return self._ready.is_set()

    # ---- what a plugin is made of ----

    def action(
        self, id: str, label: str, *, places: Sequence[str], icon: str = "plug", confirm: str | None = None
    ) -> Callable[[Action], Action]:
        """Offer an action. `places` are "episode", "podcast" and "settings".

        The function gets the target and returns what to tell the user, or raises `Refused`. It
        has 18 seconds.
        """

        def add(function: Action) -> Action:
            shown = {"id": id, "label": label, "icon": icon, "places": list(places), "confirm": confirm}
            self._actions[id] = (shown, function)
            return function

        return add

    def on_settings(self, function: Callable[[Json], Awaitable[None]]) -> Callable[[Json], Awaitable[None]]:
        """Call this with the settings on every connect, and when the user changes them."""
        self._settings_handler = function
        return function

    def before_describing(self, function: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
        """Call this on every connect, before `setting_fields` are sent. For options that aren't
        always the same. While the one the user chose isn't among them, the setting counts as not
        set; to go on using it, offer it anyway. `stored_settings` has it."""
        self._connect_handler = function
        return function

    async def stored_settings(self) -> Json:
        """The settings as the server has them now, for the description it has."""
        values: Json = (await self.api.request("GET", "/settings"))["values"]
        return values

    def background(self, function: Callable[[], Coroutine[Any, Any, None]]) -> None:
        """Run this for as long as the plugin runs."""
        self._background.append(function)

    async def add_device(self, device: Device) -> None:
        """Show a device, or its new name, capabilities or controls."""
        self._devices[device.id] = device
        if self._ready.is_set():
            await self._register(device)

    async def remove_device(self, device: Device) -> None:
        if self._devices.pop(device.id, None):
            await self._send({"type": "unregister", "device_id": device.id})

    async def report(self, device: Device) -> None:
        """Tell the apps what a device is doing."""
        if self._ready.is_set() and device.id in self._devices:
            await self._send({"type": "report", "device_id": device.id, **device.report()})

    async def set_status(self, state: str, text: str) -> None:
        """One line shown with the plugin. `state` is "ok", "warning" or "error"."""
        status = {"state": state, "text": text[:300]}
        if status != self._status:
            self._status = status
            if self._socket:
                await self._send_status()

    async def describe(self) -> None:
        """Send the description again, after a change to `setting_fields`."""
        actions = [shown for shown, _ in self._actions.values()]
        interface = {"description": self.description, "settings": self.setting_fields, "actions": actions}
        try:
            await self.api.request("PUT", "/interface", interface)
        except ApiError as e:
            if e.status == 400:
                raise Stopped(f"PinePods doesn't accept this plugin's description. {e.message}") from None
            raise

    # ---- running ----

    async def run(self) -> None:
        """Connect, and stay connected. Only ends by raising `Stopped`."""
        background = [asyncio.create_task(f()) for f in self._background]
        connection = asyncio.create_task(self._stay_connected())
        try:
            done, _ = await asyncio.wait([connection, *background], return_when=asyncio.FIRST_EXCEPTION)
            for task in done:
                task.result()
        finally:
            for device in self._devices.values():
                try:
                    async with asyncio.timeout(5), self.lock(device):
                        await device.release()
                except Exception as e:
                    log.warning("Letting go of %s failed: %s", device.name, e)
            tasks = [connection, *background, *self._tasks]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _stay_connected(self) -> None:
        tries = 0
        while True:
            started = time.monotonic()
            wait = await self._connect_once()
            if time.monotonic() - started > GOOD_AFTER:
                tries = 0
            if wait is None:
                wait = min(2.0**tries, MAX_WAIT)
                tries += 1
            # Not every plugin at the same moment.
            wait *= random.uniform(0.5, 1)
            log.info("Trying again in %.0f seconds", wait)
            await asyncio.sleep(wait)

    async def _connect_once(self) -> float | None:
        """One connection, from start to end. Returns how long to wait, if there's a reason to."""
        self._problem = None
        code: int | None = None
        try:
            await self._check_token()
            address = self.api.socket_address
            async with _Connect(address, additional_headers=self.api.headers, open_timeout=HTTP_TIMEOUT) as socket:
                keeper = asyncio.create_task(self._keep(socket))
                try:
                    async for message in socket:
                        self._receive(socket, message)
                finally:
                    self._ready.clear()
                    self._socket = None
                    keeper.cancel()
                    await asyncio.gather(keeper, return_exceptions=True)
            code = socket.close_code
        except ConnectionClosed as e:
            code = e.rcvd.code if e.rcvd else None
        except InvalidStatus as e:
            self._problem = ApiError(e.response.status_code, "refused", "the socket was refused")
        except (InvalidHandshake, OSError) as e:
            self._problem = Unreachable(f"Can't connect to PinePods: {e}")
        except (ApiError, Unreachable) as e:
            self._problem = e
        return await self._why(code)

    async def _why(self, code: int | None) -> float | None:
        problem = self._problem
        if isinstance(problem, Stopped):
            raise problem
        if isinstance(problem, ApiError):
            if problem.status == 401:
                raise Stopped("This token isn't valid, or was revoked. Create a plugin in PinePods and use its token")
            if problem.status == 403:
                log.warning("PinePods refused: %s", problem.message)
                await self._release()
            elif problem.status == 404:
                log.warning("This server doesn't know plugins. It takes PinePods 0.9.4 or newer")
            else:
                log.warning("PinePods refused: %s", problem)
            return LONG_WAIT
        if problem:
            log.warning("%s", problem)
            return None
        if code == REPLACED:
            raise Stopped("Another program connected with this token. Give each plugin its own")
        if code == REVOKED:
            log.warning("PinePods ended the connection: the token was revoked, or plugins were turned off")
            await self._release()
            # The next try finds out which.
            return 1.0
        if code in (TOO_FAST, TOO_MANY_DEVICES, TOO_LARGE):
            log.error("PinePods ended the connection (%s): this plugin sends too much", code)
            return MAX_WAIT
        log.warning("The connection was lost")
        return None

    async def _release(self) -> None:
        for device in list(self._devices.values()):
            async with self.lock(device):
                await device.release()

    async def _check_token(self) -> None:
        me = await self.api.me()
        missing = self.scopes - set(me["scopes"])
        if missing:
            raise Stopped(
                f"The token doesn't allow: {', '.join(sorted(missing))}. That can't be changed later, so create"
                " the plugin again with everything ticked that its page asks for"
            )
        log.info("Connecting to PinePods as %r", me["name"])

    async def _keep(self, socket: ClientConnection) -> None:
        """Set everything up, then follow the settings. The socket is read meanwhile."""
        try:
            if self._connect_handler:
                await self._connect_handler()
            await self.describe()
            await self._read_settings()
            self._socket = socket
            for device in self._devices.values():
                await self._register(device)
            self._ready.set()
            for device in self._devices.values():
                await self.report(device)
            if self._status:
                await self._send_status()
            log.info("Connected")
            while True:
                self._health.touch()
                try:
                    async with asyncio.timeout(15):
                        await self._changed.wait()
                except TimeoutError:
                    continue
                log.info("The settings changed")
                await self._read_settings()
                await asyncio.sleep(1)
        except ConnectionClosed:
            return
        except Exception as e:
            if not isinstance(e, (ApiError, Unreachable, Stopped)):
                log.exception("Setting up failed")
            self._problem = e
            await socket.close()

    async def _read_settings(self) -> None:
        self._changed.clear()
        values = await self.stored_settings()
        secrets = {f["key"] for f in self.setting_fields if f["type"] == "secret"}
        self.settings = {k: Secret(v) if k in secrets and v else v for k, v in values.items()}
        if self._settings_handler:
            await self._settings_handler(self.settings)

    async def _send_status(self) -> None:
        try:
            await self.api.request("PUT", "/status", self._status)
        except (ApiError, Unreachable) as e:
            log.warning("Updating the status failed: %s", e)

    async def _register(self, device: Device) -> None:
        await self._send(
            {
                "type": "register",
                "device_id": device.id,
                "name": device.name,
                "device_type": device.kind,
                "capabilities": list(device.capabilities),
                "controls": list(device.controls),
            }
        )

    # ---- messages ----

    async def _send(self, message: Json, socket: ClientConnection | None = None) -> None:
        """What's sent while there's no connection is lost: after connecting, everything is sent again."""
        socket = socket or self._socket
        if socket:
            try:
                await socket.send(json.dumps(message))
            except ConnectionClosed:
                pass

    def _receive(self, socket: ClientConnection, raw: str | bytes) -> None:
        message: Json = json.loads(raw)
        kind = message.get("type")
        if kind == "command":
            self._spawn(self._command(socket, message))
        elif kind == "action":
            self._spawn(self._act(socket, message))
        elif kind == "settings_changed":
            self._changed.set()
        elif kind == "error":
            log.error("PinePods didn't accept a message: %s %s", message.get("code"), message.get("detail"))

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def lock(self, device: Device) -> asyncio.Lock:
        """Held while a device does a command."""
        return self._locks.setdefault(device.id, asyncio.Lock())

    async def _command(self, socket: ClientConnection, message: Json) -> None:
        result: Json = {"type": "result", "cmd_id": message["cmd_id"], "ok": False, "reason": "refused"}
        device = self._devices.get(message["device_id"])
        try:
            if not device:
                raise Refused(reason="offline")
            async with asyncio.timeout(COMMAND_TIMEOUT), self.lock(device):
                await device.command(message["action"], message.get("args") or {})
            result = {"type": "result", "cmd_id": message["cmd_id"], "ok": True}
        except Refused as e:
            result["reason"] = e.reason
        except TimeoutError:
            result["reason"] = "offline"
        except Unreachable as e:
            log.warning("%s", e)
            result["reason"] = "cannot_reach_server"
        except (KeyError, TypeError, ValueError) as e:
            log.warning("Can't make sense of the command %r: %r", message["action"], e)
        except Exception:
            log.exception("The command %r failed", message["action"])
        await self._send(result, socket)

    async def _act(self, socket: ClientConnection, message: Json) -> None:
        name = message["action"]
        ok, text = False, None
        try:
            async with asyncio.timeout(ACTION_TIMEOUT):
                await self._ready.wait()
                if name not in self._actions:
                    raise Refused("This action isn't there any more")
                text = await self._actions[name][1](message["target"])
                ok = True
        except Refused as e:
            text = e.message
        except TimeoutError:
            text = "It took too long"
        except Unreachable as e:
            log.warning("%s", e)
            text = "The plugin can't reach PinePods"
        except Exception:
            log.exception("The action %r failed", name)
            text = "Something went wrong. The plugin's log says what"
        await self._send({"type": "result", "cmd_id": message["cmd_id"], "ok": ok, "message": text}, socket)


# ---- starting ----


def api_from_env() -> Api:
    """The server and token from PINEPODS_URL and PINEPODS_TOKEN or PINEPODS_TOKEN_FILE."""
    server = os.environ.get("PINEPODS_URL", "").strip()
    token = os.environ.get("PINEPODS_TOKEN", "").strip()
    file = os.environ.get("PINEPODS_TOKEN_FILE", "").strip()
    if not token and file:
        try:
            token = Path(file).read_text(encoding="utf-8").strip()
        except (OSError, ValueError) as e:
            sys.exit(f"Can't read PINEPODS_TOKEN_FILE: {type(e).__name__}")
    if not server or not token:
        sys.exit("Set PINEPODS_URL, and PINEPODS_TOKEN or PINEPODS_TOKEN_FILE")
    if not re.fullmatch(r"ppl_[0-9a-f]{64}", token):
        sys.exit("PINEPODS_TOKEN isn't a plugin token. Create one in PinePods under Settings > Plugins")
    try:
        return Api(server, token)
    except Stopped as e:
        sys.exit(str(e))


class _Formatter(logging.Formatter):
    """Keeps tokens and playback links out of the log, whoever puts them there."""

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        return re.sub(r"ppl_[0-9a-f]+|(?<=token=)[^\s&\"']+", "***", text)


def run(main: Coroutine[Any, Any, None]) -> None:
    """Run a plugin until it's stopped with Ctrl+C or by Docker."""
    handler = logging.StreamHandler()
    handler.setFormatter(_Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(level=level if level in ("DEBUG", "INFO", "WARNING", "ERROR") else "INFO", handlers=[handler])
    # At DEBUG it writes down the headers, and the token with them.
    logging.getLogger("websockets").setLevel(logging.INFO)
    try:
        asyncio.run(_until_stopped(main))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


async def _until_stopped(main: Coroutine[Any, Any, None]) -> None:
    task = asyncio.ensure_future(main)
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    except NotImplementedError:  # Windows
        pass
    try:
        await task
    except Stopped as e:
        log.error("%s", e)
        if sys.stdin and sys.stdin.isatty():
            sys.exit(1)
        # Ending here would have Docker start it again and again, and ask the server each time.
        log.error("Nothing more happens until the plugin is restarted")
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, asyncio.current_task().cancel)  # type: ignore[union-attr]
        await asyncio.Event().wait()
