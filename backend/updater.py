"""Update the app from its own GitHub releases, from inside the app.

The same file in VidVlt and FeedVlt: keep the two copies identical. Nothing
here knows about either app; what differs is passed to Updater().

Only the one-file release binary can update itself. It asks GitHub for the
newest release once a day at most (and when the user asks), and changes
nothing until the user says so. Then:

  1. the new binary is downloaded beside the running one, on the same
     filesystem, so putting it in place is one atomic rename;
  2. it must match the release's SHA256SUMS.txt, and must start here and name
     the version it was released as;
  3. the app stops its work, the old binary is kept as "<name>.old", the new
     one takes its place, and the process turns into it (exec: same pid, same
     terminal, same arguments).

Up to step 3 a failure leaves the running app as it was.
"""
import errno
import glob
import hashlib
import json
import os
import platform
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

GITHUB_API = "https://api.github.com"
GITHUB     = "https://github.com"

CHECK_EVERY   = 24 * 3600        # the automatic check
OFFLINE_RETRY = 3600             # GitHub never answered, so that was no check
FIRST_CHECK   = 60               # let the start settle
MAX_BINARY    = 500 * 1024 * 1024
MAX_TEXT      = 2 * 1024 * 1024

_TAG_RE     = re.compile(r"v\d+\.\d+\.\d+(-[A-Za-z0-9.]+)?")
_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-(.+))?")
# What `git describe --dirty` adds to the tag for commits or edits made since.
_AHEAD_RE   = re.compile(r"(\d+-g[0-9a-f]+)?-?(dirty)?")


def version_key(text):
    """A version as something that sorts, or None. For one X.Y.Z: a
    pre-release (-rc1, -dev) < the release < a local build made after it."""
    m = _VERSION_RE.fullmatch((text or "").strip())
    if not m:
        return None
    rest = m.group(4)
    rank = 0 if not rest else 1 if _AHEAD_RE.fullmatch(rest) else -1
    return tuple(int(n) for n in m.group(1, 2, 3)) + (rank,)


def built_version(bundle_dir):
    """The version the PyInstaller spec wrote into a local build, or None."""
    try:
        with open(os.path.join(bundle_dir, "VERSION"), encoding="utf-8") as f:
            text = f.read().strip()
    except OSError:
        return None
    return text if version_key(text) else None


class UpdateError(Exception):
    """A failure worded for the user."""


class Offline(UpdateError):
    """GitHub could not be reached at all."""


def _ssl_context():
    """The OpenSSL in the binary looks for certificates where the build machine
    keeps them; other distributions keep them elsewhere."""
    ctx = ssl.create_default_context()
    paths = ssl.get_default_verify_paths()
    if not paths.cafile and not (paths.capath and os.path.isdir(paths.capath)):
        for bundle in ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                       "/etc/ssl/ca-bundle.pem", "/etc/ssl/cert.pem"):
            if os.path.isfile(bundle):
                ctx.load_verify_locations(cafile=bundle)
                break
    return ctx


