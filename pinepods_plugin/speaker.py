"""A device that plays episodes by the user's rules.

`Speaker` does everything that's the same for every speaker: where to start, what to skip, saving
progress, the sleep timer, what plays next, new links when one expires, and going on after the
server was away. What makes the sound is a `Player`, which you write.
"""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .client import ApiError, Device, EpisodeRef, Json, Playback, Plugin, Refused, Unreachable

log = logging.getLogger("pinepods.speaker")

TICK = 0.25
REPORT_EVERY = 5.0
SAVE_EVERY = 15.0
#: How long to keep trying to go on while the server is away.
KEEP_TRYING = 600.0
#: Playing, but nothing comes out for this long: it lost the audio.
STUCK_AFTER = 60.0
#: An episode that ends this long before its end was cut off.
CUT_OFF = 10.0
MAX_PASSED_OVER = 5
MAX_WAITING = 1000


class CannotPlay(Exception):
    """A player couldn't start an address. `player_gone` when it couldn't start any."""

    def __init__(self, message: str, *, player_gone: bool = False):
        super().__init__(message)
        self.player_gone = player_gone


@dataclass
class PlayerState:
    """What a player is doing. The player keeps it up to date."""

    position: float = 0.0
    #: The length of what's playing, once it's known.
    duration: float | None = None
    #: Sound is coming out: false when paused and while it waits for data.
    playing: bool = False
    #: It played to the end.
    ended: bool = False
    #: It stopped because something went wrong.
    failed: bool = False


class Player(Protocol):
    """What makes the sound. Methods may raise `CannotPlay`."""

    @property
    def state(self) -> PlayerState: ...

    async def load(self, url: str, position: float, speed: float) -> None:
        """Play this address from `position`, instead of what's playing. Return when it plays.
        The address can be a secret: don't log it."""

    async def play(self) -> None: ...

    async def pause(self) -> None: ...

    async def stop(self) -> None: ...

    async def seek(self, position: float) -> None: ...

    async def set_speed(self, speed: float) -> None: ...

    async def set_volume(self, volume: float, muted: bool) -> None: ...


@dataclass
class _Now:
    """The episode on the speaker."""

    episode: EpisodeRef
    audio: Playback
    playlist_id: int | None
    anchor: EpisodeRef | None
    speed: float
    position: float
    duration: float
    paused: bool = False
    #: What it was playing from doesn't work any more: ask for it again before going on.
    stale: bool = False
    #: Where the audio was last cut off.
    cut_off_at: float | None = None
    #: It ended, and the next one is being looked for.
    ended: bool = False
    heard_at: float = field(default_factory=time.monotonic)
    #: When sound last came out, or was last not expected to.
    sounded_at: float = field(default_factory=time.monotonic)
    # Since the last time progress was saved, in seconds.
    listened: float = 0.0
    speed_saved: float = 0.0
    silence_skipped: float = 0.0
    ads_skipped: float = 0.0


@dataclass
class _Retry:
    """Going on once the server is back."""

    until: float
    at: float = 0.0
    wait: float = 2.0


