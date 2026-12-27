"""An example PinePods plugin. Make it yours: change what's here, delete what you don't need."""

from fake_player import FakePlayer
from pinepods_plugin import Api, Json, Plugin, Refused, run
from pinepods_plugin.speaker import Speaker

DESCRIPTION = "An example that greets you, and brings a speaker that makes no sound."

# The form in PinePods, under Settings > Plugins. Types: text, secret, number, toggle, select.
SETTINGS: list[Json] = [
    {"key": "name", "type": "text", "label": "Your name", "help": "Who to greet.", "required": True},
    {"key": "password", "type": "secret", "label": "Password", "help": "Any text will do."},
    {"key": "speaker_name", "type": "text", "label": "Speaker name", "default": "Pretend speaker"},
]

# What people have to tick when they create the plugin. Ask only for what you need: without the
# speaker, "interface" is enough.
SCOPES = ["interface", "devices", "playback", "progress", "queue"]


def create(api: Api | None = None) -> Plugin:
    plugin = Plugin(description=DESCRIPTION, settings=SETTINGS, scopes=SCOPES, api=api)
    speaker = Speaker(plugin, FakePlayer())

    @plugin.on_settings
    async def settings_changed(settings: Json) -> None:
        """Runs when the plugin connects, and when the user saves the form."""
        if settings["name"]:
            await plugin.set_status("ok", f"Ready to greet {settings['name']}")
        else:
            await plugin.set_status("warning", "Enter your name to finish setting up")
        speaker.name = settings["speaker_name"] or "Pretend speaker"
        await plugin.add_device(speaker)

    @plugin.action("hello", "Say hello", icon="bell", places=["episode"])
    async def hello(target: Json) -> str:
        """In the menu of every episode. What it returns is shown to the user."""
        if not plugin.settings["name"]:
            raise Refused("Enter your name in the plugin's settings first")
        return f"Hello {plugin.settings['name']}, this is {target['title'] or 'an episode'}"

    @plugin.action("test", "Test the password", icon="check", places=["settings"])
    async def test(target: Json) -> str:
        """A button on the plugin's own page."""
        if not plugin.settings["password"]:
            raise Refused("There's no password yet")
        return "The password is set"

    return plugin


if __name__ == "__main__":
    run(create().run())
