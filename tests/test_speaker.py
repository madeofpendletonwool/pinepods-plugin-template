"""Playing by the user's rules: pinepods_plugin/speaker.py, with a player that makes no sound."""

import time
import unittest
from typing import Any
from unittest import mock

from fake_player import FakePlayer
from pinepods_plugin import Api, Json, Plugin, Unreachable, speaker
from pinepods_plugin.speaker import CannotPlay, Speaker
from pinepods_plugin.testing import PluginTestCase, playback, until


class Player(FakePlayer):
    def __init__(self) -> None:
        super().__init__()
        self.loaded: list[tuple[str, float]] = []
        self.broken: set[str] = set()

    async def load(self, url: str, position: float, speed: float) -> None:
        self.loaded.append((url, position))
        if url in self.broken:
            raise CannotPlay("broken")
        await super().load(url, position, speed)


class SpeakerTest(PluginTestCase):
    def prepare(self) -> None:
        self.player = Player()
        self.server.playbacks = {n: playback(n) for n in range(1, 10)}
        self.enterContext(mock.patch.object(speaker, "TICK", 0.02))

    def create(self, api: Api) -> Plugin:
        plugin = Plugin(scopes=["devices", "playback", "progress", "queue", "interface"], api=api)
        self.speaker = Speaker(plugin, self.player)

        @plugin.on_settings
        async def add(_: Json) -> None:
            await plugin.add_device(self.speaker)

        return plugin

    async def do(self, action: str, **args: Any) -> str:
        result = await self.server.command("speaker", action, **args)
        return "ok" if result["ok"] else result["reason"]

    def report(self) -> Json:
        return self.server.reports()[-1]

    def finished(self) -> list[int]:
        return [u["episode_id"] for u in self.server.progress if u.get("finished")]

    async def test_playing_an_episode(self) -> None:
        self.server.playbacks[1] = playback(1, resume=812.0, speed=1.5)
        self.assertEqual(await self.do("play_episode", episode_id=1, is_youtube=False), "ok")
        self.assertEqual(self.player.loaded, [("https://example.com/1.mp3", 812.0)])
        report = self.report()
        self.assertEqual((report["episode_id"], report["playing"], report["speed"]), (1, True, 1.5))
        start = self.server.progress[0]
        self.assertTrue(start["started"])
        self.assertFalse(start["from_next"])
        self.assertAlmostEqual(start["position"], 812.0, delta=1)

        self.assertEqual(await self.do("pause"), "ok")
        self.assertFalse(self.report()["playing"])
        self.assertEqual(await self.do("skip_forward"), "ok")
        self.assertAlmostEqual(self.report()["position_sec"], 842, delta=1)
        self.assertEqual(await self.do("volume_set", volume_level=150), "ok")
        self.assertEqual(self.report()["volume_level"], 100)
        self.assertEqual(await self.do("stop"), "ok")
        self.assertEqual(self.report()["episode_id"], 0)
        self.assertAlmostEqual(self.server.progress[-1]["position"], 842, delta=1)

    async def test_the_app_can_choose_the_position(self) -> None:
        await self.do("play_episode", episode_id=1, position_sec=5)
        self.assertEqual(self.player.loaded[0][1], 5)

    async def test_a_link_through_the_server(self) -> None:
        self.server.playbacks[1] = playback(1, url=None, path="/api/plugin/v1/media/1-1.mp3?token=x")
        await self.do("play_episode", episode_id=1)
        self.assertEqual(self.player.loaded[0][0], f"{self.plugin.api.server}/api/plugin/v1/media/1-1.mp3?token=x")

    async def test_only_web_addresses_reach_the_player(self) -> None:
        self.server.playbacks[1] = playback(1, url="file:///etc/passwd")
        self.assertEqual(await self.do("play_episode", episode_id=1), "unplayable")
        self.assertEqual(self.player.loaded, [])

    async def test_nonsense_from_an_app_is_refused(self) -> None:
        self.assertEqual(await self.do("play_episode"), "refused")
        self.assertEqual(await self.do("pause"), "refused")
        await self.do("play_episode", episode_id=1)
        for action, args in (
            ("seek", {"position_sec": "x"}),
            ("set_speed", {}),
            ("sleep_timer", {"mode": "x"}),
            ("?", {}),
        ):
            self.assertEqual(await self.do(action, **args), "refused")
        self.assertEqual(await self.do("play_episode", episode_id=77), "not_found")
        self.assertEqual(self.report()["episode_id"], 1, "the other one still plays")

    async def test_parts_are_skipped_but_ads_only_in_the_same_copy(self) -> None:
        skips = [{"start": 10.0, "end": 20.0, "ad": False}, {"start": 30.0, "end": 60.0, "ad": True}]
        self.server.playbacks[1] = playback(1, skips=skips, ads_from_length=1801.0)
        await self.do("play_episode", episode_id=1, position_sec=12)
        await until(lambda: self.report()["position_sec"] >= 20)
        await self.do("seek", position_sec=31)
        await until(lambda: self.report()["position_sec"] >= 60)
        await self.do("pause")
        self.assertGreater(sum(u["ads_skipped"] for u in self.server.progress), 25)

        self.server.playbacks[2] = playback(2, skips=skips, ads_from_length=1900.0)
        await self.do("play_episode", episode_id=2, position_sec=31)
        await self.do("pause")
        self.assertLess(self.report()["position_sec"], 35)

    async def test_what_follows_an_episode(self) -> None:
        anchor = {"episode_id": 1, "is_youtube": False}
        self.server.playbacks[1] = playback(1, end_skip=60.0)
        self.server.following = [
            {"episode_id": 2, "is_youtube": False, "playlist_id": 7, "source": "playlist", "anchor": anchor},
        ]
        await self.do("play_episode", episode_id=1, position_sec=1750, playlist_id=7)
        self.assertEqual(self.server.progress[0]["playlist_id"], 7)
        await until(lambda: self.report()["episode_id"] == 2)
        self.assertEqual(self.finished(), [1])
        asked = [body for _, path, body in self.server.requests if path == "/next"]
        self.assertEqual((asked[0]["episode_id"], asked[0]["playlist_id"], asked[0]["skip"]), (1, 7, False))
        # The finished one left the queue before that.
        paths = [(path, bool(body.get("updates", [{}])[0].get("finished"))) for _, path, body in self.server.requests]
        self.assertLess(paths.index(("/progress", True)), paths.index(("/next", False)))
        # The apps hear about it first, then the server saves it.
        start = await until(
            lambda: [u for u in self.server.progress if u.get("started") and u["episode_id"] == 2],
        )
        self.assertTrue(start[0]["from_next"])

        # And what follows that one goes on from the same place.
        self.assertEqual(await self.do("next"), "nothing_next")
        asked = [body for _, path, body in self.server.requests if path == "/next"]
        self.assertEqual((asked[-1]["playlist_id"], asked[-1]["anchor"], asked[-1]["skip"]), (7, anchor, True))
        self.assertEqual(self.report()["episode_id"], 2, "it plays on")

    async def test_what_cannot_be_played_is_passed_over(self) -> None:
        def answer(n: int) -> Json:
            return {"episode_id": n, "is_youtube": False, "playlist_id": None, "source": "queue", "anchor": None}

        self.server.playbacks[2] = 409
        self.player.broken = {"https://example.com/3.mp3"}
        self.server.following = [answer(2), answer(3), answer(4)]
        await self.do("play_episode", episode_id=1)
        self.assertEqual(await self.do("next"), "ok")
        self.assertEqual(self.report()["episode_id"], 4)
        asked = [body for _, path, body in self.server.requests if path == "/next"]
        self.assertEqual([a["episode_id"] for a in asked], [1, 2, 3])
        self.assertEqual([e["episode_id"] for e in asked[-1]["passed_over"]], [1, 2])
        self.assertEqual(self.finished(), [])

    async def test_sleep_timers(self) -> None:
        await self.do("play_episode", episode_id=1)
        await self.do("sleep_timer", mode="episodes", episodes=1)
        self.assertEqual(self.report()["sleep_timer"], {"mode": "end_of_episode"})
        await self.do("seek", position_sec=1799)
        await until(self.finished)
        await until(lambda: self.report()["episode_id"] == 0)
        self.assertNotIn("/next", [path for _, path, _ in self.server.requests])

        await self.do("play_episode", episode_id=2)
        await self.do("sleep_timer", mode="minutes", minutes=5)
        self.assertAlmostEqual(self.report()["sleep_timer"]["ends_at"], time.time() + 300, delta=20)
        assert self.speaker.timer
        self.speaker.timer["ends_at"] = 1
        await until(lambda: not self.report()["playing"])

    async def test_a_new_link_when_the_audio_is_cut_off(self) -> None:
        await self.do("play_episode", episode_id=1, position_sec=100)
        self.server.playbacks[1] = playback(1, url="https://example.com/new.mp3")
        self.player._state.failed = True
        await until(lambda: len(self.player.loaded) == 2)
        url, position = self.player.loaded[1]
        self.assertEqual(url, "https://example.com/new.mp3")
        self.assertAlmostEqual(position, 100, delta=10)

        # While paused it waits until the user goes on.
        await self.do("pause")
        self.player._state.failed = True
        await self.do("seek", position_sec=300)
        self.assertEqual(len(self.player.loaded), 2)
        self.assertEqual(await self.do("play"), "ok")
        self.assertEqual(self.player.loaded[2][1], 300)

    async def test_an_expired_link_is_replaced_after_a_pause(self) -> None:
        self.server.playbacks[1] = playback(1, expires_at=int(time.time()) + 30)
        await self.do("play_episode", episode_id=1)
        await self.do("pause")
        await self.do("play")
        self.assertEqual(len(self.player.loaded), 2)

    async def test_a_wrong_length_is_not_a_cut_off(self) -> None:
        await self.do("play_episode", episode_id=1, position_sec=100)
        with mock.patch.object(self.player, "load", self.load_ended):
            self.player._state.playing, self.player._state.ended = False, True
            await until(self.finished)
        self.assertEqual(self.finished(), [1])

    async def load_ended(self, url: str, position: float, speed: float) -> None:
        self.player._state = speaker.PlayerState(position=position, ended=True)

    async def test_progress_waits_for_the_server(self) -> None:
        await self.do("play_episode", episode_id=1)
        self.server.fail = 503
        self.server.progress.clear()
        await self.do("seek", position_sec=1799)
        await until(lambda: self.speaker.waiting and self.speaker.waiting[-1].get("finished"))
        self.assertEqual(self.finished(), [])
        self.server.following = [
            {"episode_id": 2, "is_youtube": False, "playlist_id": None, "source": "queue", "anchor": None}
        ]
        self.server.fail = None
        await until(lambda: self.report()["episode_id"] == 2)
        self.assertEqual(self.finished(), [1])
        await until(lambda: self.server.progress[-1]["episode_id"] == 2 and not self.speaker.waiting)

    async def test_listening_counts_once(self) -> None:
        def heard() -> bool:
            return self.speaker._now is not None and self.speaker._now.listened > 0.1

        await self.do("play_episode", episode_id=1)
        await until(heard)
        with mock.patch.object(self.plugin.api, "progress", side_effect=Unreachable("no connection")):
            await self.do("pause")
        self.assertGreater(self.speaker.waiting[-1]["listened"], 0, "it never arrived")
        # This time it may have been saved, although the answer says otherwise.
        self.server.fail = 502
        await self.do("seek", position_sec=300)
        self.assertEqual(self.speaker.waiting[-1]["listened"], 0)
        self.assertEqual(self.speaker.waiting[-1]["position"], 300)


class AdsTest(unittest.TestCase):
    def test_ads_fit_only_a_copy_as_long(self) -> None:
        for length, duration, fits in (
            (None, 5, True),
            (3600, 3610, True),
            (3600, 3612, False),
            (100, 102.5, False),
            (100, 0, False),
        ):
            audio: Any = playback(1, ads_from_length=length)
            self.assertEqual(speaker.ads_fit(audio, duration), fits, (length, duration))
