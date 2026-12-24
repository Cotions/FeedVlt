"""The in-app update (updater.py, /api/update). The file is the same in
VidVlt: its tests are here, for both. GitHub is a table of answers, the new
binary is never started, and os.execve is replaced: what a real binary does
is checked by hand with two builds (scripts/smoke_test.sh covers the routes)."""
import hashlib
import io
import json
import os
import sys
import time
import urllib.error

import pytest

import updater
from conftest import H

API = "https://api.github.com/repos/Cotions/FeedVlt/releases/latest"
FILES = "https://github.com/Cotions/FeedVlt/releases/download"


class Answer(io.BytesIO):
    def __init__(self, body, url, length=None):
        super().__init__(body)
        self._url = url
        self.headers = {"Content-Length": str(len(body) if length is None else length)}

    def geturl(self):
        return self._url


class GitHub:
    """``pages``: url -> bytes, an Exception to raise, or an Answer. ``asked``: every url asked for."""

    def __init__(self):
        self.pages, self.asked = {}, []

    def release(self, tag, body=b"new binary", sums=None, assets=("feedvlt-linux-x86_64", "SHA256SUMS.txt")):
        self.pages[API] = json.dumps({"tag_name": tag, "assets": [{"name": a, "state": "uploaded"} for a in assets]}).encode()
        self.pages[f"{FILES}/{tag}/feedvlt-linux-x86_64"] = body
        self.pages[f"{FILES}/{tag}/SHA256SUMS.txt"] = (
            sums if sums is not None else f"{hashlib.sha256(body).hexdigest()}  feedvlt-linux-x86_64\n").encode()

    def urlopen(self, req, timeout=None, context=None):
        self.asked.append(req.full_url)
        page = self.pages.get(req.full_url) or urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
        if isinstance(page, Exception):
            raise page
        return page if isinstance(page, Answer) else Answer(page, req.full_url)


@pytest.fixture
def github(monkeypatch):
    gh = GitHub()
    monkeypatch.setattr(updater.urllib.request, "urlopen", gh.urlopen)
    return gh


class Execed(BaseException):
    """os.execve does not return."""


@pytest.fixture
def make(tmp_path, monkeypatch):
    """An installed copy at v0.1.0 in its own folder. ``ran``: what happened, in order."""
    exe = tmp_path / "bin" / "feedvlt"
    exe.parent.mkdir()
    exe.write_bytes(b"old binary")
    exe.chmod(0o755)
    ran = []

    def execve(path, args, env):
        ran.append(("exec", path, args, env))
        raise Execed

    monkeypatch.setattr(updater.os, "execve", execve)
    monkeypatch.setattr(updater.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["feedvlt", "--no-browser"])

    def build(version="v0.1.0", frozen=True):
        up = updater.Updater("FeedVlt", "Cotions/FeedVlt", version, str(tmp_path / "config.updates.json"),
                             lambda: ran.append("stopped"), "FEEDVLT_NO_BROWSER")
        up.frozen, up.exe = frozen, str(exe)
        up._probe = lambda path, tag: ran.append(("probe", tag))
        up.ran = ran
        return up
    return build


def folder(up):
    return sorted(os.listdir(os.path.dirname(up.exe)))


def read(path):
    with open(path, "rb") as f:
        return f.read()


# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------

def test_versions_sort_a_local_build_after_the_release_it_was_made_from():
    order = ["0.0.0-dev", "v0.1.0-rc1", "v0.1.0", "v0.1.0-5-g1a2b3c4", "v0.1.1", "v0.2.0", "v0.10.0", "v1.0.0"]
    keys = [updater.version_key(v) for v in order]
    assert keys == sorted(keys) and len(set(keys)) == len(keys)
    for ahead in ("v0.1.0-dirty", "v0.1.0-5-g1a2b3c4-dirty"):
        assert updater.version_key(ahead) == updater.version_key("v0.1.0-5-g1a2b3c4")


@pytest.mark.parametrize("text", [None, "", "main", "v1", "v1.2", "1.2.3.4", "v1.2.3 && rm"])
def test_what_is_not_a_version_has_no_key(text):
    assert updater.version_key(text) is None


