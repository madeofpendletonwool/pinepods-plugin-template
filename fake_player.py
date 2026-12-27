"""A pretend speaker, to see how a device works. It makes no sound: it only counts seconds.

Not making a speaker? Delete this file, tests/test_speaker.py, pinepods_plugin/speaker.py and the
lines about it in plugin.py. Making one? Put what plays an address on your hardware here.
"""

import time

from pinepods_plugin.speaker import PlayerState


class FakePlayer:
    """What `Speaker` needs of a player: see `Player` in pinepods_plugin/speaker.py."""

    def __init__(self) -> None:
        self._state = PlayerState()
        self._speed = 1.0
        self._counted_at = time.monotonic()

    @property
    def state(self) -> PlayerState:
        self._count()
        return self._state

    def _count(self) -> None:
        now = time.monotonic()
        if self._state.playing:
            self._state.position += (now - self._counted_at) * self._speed
        self._counted_at = now

    async def load(self, url: str, position: float, speed: float) -> None:
        # Hand `url` to your speaker here. It can be a secret, so don't log it.
        self._state = PlayerState(position=position, playing=True)
        self._speed = speed
        self._counted_at = time.monotonic()

    async def play(self) -> None:
        self._count()
        self._state.playing = True

    async def pause(self) -> None:
        self._count()
        self._state.playing = False

    async def stop(self) -> None:
        self._state = PlayerState()

    async def seek(self, position: float) -> None:
        self._count()
        self._state.position = position

    async def set_speed(self, speed: float) -> None:
        self._count()
        self._speed = speed

    async def set_volume(self, volume: float, muted: bool) -> None:
        pass
