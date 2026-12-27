"""The connection: pinepods_plugin/client.py."""

import asyncio
import logging
import os
import tempfile
import unittest
from unittest import mock

from pinepods_plugin import Api, ApiError, Json, Plugin, Refused, Secret, Stopped, Unreachable, client
from pinepods_plugin.testing import TOKEN, FakePinePods, PluginTestCase, until


class ConnectionTest(PluginTestCase):
    def create(self, api: Api) -> Plugin:
        plugin = Plugin(settings=[{"key": "key", "type": "secret", "label": "Key"}], api=api)

        @plugin.action("wait", "Wait", places=["settings"])
        async def wait(target: Json) -> None:
            await asyncio.sleep(60)

        @plugin.action("fail", "Fail", places=["settings"])
        async def fail(target: Json) -> None:
            raise Refused("No milk today")

        @plugin.action("crash", "Crash", places=["settings"])
        async def crash(target: Json) -> None:
            raise RuntimeError("password=hunter2")

        return plugin

    async def asyncSetUp(self) -> None:
        self.enterContext(mock.patch("random.uniform", return_value=0.05))
        await super().asyncSetUp()

    async def test_it_comes_back_after_the_server_restarted(self) -> None:
        await self.server.stop()
        await until(lambda: not self.plugin.connected)
        await self.server.start()
        await until(lambda: self.plugin.connected)
        self.assertEqual(self.server.connections, 2)

    async def test_it_stops_when_the_token_is_revoked(self) -> None:
        self.server.fail = 401
        await self.server.close_socket(4001)
        with self.assertRaisesRegex(Stopped, "revoked"):
            await asyncio.wait_for(self.running, 5)

    async def test_it_waits_long_while_plugins_are_off(self) -> None:
        with mock.patch.object(client, "LONG_WAIT", 0.2):
            self.server.fail = 403
            await self.server.close_socket(4001)
            await until(lambda: not self.plugin.connected)
            asked = len(self.server.requests)
            await until(lambda: len(self.server.requests) >= asked + 3)
            self.assertFalse(self.running.done())
            self.server.fail = None
            await until(lambda: self.plugin.connected)

    async def test_it_does_not_fight_a_newer_connection(self) -> None:
        await self.server.close_socket(4000)
        with self.assertRaisesRegex(Stopped, "Another program"):
            await asyncio.wait_for(self.running, 5)
        self.assertEqual(self.server.connections, 1)

    async def test_actions_that_go_wrong_are_answered(self) -> None:
        self.assertEqual((await self.server.action("fail", {"kind": "settings"}))["message"], "No milk today")
        with self.assertLogs("pinepods", "ERROR"):
            result = await self.server.action("crash", {"kind": "settings"})
        self.assertFalse(result["ok"])
        self.assertNotIn("hunter2", result["message"])
        with mock.patch.object(client, "ACTION_TIMEOUT", 0.1):
            self.assertEqual((await self.server.action("wait", {"kind": "settings"}))["message"], "It took too long")
        self.assertFalse((await self.server.action("unknown", {"kind": "settings"}))["ok"])

    async def test_a_slow_action_does_not_hold_up_the_socket(self) -> None:
        slow = asyncio.create_task(self.server.action("wait", {"kind": "settings"}))
        await asyncio.sleep(0.05)
        self.assertEqual((await self.server.action("fail", {"kind": "settings"}))["message"], "No milk today")
        slow.cancel()

    async def test_secrets_hide_in_the_log(self) -> None:
        await self.server.change_settings(key="hunter2")
        await until(lambda: self.plugin.settings["key"])
        self.assertEqual(self.plugin.settings["key"], "hunter2")
        self.assertNotIn("hunter2", f"{self.plugin.settings}")