def test_the_built_version_is_read_from_the_bundle(tmp_path):
    assert updater.built_version(str(tmp_path)) is None                # built without the file
    (tmp_path / "VERSION").write_text("\n")                            # no tag yet
    assert updater.built_version(str(tmp_path)) is None
    (tmp_path / "VERSION").write_text("v0.2.0-5-g1a2b3c4\n")
    assert updater.built_version(str(tmp_path)) == "v0.2.0-5-g1a2b3c4"


# ---------------------------------------------------------------------------
# Checking
# ---------------------------------------------------------------------------

def test_a_newer_release_is_offered_and_remembered(make, github):
    github.release("v0.2.0")
    up = make()
    assert up.status()["available"] is False
    assert up.check() == "v0.2.0"
    s = make().status()                                                # after a restart
    assert (s["available"], s["latest"], s["error"]) == (True, "v0.2.0", None)
    assert s["notes_url"] == "https://github.com/Cotions/FeedVlt/releases/tag/v0.2.0"
    assert make("v0.2.0").status()["available"] is False
    assert make("v0.2.0-3-gabc1234").status()["available"] is False
    assert make(frozen=False).status()["available"] is False


def test_no_release_or_one_still_uploading_offers_nothing(make, github):
    up = make()
    assert up.check() is None and up.status()["error"] is None
    github.release("v0.2.0", assets=("feedvlt-linux-x86_64",))
    assert up.check() is None and up.status()["available"] is False


@pytest.mark.parametrize("page, says", [
    (b"<html>", "makes no sense"), (b"[]", "makes no sense"), (b'{"tag_name": "v0.2.0"}', "makes no sense"),
    (b'{"tag_name": "../../x", "assets": []}', "isn't a version"),
    (urllib.error.HTTPError(API, 403, "rate limit", {}, None), "Try again in an hour"),
    (urllib.error.HTTPError(API, 500, "oops", {}, None), "500"),
])
def test_a_bad_answer_is_an_error_and_counts_as_the_days_check(make, github, page, says):
    github.pages[API] = page
    up = make()
    with pytest.raises(updater.UpdateError, match=says):
        up.check()
    assert says in up.status()["error"] and not up._due(time.time())


def test_the_daily_check_is_once_a_day_across_restarts(make, github):
    up, now = make(), time.time()
    assert up._due(now)
    up.check()
    for later in (up, make()):
        assert not later._due(now + 60)
        assert not later._due(now + updater.CHECK_EVERY - 60)
        assert later._due(now + updater.CHECK_EVERY + 60)
    assert up._due(now - 7 * 24 * 3600)                                # the clock was wrong then
    up.set_auto(False)
    assert not make()._due(now + 10 * updater.CHECK_EVERY)


def test_offline_is_no_check(make, github):
    github.pages[API] = urllib.error.URLError("no route")
    up = make()
    with pytest.raises(updater.Offline):
        up.check()
    assert up.status()["checked_at"] is None and up._due(time.time())


@pytest.mark.parametrize("text", ["", "[]", '{"auto": 1, "checked_at": true, "latest": "x", "error": 3}'])
def test_a_damaged_state_file_is_a_fresh_start(make, tmp_path, text):
    (tmp_path / "config.updates.json").write_text(text)
    s = make().status()
    assert (s["auto"], s["checked_at"], s["latest"], s["error"]) == (True, None, None, None)


# ---------------------------------------------------------------------------
# Installing
# ---------------------------------------------------------------------------

def test_an_update_stops_the_work_then_swaps_then_execs(make, github, monkeypatch):
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "/old")
    github.release("v0.2.0")
    up = make()
    with pytest.raises(Execed):
        up._install()
    assert up.ran[:2] == [("probe", "v0.2.0"), "stopped"]
    _, path, args, env = up.ran[2]
    assert (path, args) == (up.exe, [up.exe, "--no-browser"])
    assert env["FEEDVLT_NO_BROWSER"] == "1" and env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert "_PYI_ARCHIVE_FILE" not in env
    assert folder(up) == ["feedvlt", "feedvlt.old"]
    assert read(up.exe) == b"new binary" and read(up.exe + ".old") == b"old binary"
    assert os.stat(up.exe).st_mode & 0o777 == 0o755