def number(value: Any, low: float, high: float) -> float:
    """A number from an app's command, or `ValueError`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise ValueError("not a number")
    return min(max(float(value), low), high)


def timer_from(args: Json, now: float) -> Json | None:
    """The `sleep_timer` command's args, as it's reported."""
    mode = args["mode"]
    if mode == "off":
        return None
    if mode == "minutes":
        return {"mode": "minutes", "ends_at": int(now + number(args["minutes"], 1, 24 * 60 - 1) * 60)}
    if mode == "end_of_episode":
        return {"mode": "end_of_episode"}
    if mode == "episodes":
        left = int(number(args["episodes"], 1, 100))
        return {"mode": "episodes", "left": left} if left > 1 else {"mode": "end_of_episode"}
    raise ValueError("unknown sleep timer")


def ads_fit(audio: Playback, duration: float) -> bool:
    """Whether the ads are where the server thinks: other copies can have other ads."""
    expected = audio["ads_from_length"]
    return expected is None or (duration > 0 and abs(duration - expected) <= max(2.0, expected * 0.003))


class Speaker(Device):
    """Give it to `Plugin.add_device`. Needs the scopes devices, playback, progress and queue."""

    capabilities: Sequence[str] = (
        "play",
        "pause",
        "stop",
        "seek",
        "skip_forward",
        "skip_back",
        "set_speed",
        "play_episode",
        "next",
        "volume_set",
        "volume_mute",
        "sleep_timer",
    )

    def __init__(self, plugin: Plugin, player: Player, *, id: str = "speaker", name: str = "Speaker"):
        self.id = id
        self.name = name
        self.plugin = plugin
        self.api = plugin.api
        self.player = player
        #: Get all audio through PinePods, instead of public episodes from where they're hosted.
        self.via_server = False
        self.volume = 50.0
        self.muted = False
        self.timer: Json | None = None
        #: Progress that hasn't reached the server.
        self.waiting: list[Json] = []
        self._now: _Now | None = None
        self._retry: _Retry | None = None
        self._busy = plugin.lock(self)
        self._reported = 0.0
        self._saved = 0.0
        plugin.background(self._run)

    @property
    def playing(self) -> str | None:
        """The title of what's on, if anything."""
        return self._now.audio["title"] if self._now else None

    # ---- for the apps ----

    def report(self) -> Json:
        self._reported = time.monotonic()
        now = self._now
        report: Json = {"episode_id": 0, "volume_level": self.volume, "volume_muted": self.muted}
        if now:
            report |= {
                **now.episode,
                "position_sec": now.position,
                "playing": not now.paused and not now.ended,
                "speed": now.speed,
            }
            if now.duration:
                report["duration_sec"] = now.duration
        if self.timer and not (self.timer["mode"] == "minutes" and self.timer["ends_at"] <= time.time()):
            report["sleep_timer"] = self.timer
        return report

    async def _changed(self) -> None:
        await self.plugin.report(self)

    # ---- progress ----

    def _save(self, now: _Now, **extra: Any) -> None:
        """Note down how far the user is. `_flush` sends it."""
        self._saved = time.monotonic()
        update: Json = {**now.episode, "position": round(now.position, 1), "at": int(time.time() * 1000), **extra}
        if now.duration:
            update["duration"] = round(now.duration, 1)
        for key in ("listened", "speed_saved", "silence_skipped", "ads_skipped"):
            update[key] = round(getattr(now, key), 1)
            setattr(now, key, 0.0)
        last = self.waiting[-1] if self.waiting else None
        plain = not extra and last and not last.get("started") and not last.get("finished")
        if last and plain and all(last[k] == update[k] for k in ("episode_id", "is_youtube")):
            # Only the newest position matters, so a long time offline stays small.
            for key in ("listened", "speed_saved", "silence_skipped", "ads_skipped"):
                update[key] = round(update[key] + last[key], 1)
            self.waiting[-1] = update
        else:
            self.waiting.append(update)
            del self.waiting[:-MAX_WAITING]

    async def _flush(self) -> bool:
        """Send what's waiting. False if the server is away."""
        while self.waiting:
            batch = self.waiting[:100]
            try:
                await self.api.progress(batch)
            except Unreachable as e:
                log.warning("Saving progress has to wait: %s", e)
                return False
            except ApiError as e:
                if e.status in (401, 403):
                    return False
                if e.status == 404 and any(u.get("playlist_id") for u in batch):
                    # A playlist that was deleted meanwhile would cost the user the rest.
                    for update in batch:
                        update.pop("playlist_id", None)
                    continue
                log.warning("Progress wasn't accepted: %s", e)
            del self.waiting[: len(batch)]
        return True

    async def _save_now(self, **extra: Any) -> bool:
        if self._now:
            self._save(self._now, **extra)
        return await self._flush()

    # ---- starting ----

    def _address(self, audio: Playback) -> str:
        if audio["url"]:
            if urllib.parse.urlsplit(audio["url"]).scheme.lower() not in ("http", "https"):
                raise CannotPlay("not a web address")
            return audio["url"]
        if not (audio["path"] or "").startswith("/"):
            raise CannotPlay("no address")
        return f"{self.api.server}{audio['path']}"

    async def _load(self, episode: EpisodeRef, position: float | None) -> tuple[Playback, float]:
        """Ask for an episode and hand it to the player. Returns where it started, too."""
        audio = await self.api.playback(**episode, via_server=self.via_server)
        if position is None:
            position = audio["resume"]
        if audio["duration"] and position >= audio["duration"] - 2:
            position = audio["start_skip"]
        self._leave()
        try:
            await self.player.load(self._address(audio), position, audio["speed"])
        except CannotPlay as e:
            if e.player_gone or not audio["url"]:
                raise
            # The speaker can't get it there; perhaps the server can.
            log.info("Trying through the server: %s", e)
            audio = await self.api.playback(**episode, via_server=True)
            await self.player.load(self._address(audio), position, audio["speed"])
        return audio, position

    def _leave(self) -> None:
        """Another episode takes over: note where this one was left."""
        if self._now and not self._now.ended:
            self._hear(self._now)
            self._save(self._now)
        self._now = self._retry = None

    async def play_episode(
        self,
        episode: EpisodeRef,
        position: float | None = None,
        *,
        playlist_id: int | None = None,
        anchor: EpisodeRef | None = None,
        from_next: bool = False,
    ) -> None:
        """Play an episode. Raises `Refused`, and `Unreachable` when the server is away."""
        try:
            audio, position = await self._load(episode, position)
        except ApiError as e:
            raise Refused(e.message, reason=e.code) from None
        except CannotPlay as e:
            log.warning("Can't play episode %s: %s", episode["episode_id"], e)
            await self._changed()
            reason = "offline" if e.player_gone else "unplayable"
            raise Refused("The speaker can't play this", reason=reason) from None
        log.info("Playing %r of %r", audio["title"], audio["podcast"])
        self._now = _Now(
            episode=episode,
            audio=audio,
            playlist_id=playlist_id,
            anchor=anchor,
            speed=audio["speed"],
            position=position,
            duration=self.player.state.duration or audio["duration"],
        )
        await self._changed()
        started: Json = {"started": True, "from_next": from_next}
        if playlist_id is not None:
            started["playlist_id"] = playlist_id
        await self._save_now(**started)

    async def play_next(self, *, skip: bool) -> None:
        """Go on as the apps would. Raises `Refused` when nothing follows."""
        now = self._now
        if not now:
            raise Refused("Nothing is playing", reason="nothing_next")
        # Finished episodes leave the queue, so the server has to know first.
        if not await self._save_now() if skip and not now.ended else not await self._flush():
            raise Unreachable("Progress has to be saved before going on")
        current, playlist_id, anchor = now.episode, now.playlist_id, now.anchor
        passed_over: list[EpisodeRef] = []
        while len(passed_over) <= MAX_PASSED_OVER:
            try:
                following = await self.api.next(
                    current, playlist_id=playlist_id, skip=skip, anchor=anchor, passed_over=passed_over
                )
            except ApiError as e:
                if e.status == 404 and playlist_id is not None:
                    playlist_id = None
                    continue
                raise Refused(e.message, reason="nothing_next") from None
            if not following:
                break
            episode: EpisodeRef = {"episode_id": following["episode_id"], "is_youtube": following["is_youtube"]}
            playlist_id, anchor = following["playlist_id"], following["anchor"]
            try:
                await self.play_episode(episode, playlist_id=playlist_id, anchor=anchor, from_next=True)
                return
            except Refused as e:
                if e.reason == "offline":
                    raise
                log.info("Passing over episode %s: %s", episode["episode_id"], e.reason)
            passed_over.append(current)
            current = episode
        raise Refused("Nothing comes next", reason="nothing_next")

    async def stop(self) -> None:
        self._leave()
        self.timer = None
        try:
            await self.player.stop()
        except CannotPlay as e:
            log.warning("Stopping failed: %s", e)
        await self._changed()
        await self._flush()

    async def release(self) -> None:
        await self.stop()

    # ---- while it plays ----

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(TICK if self._now else 1.0)
            if not self._now and not self.waiting:
                continue
            async with self._busy:
                try:
                    await self._tick()
                except (Refused, CannotPlay, Unreachable) as e:
                    log.warning("%s", e)
                except Exception:
                    log.exception("Something went wrong while playing")

    async def _tick(self) -> None:
        clock = time.monotonic()
        now = self._now
        if now and self._retry:
            await self._try_again(self._retry, now)
        elif now and not now.ended:
            self._hear(now)
            await self._follow(now)
        now = self._now
        if now and clock - self._reported >= REPORT_EVERY:
            await self._changed()
        if clock - self._saved >= SAVE_EVERY:
            self._saved = clock
            if now and now.listened:
                self._save(now)
            await self._flush()

    def _hear(self, now: _Now) -> None:
        """Take over what the player says."""
        state, clock = self.player.state, time.monotonic()
        if state.playing and not now.paused:
            # Not the time the computer was asleep.
            passed = min(clock - now.heard_at, 5.0)
            now.listened += passed
            now.speed_saved += passed * (now.speed - 1)
        if state.playing or now.paused:
            now.sounded_at = clock
        now.heard_at = clock
        if not state.failed and not now.stale:
            now.position = state.position
        if state.duration:
            now.duration = state.duration

    async def _follow(self, now: _Now) -> None:
        state = self.player.state
        stuck = not state.ended and time.monotonic() - now.sounded_at > STUCK_AFTER
        if state.failed or stuck:
            return await self._cut_off(now)
        # Some players don't know the length.
        ended = state.ended or (state.duration is None and 0 < now.duration <= now.position)
        if ended:
            early = now.duration > 0 and now.position < now.duration - CUT_OFF
            again = now.cut_off_at is not None and abs(now.position - now.cut_off_at) < CUT_OFF
            # Ending twice at the same place means the length was wrong.
            return await (self._cut_off(now) if early and not again else self._ended(now))
        if now.paused:
            return
        if self.timer and self.timer["mode"] == "minutes" and time.time() >= self.timer["ends_at"]:
            log.info("The sleep timer ran out")
            self.timer = None
            return await self._pause(now)
        end_skip = now.audio["end_skip"]
        if now.duration and end_skip and now.position >= now.duration - end_skip:
            return await self._ended(now)
        await self._skip(now)

    async def _skip(self, now: _Now) -> None:
        for part in now.audio["skips"]:
            if not part["start"] <= now.position < part["end"] - 1:
                continue
            if part["ad"] and not ads_fit(now.audio, now.duration):
                continue
            if now.duration and part["end"] >= now.duration - 1:
                return await self._ended(now)
            log.info("Skipping %s", "an ad" if part["ad"] else "a part")
            saved = part["end"] - now.position
            await self.player.seek(part["end"])
            if part["ad"]:
                now.ads_skipped += saved
            else:
                now.silence_skipped += saved
            now.position = part["end"]
            return await self._changed()

    async def _ended(self, now: _Now) -> None:
        now.position = now.duration or now.position
        now.ended = True
        self._save(now, finished=True)
        if self.timer and self.timer["mode"] == "end_of_episode":
            return await self.stop()
        if self.timer and self.timer["mode"] == "episodes":
            left = self.timer["left"] - 1
            self.timer = {"mode": "episodes", "left": left} if left > 1 else {"mode": "end_of_episode"}
        await self.player.pause()
        self._retry = _Retry(until=time.monotonic() + KEEP_TRYING)
        await self._try_again(self._retry, now)

    async def _cut_off(self, now: _Now) -> None:
        """The audio stopped coming: the link expired, or the server or the player went away."""
        now.stale = True
        if now.paused:
            return
        log.warning("The audio stopped at %.0f seconds", now.position)
        now.cut_off_at = now.position
        self._save(now)
        self._retry = _Retry(until=time.monotonic() + KEEP_TRYING)
        await self._try_again(self._retry, now)

    async def _try_again(self, retry: _Retry, now: _Now) -> None:
        """Play the next episode, or this one with a new link, once that's possible."""
        if time.monotonic() < retry.at:
            return
        try:
            if now.ended:
                await self.play_next(skip=False)
            else:
                await self._reload(now)
            self._retry = None
            return
        except Unreachable as e:
            problem = str(e)
        except Refused as e:
            if e.reason != "offline":
                log.info("Stopping: %s", e)
                return await self.stop()
            problem = str(e)
        if time.monotonic() >= retry.until:
            log.warning("Giving up: %s", problem)
            return await self.stop()
        log.warning("%s. Trying again in %.0f seconds", problem, retry.wait)
        self._now, self._retry = now, retry
        retry.at, retry.wait = time.monotonic() + retry.wait, min(retry.wait * 2, 30.0)

    async def _reload(self, now: _Now) -> None:
        """Go on where it was, with a new link."""
        position, speed = now.position, now.speed
        try:
            now.audio = await self.api.playback(**now.episode, via_server=self.via_server)
            await self.player.load(self._address(now.audio), position, speed)
        except ApiError as e:
            raise Refused(e.message, reason=e.code) from None
        except CannotPlay as e:
            raise Refused(str(e), reason="offline") from None
        now.stale = False
        now.heard_at = now.sounded_at = time.monotonic()
        self._retry = None
        log.info("Going on at %.0f seconds", position)

    # ---- from the user ----

    async def _pause(self, now: _Now) -> None:
        self._hear(now)
        if self._retry:
            # Playing again asks for a new link.
            self._retry = None
        else:
            await self.player.pause()
        now.paused = True
        await self._changed()
        await self._save_now()

    async def _play(self, now: _Now) -> None:
        expires = now.audio["expires_at"]
        if self.player.state.failed or (expires and time.time() > expires - 60):
            now.stale = True
        if self.timer and self.timer["mode"] == "minutes" and time.time() >= self.timer["ends_at"]:
            self.timer = None
        if now.stale:
            await self._reload(now)
        else:
            await self.player.play()
        now.paused = False
        now.heard_at = now.sounded_at = time.monotonic()
        await self._changed()

    async def _seek(self, now: _Now, position: float) -> None:
        self._hear(now)
        position = max(0.0, position)
        if now.duration:
            position = min(position, max(0.0, now.duration - 1))
        if not now.stale:
            await self.player.seek(position)
        now.position = position
        await self._changed()
        await self._save_now()

    async def command(self, action: str, args: Json) -> None:
        try:
            await self._command(action, args)
        except CannotPlay as e:
            log.warning("%s: %s", action, e)
            raise Refused(reason="offline" if e.player_gone else "refused") from None

    async def _command(self, action: str, args: Json) -> None:
        if action == "play_episode":
            position = args.get("position_sec")
            playlist = args.get("playlist_id")
            return await self.play_episode(
                {"episode_id": int(args["episode_id"]), "is_youtube": bool(args.get("is_youtube"))},
                None if position is None else number(position, 0, 1e7),
                playlist_id=None if playlist is None else int(playlist),
            )
        if action == "volume_set":
            volume = number(args["volume_level"], 0, 100)
            await self.player.set_volume(volume, self.muted)
            self.volume = volume
            return await self._changed()
        if action == "volume_mute":
            muted = bool(args["muted"])
            await self.player.set_volume(self.volume, muted)
            self.muted = muted
            return await self._changed()
        now = self._now
        if not now:
            raise Refused()
        if action == "stop":
            return await self.stop()
        if action == "next":
            return await self.play_next(skip=True)
        if action == "sleep_timer":
            self.timer = timer_from(args, time.time())
            return await self._changed()
        if now.ended:
            # Between two episodes there's nothing to pause or seek in.
            raise Refused()
        if action == "play":
            await self._play(now)
        elif action == "pause":
            await self._pause(now)
        elif action == "seek":
            await self._seek(now, number(args["position_sec"], 0, 1e7))
        elif action == "skip_forward":
            await self._seek(now, now.position + number(args.get("seconds", 30), 0, 1e5))
        elif action == "skip_back":
            await self._seek(now, now.position - number(args.get("seconds", 15), 0, 1e5))
        elif action == "set_speed":
            self._hear(now)
            speed = number(args["speed"], 0.5, 3.0)
            await self.player.set_speed(speed)
            now.speed = speed
            await self._changed()
        else:
            raise Refused()
