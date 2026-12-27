<p align="center">
  <img src="store/icon.png" alt="" width="112" height="112">
</p>

<h1 align="center">PinePods plugin template</h1>

<p align="center">A small plugin for <a href="https://www.pinepods.online">PinePods</a> that works, to turn into your own.</p>

<p align="center">
  <a href="https://github.com/madeofpendletonwool/pinepods-plugin-template/actions/workflows/tests.yml"><img src="https://github.com/madeofpendletonwool/pinepods-plugin-template/actions/workflows/tests.yml/badge.svg?branch=main" alt="Tests"></a>
  <a href="https://www.pinepods.online"><img src="https://img.shields.io/badge/PinePods-0.9.4%2B-449167" alt="PinePods: 0.9.4+"></a>
  <a href="https://www.python.org"><img src="https://img.shields.io/badge/Python-3.11%2B-3776ab?logo=python&logoColor=white" alt="Python: 3.11+"></a>
  <a href="https://github.com/madeofpendletonwool/pinepods-plugin-template/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-GPLv3-6fba8e" alt="License: GPLv3"></a>
</p>

<p align="center">
  <a href="https://www.pinepods.online/docs/plugins">Plugin docs</a> ·
  <a href="https://www.pinepods.online/plugins">Plugin store</a> ·
  <a href="https://www.pinepods.online/plugins/submit">Add your plugin</a> ·
  <a href="https://github.com/madeofpendletonwool/pinepods-plugins">Real plugins</a>
</p>

A plugin is a program that runs next to PinePods, usually in a container, and uses it for one person. It can:

- show a **form with settings** and a **status line** in the PinePods apps;
- add **actions** to the menus of episodes and podcasts, and to its own page;
- bring **speakers** that people can play on.

