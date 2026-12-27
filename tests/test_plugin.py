"""What the plugin's own code does. Replace these with yours."""

from pinepods_plugin import Api, Plugin
from pinepods_plugin.testing import PluginTestCase, until
from plugin import create

EPISODE = {"kind": "episode", "episode_id": 1, "is_youtube": False, "title": "The first one", "podcast": "A podcast"}


class PluginTest(PluginTestCase):
    settings = {"name": "Robin", "password": "secret"}

    def create(self, api: Api) -> Plugin:
        return create(api)

    async def test_it_greets(self) -> None:
        result = await self.server.action("hello", EPISODE)
        self.assertTrue(result["ok"])
        self.assertEqual(result["message"], "Hello Robin, this is The first one")

    async def test_the_status_follows_the_settings(self) -> None:
        await until(lambda: self.server.statuses)
        self.assertEqual(self.server.statuses[-1], {"state": "ok", "text": "Ready to greet Robin"})
        await self.server.change_settings(name=None)
        await until(lambda: self.server.statuses[-1]["state"] == "warning")
        self.assertFalse((await self.server.action("hello", EPISODE))["ok"])

    async def test_the_password_can_be_tested(self) -> None:
        self.assertTrue((await self.server.action("test", {"kind": "settings"}))["ok"])
        await self.server.change_settings(password=None)
        await until(lambda: not self.plugin.settings["password"])
        self.assertFalse((await self.server.action("test", {"kind": "settings"}))["ok"])

    async def test_the_speaker_has_the_name_from_the_settings(self) -> None:
        await self.server.change_settings(speaker_name="Kitchen")
        await until(lambda: [m for m in self.server.messages if m.get("name") == "Kitchen"])
