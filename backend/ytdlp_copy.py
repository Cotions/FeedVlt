"""FeedVlt's own copy of yt-dlp, for one it cannot update where it is.

A yt-dlp installed system-wide needs root to be replaced, and sites break old
versions every few weeks. The ``yt-dlp-update`` job (downloaders.py) puts the
newest release in a folder of FeedVlt's own instead, and jobs.tool_lookup runs
the newer of that copy and the one on PATH; a path set in Settings beats both.
The download, its checks and the comparison are ytdlp.py's, the same file as
in VidVlt, and so is the folder: what one of the two apps installs, both use.
"""
import functools
import os
import types

import config
import ytdlp


class Copy(ytdlp.YtDlp):
    """ytdlp.YtDlp with FeedVlt's own lookup on PATH (absolute folders only)."""

    def newer(self, system):
        """The one to run: our copy, or ``system`` (what PATH has, or None)
        when it is as new. Starts nothing while there is no copy."""
        own = self._own()
        if not own or not system:
            return own[0][1] if own else system
        theirs = ytdlp.version_key(self.version_of(system))
        return system if theirs and theirs >= own[0][0] else own[0][1]

    def path(self):
        import jobs                            # which asks this module what to run
        return self.newer(jobs._which("yt-dlp"))

    def installed(self):
        return self.path() is not None

    def is_own(self, path):
        return bool(path) and os.path.dirname(path) == self.tools_dir


def tools_dir():
    """Beside the data folders of VidVlt and FeedVlt; VLT_TOOLS_DIR moves it."""
    override = os.environ.get("VLT_TOOLS_DIR")
    return os.path.abspath(override) if override else os.path.join(os.path.dirname(config.DEFAULT_DATA), "tools")


@functools.lru_cache(maxsize=1)
def _at(folder, state_path):
    app = types.SimpleNamespace(name="FeedVlt", version=config.__version__)
    return Copy(app, folder, state_path)


def copy():
    return _at(tools_dir(), os.path.splitext(config.config_path())[0] + ".ytdlp.json")
