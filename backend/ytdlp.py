"""Which yt-dlp to run, and VidVlt's own copy of it.

YouTube breaks old versions every few weeks, and a yt-dlp installed system-wide
can't be replaced without root. So the Update button never touches that one: it
puts the newest release into a folder of its own, and VidVlt runs whichever of
the two is newer. It is also how somebody without yt-dlp gets one.

The release check (once a day at most), the download and the checksum are the
app updater's. A file is only used once it has matched the release's
SHA2-256SUMS and named its version here.
"""
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import updater
from updater import UpdateError

_VERSION_RE = re.compile(r"\d{4}\.\d{1,2}\.\d{1,2}(?:\.\d+)?")
_FILE_RE    = re.compile(r"yt-dlp-(\d{4}\.\d{1,2}\.\d{1,2}(?:\.\d+)?)")

# The standalone builds, which carry their own Python (40 MB against 3).
_STANDALONE = {
    ("linux", "x86_64"):  "yt-dlp_linux",
    ("linux", "aarch64"): "yt-dlp_linux_aarch64",
    ("darwin", "x86_64"): "yt-dlp_macos",
    ("darwin", "arm64"):  "yt-dlp_macos",
}


def version_key(text):
    """"2026.12.12" as something that sorts, or None. A nightly has a fourth part."""
    text = (text or "").strip()
    return tuple(int(n) for n in text.split(".")) if _VERSION_RE.fullmatch(text) else None


