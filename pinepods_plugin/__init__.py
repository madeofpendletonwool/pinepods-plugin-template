"""Everything a Python plugin for PinePods needs to talk to the server.

This folder doesn't depend on the rest of the repository. To use it in another plugin, copy it;
to update it, replace it with a newer copy. Its home is
https://github.com/madeofpendletonwool/pinepods-plugin-template
"""

from .client import (
    Api,
    ApiError,
    Device,
    EpisodeRef,
    Json,
    NextEpisode,
    Playback,
    Plugin,
    Refused,
    Secret,
    Stopped,
    Unreachable,
    run,
)

__version__ = "1.0.0"

__all__ = [
    "Api",
    "ApiError",
    "Device",
    "EpisodeRef",
    "Json",
    "NextEpisode",
    "Playback",
    "Plugin",
    "Refused",
    "Secret",
    "Stopped",
    "Unreachable",
    "run",
]