It describes these things and the apps draw them, so there's no web page to write. This one does all of
them, in Python. You can use [any language](https://www.pinepods.online/docs/plugins): it's HTTP and a WebSocket.

**On this page:** [Run it](#1-run-it) · [Make it yours](#2-make-it-yours) · [Check it](#3-check-it) ·
[Publish it](#4-publish-it) · [List it in the store](#5-list-it-in-the-store) · [When it doesn't work](#when-it-doesnt-work)

## 1. Run it

Choose **Use this template** on GitHub, clone your new repository, and create a plugin in PinePods:

1. An admin turns on **Settings > Server > Plugin access > Allow plugins**.
2. Under **Settings > Plugins**, choose **Create plugin** and tick everything. Copy the token.

Then start it, with Python 3.11 or newer:

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt

export PINEPODS_URL=http://localhost:8040
export PINEPODS_TOKEN=ppl_...
python plugin.py
```

or with Docker: copy `.env.example` to `.env`, fill it in, and run `docker compose up --build`. A container
can't reach PinePods at `localhost`; use the computer's own address.

It says `Connected`, and in PinePods the plugin now has a settings page, episodes have **Say hello** in their
menu, and there's a **Pretend speaker** among your devices.

## 2. Make it yours

Everything that's yours is in [`plugin.py`](plugin.py):

| | |
|---|---|
| `SETTINGS` | The form. `text`, `secret`, `number`, `toggle` and `select`; [all the fields](https://www.pinepods.online/docs/plugins). What people enter is in `plugin.settings`. |
| `SCOPES` | What people have to tick. Ask only for what you use. |
| `@plugin.on_settings` | Runs on every connect and when someone saves the form. A good place for `plugin.set_status(...)`. |
| `@plugin.action(...)` | Something people can do. `places` are `episode`, `podcast` and `settings`. Return what to tell them, or raise `Refused("why not")`. |

An action gets what it was used on:

```python
{
    "kind": "episode",
    "episode_id": 4211,
    "is_youtube": False,
    "title": "...",
    "podcast": "...",
    "duration": 1800,
    "published": "...",
    "url": "https://..." or None,
    "artwork": "https://..." or None,
}
{"kind": "podcast", "podcast_id": 12, "title": "...", "author": "...", "url": ..., "feed_url": ..., "artwork": ...}
{"kind": "settings"}
```

Addresses are `None` when they're private.

**Not making a speaker?** Delete `fake_player.py`, `pinepods_plugin/speaker.py`, `tests/test_speaker.py`, the
last test in `tests/test_plugin.py` and the lines about the speaker in `plugin.py`. Leave only `"interface"` in `SCOPES`, and take
`fake_player.py` out of `.dockerignore`.

**Making a speaker?** Replace `fake_player.py` with something that plays an address on your hardware. The seven
methods are all there is: `Speaker` takes care of where to start, what to skip, progress, sleep timers and what
plays next. [mpv-speaker](https://github.com/madeofpendletonwool/pinepods-plugins) is a real one.

**Anything else?** `plugin.background(function)` runs a loop next to the connection, and `plugin.api` makes
[requests](https://www.pinepods.online/docs/plugins) to PinePods.

### The `pinepods_plugin` folder

It holds the connection: signing in, reconnecting, settings, results, and stopping when the token is revoked. You
shouldn't have to change it. It doesn't depend on anything else here, so you can copy it to another project, and
update it by replacing it with [the newest one](https://github.com/madeofpendletonwool/pinepods-plugin-template/tree/main/pinepods_plugin).
`pinepods_plugin/testing.py` is a pretend PinePods for your tests.

## 3. Check it

```sh
python -m unittest -b
ruff check . && ruff format . && mypy .
```

The tests run your plugin against the pretend server, so you don't need a real one. GitHub runs them on every push.

Some things people will expect of your plugin:

- It never logs the token, secrets or playback links. `run()` takes them out of the log; don't `print` them.
- It says when something is wrong, with `set_status("error", ...)`, rather than only in its log.
- It doesn't send anything anywhere that its store page doesn't mention.

## 4. Publish it

Push a version tag:

```sh
git tag v1.0.0
git push origin v1.0.0
```

GitHub tests it, builds it for Intel/AMD and ARM (such as a Raspberry Pi), and publishes
`ghcr.io/you/your-repository:1.0.0`. The first time, make it public: on GitHub, open the package from your
profile and choose **Package settings > Change visibility**.

## 5. List it in the store

The [plugin store](https://www.pinepods.online/plugins) is a folder in the
[Pinepods-Docs](https://github.com/madeofpendletonwool/Pinepods-Docs) repository.
[Add your plugin](https://www.pinepods.online/plugins/submit) has all the rules; in short:

1. Fill in [`store/plugin.yml`](store/plugin.yml) and [`store/README.md`](store/README.md), and replace
   `store/icon.png` with a square PNG of 256 to 1024 pixels, at most 200 KB.
2. Take a few screenshots of your plugin in PinePods. Put them in `store/screenshots/`, at most six PNG or WebP
   files of up to 1 MB, and name them in `plugin.yml`.
3. Fork Pinepods-Docs and copy `store` to `plugins/<your id>`.
4. Check it there, with Node.js: `npm install` once, then `npm run check-plugins`. It names what's wrong.
5. Open a pull request.

For a new version, change `version`, `image` and `updated` there with another pull request.

## When it doesn't work

| It says | |
|---|---|
| `Can't reach PinePods` | `PINEPODS_URL` has to be an address this computer or container can reach. |
| `This token isn't valid, or was revoked` | Create a plugin again and use the new token. Then restart: it doesn't keep asking with a token that was refused. |
| `The token doesn't allow: ...` | Create the plugin again, with everything ticked that's in `SCOPES`. |
| `PinePods doesn't accept this plugin's description` | It names the field of `SETTINGS` or the action that's wrong. |
| `Another program connected with this token` | It runs twice. Give each its own token. |

`LOG_LEVEL=DEBUG` says more.

## License

[GPLv3](LICENSE), like PinePods. A plugin made from this template has to be GPLv3 too when you share it.