@pytest.mark.parametrize("case, says", [
    ("sum", "doesn't match"), ("nosum", "no checksum"), ("cut", "broke off"), ("old", "nothing newer"),
    ("redirect", "isn't secure"), ("probe", "doesn't start"),
])
def test_a_failure_leaves_the_running_copy_alone(make, github, case, says):
    up = make()
    github.release("v0.1.0" if case == "old" else "v0.2.0",
                   sums={"sum": "0" * 64 + "  feedvlt-linux-x86_64\n", "nosum": "0" * 64 + "  other\n"}.get(case))
    binary = f"{FILES}/v0.2.0/feedvlt-linux-x86_64"
    if case == "cut":
        github.pages[binary] = Answer(b"new", binary, length=10)
    if case == "redirect":
        github.pages[binary] = Answer(b"new binary", "http://elsewhere.example/feedvlt")
    if case == "probe":
        def probe(path, tag):
            raise updater.UpdateError("The new version doesn't start on this system.")
        up._probe = probe
    up._install()
    s = up.status()
    assert says in s["error"] and s["phase"] is None
    assert "stopped" not in up.ran and folder(up) == ["feedvlt"] and read(up.exe) == b"old binary"


def test_a_swap_that_fails_comes_back_as_the_old_version(make, github, monkeypatch):
    github.release("v0.2.0")
    up, replace = make(), os.replace

    def refuse(src, dst):
        if dst == up.exe:
            raise OSError("disk says no")
        return replace(src, dst)
    monkeypatch.setattr(updater.os, "replace", refuse)
    with pytest.raises(Execed):
        up._install()
    assert read(up.exe) == b"old binary" and folder(up) == ["feedvlt", "feedvlt.old"]
    assert "disk says no" in make().status()["error"]


def test_a_copy_that_cannot_update_says_why(make, monkeypatch):
    assert "git pull" in make(frozen=False).status()["blocked"]
    assert make().status()["blocked"] is None or os.uname().machine != "x86_64"
    monkeypatch.setattr(updater.os, "access", lambda p, m: False)
    with pytest.raises(updater.UpdateError, match="can't write"):
        make().install()


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------

@pytest.fixture
def route(client, make, github, monkeypatch):
    import app as app_module
    up = make()
    monkeypatch.setattr(app_module, "_updater", lambda: up)
    client.up = up
    return client


def test_the_routes(route, github):
    github.release("v0.2.0")
    assert route.get("/api/update", headers=H).get_json()["latest"] is None
    assert github.asked == []                                          # reading the status asks nobody
    assert route.post("/api/update/check", headers=H).get_json()["available"] is True
    assert route.post("/api/update/settings", json={"auto": False}, headers=H).get_json()["auto"] is False
    for bad in ({}, {"auto": 1}, [], None):
        assert route.post("/api/update/settings", json=bad, headers=H).status_code == 400
    github.pages[API] = urllib.error.URLError("no route")
    r = route.post("/api/update/check", headers=H)
    assert r.status_code == 200 and r.get_json()["ok"] is False and "Could not reach GitHub" in r.get_json()["error"]


def test_from_source_an_install_is_refused(route):
    route.up.frozen = False
    r = route.post("/api/update/install", headers=H)
    assert r.status_code == 409 and "git pull" in r.get_json()["error"]


def test_a_tab_from_another_profile_may_update(route):
    r = route.post("/api/update/settings", json={"auto": True}, headers={**H, "X-FeedVlt-Profile": "gone"})
    assert r.status_code == 200


def test_the_state_is_kept_beside_the_config(env):
    import app as app_module
    app_module._updater.cache_clear()
    try:
        assert app_module._updater().state_path == str(env["tmp"] / "config.updates.json")
    finally:
        app_module._updater.cache_clear()


def test_stopping_the_work_lets_go_of_the_port(monkeypatch):
    """A quit and an update stop the same things: the front server last, the
    port's holder, or the new version would find the port taken."""
    import app as app_module
    done = []

    class Front:
        def stop(self):
            done.append("front")
    monkeypatch.setattr(app_module.scheduler, "stop", lambda: done.append("scheduler"))
    monkeypatch.setattr(app_module.jobs, "shutdown", lambda: done.append("jobs"))
    monkeypatch.setattr(app_module.userdata, "flush", lambda: done.append("userdata"))
    monkeypatch.setattr(app_module, "_front", Front())
    monkeypatch.setattr(app_module, "_stopping", app_module.threading.Event())
    app_module._stop_work()
    assert done == ["scheduler", "jobs", "userdata", "front"] and app_module._stopping.is_set()