def _clean_env():
    """The environment for a separate copy of a one-file binary. PyInstaller
    tells its own child through the environment that everything is unpacked
    already; a new binary must unpack itself instead."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI", "_MEI"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    # It puts its own libraries first too, and keeps what was there before.
    original = env.pop("LD_LIBRARY_PATH_ORIG", None)
    if original is not None:
        env["LD_LIBRARY_PATH"] = original
    elif getattr(sys, "_MEIPASS", None) and sys._MEIPASS in env.get("LD_LIBRARY_PATH", ""):
        del env["LD_LIBRARY_PATH"]
    return env


class Updater:
    def __init__(self, name, repo, version, state_path, before_restart, no_browser_env):
        """name: as in "<name> --version" and, lowercase, the binary's file name.
        state_path: a small JSON file for the last check and the daily switch.
        before_restart: stops the app's work so the process can be replaced; it
        returns when no file or database write is under way.
        no_browser_env: the variable that keeps a start from opening a tab (the
        page that asked for the update reloads itself)."""
        self.name           = name
        self.repo           = repo
        self.version        = version
        self.asset          = f"{name.lower()}-linux-x86_64"
        self.state_path     = state_path
        self.before_restart = before_restart
        self.no_browser_env = no_browser_env
        self.frozen         = bool(getattr(sys, "frozen", False))
        self.exe            = os.path.realpath(sys.executable)
        self._lock          = threading.Lock()     # guards everything below
        self._check_lock    = threading.Lock()     # one request to GitHub at a time
        self._phase         = None                 # downloading | verifying | restarting
        self._progress      = 0.0
        self._target        = None
        self._not_before    = 0.0                  # offline: when to try again
        self._saved         = self._load()

    # --- what is remembered between starts ---------------------------------

    def _load(self):
        saved = {"auto": True, "checked_at": None, "latest": None, "error": None}
        try:
            with open(self.state_path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return saved
        if isinstance(data, dict):
            if isinstance(data.get("auto"), bool):
                saved["auto"] = data["auto"]
            if isinstance(data.get("checked_at"), (int, float)) and not isinstance(data["checked_at"], bool):
                saved["checked_at"] = data["checked_at"]
            if isinstance(data.get("latest"), str) and _TAG_RE.fullmatch(data["latest"]):
                saved["latest"] = data["latest"]
            if isinstance(data.get("error"), str):
                saved["error"] = data["error"][:500]
        return saved

    def _save(self, **changes):
        with self._lock:
            self._saved.update(changes)
            tmp = f"{self.state_path}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self._saved, f, indent=2)
                os.replace(tmp, self.state_path)
            except OSError as e:
                print(f"[update] could not save {self.state_path}: {e}")

    # --- what the dashboard asks -------------------------------------------

    def blocked(self):
        """Why this copy can't update itself, or None."""
        if not self.frozen:
            return f"{self.name} is running from source. Update it with git pull, then start it again."
        if not sys.platform.startswith("linux") or platform.machine() not in ("x86_64", "AMD64"):
            return "There is no release for this system. Build the new version from source."
        if not os.access(os.path.dirname(self.exe), os.W_OK):
            return (f"{self.name} can't write to {os.path.dirname(self.exe)}, where it is installed. "
                    "Download the new version by hand.")
        return None

    def status(self):
        blocked = self.blocked()
        with self._lock:
            latest = self._saved["latest"]
            newest, mine = version_key(latest), version_key(self.version)
            return {
                "ok":         True,
                "version":    self.version,
                "latest":     latest,
                "available":  bool(self.frozen and newest and mine and newest > mine),
                "checked_at": self._saved["checked_at"],
                "auto":       self._saved["auto"],
                "from_source": not self.frozen,
                "blocked":    blocked,
                "phase":      self._phase,
                "progress":   round(self._progress, 3),
                "target":     self._target,
                "error":      self._saved["error"],
                "notes_url":  f"{GITHUB}/{self.repo}/releases/tag/{latest}" if latest else None,
            }

    def set_auto(self, on):
        self._save(auto=bool(on))

    def check(self):
        """Ask GitHub now. Raises UpdateError; the answer is in status()."""
        with self._check_lock:
            try:
                tag = self._latest_release()
            except Offline:
                raise
            except UpdateError as e:
                self._save(checked_at=time.time(), error=str(e))
                raise
            self._save(checked_at=time.time(), latest=tag, error=None)
            return tag

    def install(self):
        """Start the update in the background; status() follows it."""
        blocked = self.blocked()
        if blocked:
            raise UpdateError(blocked)
        with self._lock:
            if self._phase:
                raise UpdateError("An update is already running.")
            self._phase, self._progress, self._target = "downloading", 0.0, None
        threading.Thread(target=self._install, daemon=True).start()

    def start(self):
        """Begin the daily check. From source there is nothing it could offer."""
        if not self.frozen:
            return
        # A download cut off by a crash or a power loss.
        for left in glob.glob(os.path.join(glob.escape(os.path.dirname(self.exe)), self._temp_prefix() + "*")):
            try:
                os.unlink(left)
            except OSError:
                pass
        threading.Thread(target=self._daily, daemon=True).start()

    # --- the daily check ---------------------------------------------------

    def _due(self, now):
        with self._lock:
            last = self._saved["checked_at"]
            if not self._saved["auto"] or self._phase or now < self._not_before:
                return False
        # A last check in the future is a clock that was wrong then.
        return last is None or now - last >= CHECK_EVERY or last > now + 60

    def _daily(self):
        time.sleep(FIRST_CHECK)
        while True:
            if self._due(time.time()):
                try:
                    self.check()
                except UpdateError as e:
                    if isinstance(e, Offline):
                        with self._lock:
                            self._not_before = time.time() + OFFLINE_RETRY
                    print(f"[update] {e}")
                except Exception as e:                  # never lose the thread
                    print(f"[update] check failed: {e!r}")
                    with self._lock:
                        self._not_before = time.time() + OFFLINE_RETRY
            time.sleep(600)

    # --- GitHub ------------------------------------------------------------

    def _open(self, url, accept="*/*"):
        req = urllib.request.Request(url, headers={
            "User-Agent": f"{self.name}/{self.version} (update check)", "Accept": accept})
        try:
            r = urllib.request.urlopen(req, timeout=30, context=_ssl_context())
        except urllib.error.HTTPError as e:
            e.close()
            if e.code in (403, 429):
                raise UpdateError("GitHub is limiting requests from this network. Try again in an hour.") from e
            raise UpdateError(f"GitHub answered with an error ({e.code}).") from e
        except (OSError, ValueError) as e:               # URLError is an OSError
            raise Offline(f"Could not reach GitHub: {getattr(e, 'reason', None) or e}") from e
        # A download is redirected to GitHub's file host; never off https.
        if urllib.parse.urlsplit(r.geturl()).scheme != urllib.parse.urlsplit(url).scheme:
            r.close()
            raise UpdateError("The download was redirected to an address that isn't secure.")
        return r

    def _text(self, url, accept="*/*"):
        with self._open(url, accept) as r:
            try:
                data = r.read(MAX_TEXT + 1)
            except OSError as e:
                raise Offline(f"The connection to GitHub broke off: {e}") from e
        if len(data) > MAX_TEXT:
            raise UpdateError("GitHub sent an answer that is far too long.")
        return data.decode("utf-8", "replace")

    def _latest_release(self):
        """The newest release's tag, or None when there is nothing to install.
        GitHub leaves drafts and pre-releases out of "latest"."""
        try:
            text = self._text(f"{GITHUB_API}/repos/{self.repo}/releases/latest", "application/vnd.github+json")
        except UpdateError as e:
            if isinstance(e.__cause__, urllib.error.HTTPError) and e.__cause__.code == 404:
                return None                              # no release yet
            raise
        try:
            data  = json.loads(text)
            tag   = data["tag_name"]
            files = {a["name"] for a in data["assets"] if a.get("state", "uploaded") == "uploaded"}
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise UpdateError("GitHub sent an answer that makes no sense.") from e
        if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
            raise UpdateError("The newest release has a name that isn't a version.")
        # Published, but its files are still on their way up: not yet, then.
        return tag if {self.asset, "SHA256SUMS.txt"} <= files else None

    # --- installing --------------------------------------------------------

    def _temp_prefix(self):
        return f".{self.name.lower()}-update-"

    def _set(self, phase, progress=0.0):
        with self._lock:
            self._phase, self._progress = phase, progress

    def _install(self):
        tmp = None
        try:
            tag = self.check()
            if not tag or version_key(tag) <= (version_key(self.version) or (0, 0, 0, -1)):
                raise UpdateError(f"There is nothing newer than {self.version}.")
            with self._lock:
                self._target = tag
            base = f"{GITHUB}/{self.repo}/releases/download/{tag}"
            want = self._checksum(self._text(f"{base}/SHA256SUMS.txt"))
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.exe), prefix=self._temp_prefix())
            with os.fdopen(fd, "wb") as out:
                got = self._download(f"{base}/{self.asset}", out)
            if got != want:
                raise UpdateError("The download is damaged: it doesn't match the release's checksum. Try again.")
            self._set("verifying", 1.0)
            os.chmod(tmp, (stat.S_IMODE(os.stat(self.exe).st_mode) & 0o777) | 0o100)
            self._probe(tmp, tag)
        except Exception as e:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            message = str(e) if isinstance(e, UpdateError) else f"The update failed: {e}"
            print(f"[update] {message}")
            self._save(error=message)
            self._set(None)
            return
        self._set("restarting", 1.0)
        time.sleep(1)                                    # let the page see it
        self._restart(tmp, tag)

    def _checksum(self, sums):
        for line in sums.splitlines():
            m = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](.+)", line.strip())
            if m and m.group(2) == self.asset:
                return m.group(1).lower()
        raise UpdateError("The release has no checksum for this file.")

    def _download(self, url, out):
        digest, done = hashlib.sha256(), 0
        with self._open(url) as r:
            total = int(r.headers.get("Content-Length") or 0)
            while True:
                try:
                    chunk = r.read(256 * 1024)
                except OSError as e:
                    raise UpdateError(f"The download broke off: {e}") from e
                if not chunk:
                    break
                done += len(chunk)
                if done > MAX_BINARY:
                    raise UpdateError("The download is far too big.")
                digest.update(chunk)
                out.write(chunk)
                self._set("downloading", min(done / total, 1.0) if total else 0.0)
        if done < total:
            raise UpdateError("The download broke off before the end. Try again.")
        out.flush()
        os.fsync(out.fileno())                           # before it replaces the one that works
        return digest.hexdigest()

    def _probe(self, path, tag):
        """Start the new binary once, only to have it name its version: one
        that can't run on this system must not replace the one that does."""
        for attempt in range(5):
            try:
                r = subprocess.run([path, "--version"], env=_clean_env(), stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, errors="replace", timeout=120)
                break
            except subprocess.TimeoutExpired as e:
                raise UpdateError("The new version doesn't start on this system.") from e
            except OSError as e:
                # Another thread forked while the file was still open for
                # writing; its child lets go of it a moment later.
                if e.errno != errno.ETXTBSY or attempt == 4:
                    raise UpdateError(f"The new version doesn't start on this system: {e}") from e
                time.sleep(0.5)
        if r.returncode != 0:
            lines = (r.stderr or r.stdout).strip().splitlines()
            raise UpdateError("The new version doesn't start on this system" + (f": {lines[-1][:200]}" if lines else "."))
        if r.stdout.strip() != f"{self.name} {tag}":
            raise UpdateError(f"The download isn't {self.name} {tag}.")

    def _keep_old(self):
        old  = f"{self.exe}.old"
        copy = tempfile.mktemp(dir=os.path.dirname(self.exe), prefix=self._temp_prefix())
        try:
            os.link(self.exe, copy)
        except OSError:                                  # no hard links on this filesystem
            shutil.copy2(self.exe, copy)
        os.replace(copy, old)
        return old

    def _restart(self, new, tag):
        """Does not return. The running program reads its modules out of its
        own file as it needs them, so from the moment that file is replaced
        nothing may run but the exec."""
        env  = _clean_env()
        env[self.no_browser_env] = "1"
        args = [self.exe] + sys.argv[1:]
        print(f"[update] restarting into {self.name} {tag}")
        old = None
        try:
            self.before_restart()
            sys.stdout.flush()
            old = self._keep_old()
            os.replace(new, self.exe)
            os.execve(self.exe, args, env)
        except Exception as e:
            # The app's work is stopped by now: come back as the old version.
            try:
                self._save(error=f"The update to {tag} could not be put in place: {e}")
                if os.path.exists(new):
                    os.unlink(new)                       # never got into place
                elif old:
                    os.replace(old, self.exe)
                os.execve(self.exe, args, env)
            except Exception:
                os._exit(1)