class ChangingOptionsTest(PluginTestCase):
    settings = {"room": "b"}

    def prepare(self) -> None:
        # What it described the last time.
        self.server.interface = {"settings": [{"key": "room", "type": "text"}]}

    def create(self, api: Api) -> Plugin:
        plugin = Plugin(api=api)

        @plugin.before_describing
        async def offer_rooms() -> None:
            chosen = (await plugin.stored_settings())["room"]
            options = [{"value": value, "label": value.upper()} for value in ("a", chosen)]
            plugin.setting_fields = [{"key": "room", "type": "select", "label": "Room", "options": options}]

        return plugin

    async def test_a_chosen_option_can_be_kept(self) -> None:
        self.assertEqual(self.plugin.settings["room"], "b")
        self.assertEqual(len(self.server.interface["settings"][0]["options"]), 2)
        self.server.interface["settings"][0]["options"].pop()
        self.assertIsNone((await self.plugin.stored_settings())["room"])


class ScopeTest(PluginTestCase):
    def prepare(self) -> None:
        self.server.scopes = ["interface"]

    def create(self, api: Api) -> Plugin:
        return Plugin(scopes=["interface", "queue"], api=api)

    async def test_a_missing_scope_is_named(self) -> None:
        with self.assertRaisesRegex(Stopped, "queue"):
            await self.running
        self.assertEqual(self.server.connections, 0)


class ApiTest(unittest.IsolatedAsyncioTestCase):
    async def test_errors(self) -> None:
        async with FakePinePods() as server:
            api = server.api()
            with self.assertRaises(ApiError) as caught:
                await api.playback(1)
            self.assertEqual((caught.exception.status, caught.exception.code), (404, "not_found"))
            server.fail = 503
            with self.assertRaises(Unreachable):
                await api.me()
            # A redirect could lead the token to someone else.
            server.fail = 302
            with self.assertRaisesRegex(Unreachable, "Use that address"):
                await api.me()
            server.fail = 500
            with self.assertRaises(Unreachable) as lost:
                await api.me()
            self.assertTrue(lost.exception.arrived)
        with self.assertRaises(Unreachable) as lost:
            await api.me()
        self.assertFalse(lost.exception.arrived)


class EnvironmentTest(unittest.TestCase):
    def api(self, **env: str) -> Api:
        with mock.patch.dict(os.environ, env, clear=True):
            return client.api_from_env()

    def test_the_token_can_be_in_a_file(self) -> None:
        with tempfile.NamedTemporaryFile("w") as file:
            file.write(TOKEN + "\n")
            file.flush()
            api = self.api(PINEPODS_URL="http://localhost:8040/", PINEPODS_TOKEN_FILE=file.name)
        self.assertEqual(api.server, "http://localhost:8040")
        self.assertEqual(api.headers["Authorization"], f"Bearer {TOKEN}")

    def test_mistakes_are_explained_without_repeating_the_token(self) -> None:
        for env, message in (
            ({}, "Set PINEPODS_URL"),
            ({"PINEPODS_URL": "http://localhost", "PINEPODS_TOKEN": "an-api-key"}, "isn't a plugin token"),
            ({"PINEPODS_URL": "localhost", "PINEPODS_TOKEN": TOKEN}, "http://"),
            ({"PINEPODS_URL": "http://localhost", "PINEPODS_TOKEN_FILE": "/nowhere"}, "Can't read"),
        ):
            with self.subTest(message), self.assertRaisesRegex(SystemExit, message) as caught:
                self.api(**env)
            self.assertNotIn("an-api-key", str(caught.exception))

    def test_the_log_has_no_tokens(self) -> None:
        text = f"{TOKEN} http://localhost/api/plugin/v1/media/1-2.mp3?token=abc123 done"
        record = logging.LogRecord("x", logging.INFO, "", 0, text, None, None)
        logged = client._Formatter("%(message)s").format(record)
        self.assertEqual(logged, "*** http://localhost/api/plugin/v1/media/1-2.mp3?token=*** done")

    def test_a_secret_is_still_a_text(self) -> None:
        self.assertEqual("Bearer " + Secret("x"), "Bearer x")