class YtDlp(updater.Updater):
    def __init__(self, app, tools_dir, state_path):
        """app: the app's own Updater; its daily switch covers this check too."""
        self._app      = app
        self.tools_dir = tools_dir
        self._versions = {}                          # {path: (its stat, version)}
        super().__init__(name=app.name, repo="yt-dlp/yt-dlp", version=app.version, state_path=state_path,
                         before_restart=None, no_browser_env=None)

    # --- which one to run --------------------------------------------------

    def _own(self):
        """[(version key, path)] of the copies in our folder, newest first."""
        try:
            names = os.listdir(self.tools_dir)
        except OSError:
            return []
        found = []
        for name in names:
            m = _FILE_RE.fullmatch(name)
            path = os.path.join(self.tools_dir, name)
            if m and os.path.isfile(path) and os.access(path, os.X_OK):
                found.append((version_key(m.group(1)), path))
        return sorted(found, reverse=True)

    def installed(self):
        """Is there any yt-dlp? Cheap: starts nothing."""
        return bool(self._own() or shutil.which("yt-dlp"))

    def path(self):
        """The newer of our copy and the one on the PATH, or None."""
        own, system = self._own(), shutil.which("yt-dlp")
        if not own or not system:
            return own[0][1] if own else system
        theirs = version_key(self.version_of(system))
        return system if theirs and theirs >= own[0][0] else own[0][1]

    def command(self):
        """How every call starts. Without one, "yt-dlp" fails as not found."""
        return [self.path() or "yt-dlp", "--no-update"]

    def version_of(self, path):
        """What it answers to --version, asked again only once the file changed."""
        try:
            st = os.stat(path)
        except OSError:
            return None
        stamp = (st.st_ino, st.st_size, st.st_mtime_ns)
        known = self._versions.get(path)
        if known and known[0] == stamp:
            return known[1]
        try:
            r = subprocess.run([path, "--no-update", "--version"], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, errors="replace", timeout=30)
        except (OSError, subprocess.SubprocessError):
            return None                              # not remembered: it may only have been slow
        version = r.stdout.strip() if r.returncode == 0 else None
        self._versions[path] = (stamp, version or None)
        return version or None

    # --- what the dashboard asks -------------------------------------------

    def _load(self):
        saved = super()._load()                      # knows only the app's kind of version
        try:
            with open(self.state_path, encoding="utf-8") as f:
                latest = json.load(f).get("latest")
        except (OSError, ValueError, AttributeError):
            latest = None
        saved["latest"] = latest if isinstance(latest, str) and version_key(latest) else None
        return saved

    def blocked(self):
        if not self._assets():
            return "VidVlt can't install yt-dlp on this system. Update it the way it was installed."
        return None

    def status(self):
        path    = self.path()
        version = self.version_of(path) if path else None
        blocked = self.blocked()
        with self._lock:
            latest = self._saved["latest"]
            newest, mine = version_key(latest), version_key(version)
            return {
                "ok":         True,
                "installed":  bool(path),
                "version":    version,
                "path":       path,
                "own":        bool(path and os.path.dirname(path) == self.tools_dir),
                "latest":     latest,
                "available":  bool(path and newest and (mine is None or newest > mine)),
                "checked_at": self._saved["checked_at"],
                "blocked":    blocked,
                "phase":      self._phase,
                "progress":   round(self._progress, 3),
                "error":      self._saved["error"],
                "notes_url":  f"{updater.GITHUB}/{self.repo}/releases/tag/{latest}" if latest else None,
            }

    def start(self):
        """Begin the daily check, from source too: yt-dlp ages just the same."""
        threading.Thread(target=self._daily, daemon=True).start()

    def _due(self, now):
        # Nobody without yt-dlp is asked to have one.
        return self._app.status()["auto"] and self.installed() and super()._due(now)

    # --- GitHub ------------------------------------------------------------

    def _assets(self):
        """The files to try, best first: the small one needs a recent enough
        Python on this system, the standalone one nothing."""
        system     = "linux" if sys.platform.startswith("linux") else sys.platform
        standalone = _STANDALONE.get((system, platform.machine()))
        small = "yt-dlp" if os.name == "posix" and shutil.which("python3") else None
        return [a for a in (small, standalone) if a]

    def _latest_release(self):
        text = self._text(f"{updater.GITHUB_API}/repos/{self.repo}/releases/latest", "application/vnd.github+json")
        try:
            tag = json.loads(text)["tag_name"]
        except (ValueError, KeyError, TypeError) as e:
            raise UpdateError("GitHub sent an answer that makes no sense.") from e
        if not isinstance(tag, str) or not version_key(tag):
            raise UpdateError("The newest yt-dlp release has a name that isn't a version.")
        return tag

    # --- installing --------------------------------------------------------

    def _install(self):
        try:
            tag  = self.check()
            path = self.path()
            mine = version_key(self.version_of(path)) if path else None
            if mine and version_key(tag) <= mine:
                raise UpdateError(f"There is nothing newer than yt-dlp {'.'.join(map(str, mine))}.")
            os.makedirs(self.tools_dir, exist_ok=True)
            self._sweep()
            base = f"{updater.GITHUB}/{self.repo}/releases/download/{tag}"
            sums = self._text(f"{base}/SHA2-256SUMS")
            problem = None
            for self.asset in self._assets():
                try:
                    self._fetch(base, sums, tag)
                    break
                except _DoesNotRun as e:             # the other build may
                    problem = e
            else:
                raise problem
            self._prune()
            self._save(error=None)
            print(f"[yt-dlp] installed {tag} in {self.tools_dir}")
        except Exception as e:
            message = str(e) if isinstance(e, UpdateError) else f"The update failed: {e}"
            print(f"[yt-dlp] {message}")
            self._save(error=message)
        self._set(None)

    def _fetch(self, base, sums, tag):
        want = self._checksum(sums)
        self._set("downloading")
        fd, tmp = tempfile.mkstemp(dir=self.tools_dir, prefix=self._temp_prefix())
        try:
            with os.fdopen(fd, "wb") as out:
                got = self._download(f"{base}/{self.asset}", out)
            if got != want:
                raise UpdateError("The download is damaged: it doesn't match the release's checksum. Try again.")
            self._set("verifying", 1.0)
            os.chmod(tmp, 0o755)
            self._probe(tmp, tag)
            os.replace(tmp, os.path.join(self.tools_dir, f"yt-dlp-{tag}"))
        except BaseException:
            os.unlink(tmp)
            raise

    def _probe(self, path, tag):
        for attempt in range(3):
            if attempt:
                time.sleep(0.5)                      # a child forked meanwhile may still hold it open
            said = self.version_of(path)
            self._versions.pop(path, None)
            if said == tag:
                return
        raise _DoesNotRun("The new yt-dlp doesn't start on this system.")

    def _sweep(self):
        """Downloads cut off by a crash or a power loss."""
        for name in os.listdir(self.tools_dir):
            if name.startswith(self._temp_prefix()):
                os.unlink(os.path.join(self.tools_dir, name))

    def _prune(self):
        """Keep the version before: a download may be running on it, and
        Python reads a program's modules out of its file as it needs them."""
        for _, path in self._own()[2:]:
            os.unlink(path)


class _DoesNotRun(UpdateError):
    pass
