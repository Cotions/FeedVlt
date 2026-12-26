"""FeedVlt's own copy of yt-dlp (ytdlp.py, ytdlp_copy.py, the yt-dlp-update
job). ytdlp.py is the same file in VidVlt: its tests are here, for both.
GitHub is a table of answers; the "releases" are small scripts that only name
a version."""
import hashlib
import json
import os
import sys
import time

import pytest

import jobs
import updater
import ytdlp
import ytdlp_copy
from conftest import H
from test_downloaders import by_tool, ended, fake_tool, layout, runs  # noqa: F401 (layout: a fixture)
from test_updater import GitHub

API = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"
FILES = "https://github.com/yt-dlp/yt-dlp/releases/download"


def program(version, code=0):
    return f"#!{sys.executable}\nprint({version!r})\nraise SystemExit({code})\n".encode()


class Releases(GitHub):
    def publish(self, tag, small=None, standalone=None, sums=None):
        files = {"yt-dlp": small or program(tag), "yt-dlp_linux": standalone or program(tag)}
        self.pages[API] = json.dumps({"tag_name": tag}).encode()
        for name, body in files.items():
            self.pages[f"{FILES}/{tag}/{name}"] = body
        self.pages[f"{FILES}/{tag}/SHA2-256SUMS"] = (sums or "".join(
            f"{hashlib.sha256(b).hexdigest()}  {n}\n" for n, b in files.items())).encode()

    def fetched(self):
        return [u.rsplit("/", 1)[1] for u in self.asked if u.startswith(FILES) and not u.endswith("SUMS")]


@pytest.fixture
def github(monkeypatch):
    gh = Releases()
    monkeypatch.setattr(updater.urllib.request, "urlopen", gh.urlopen)
    monkeypatch.setattr(ytdlp.sys, "platform", "linux")
    monkeypatch.setattr(ytdlp.platform, "machine", lambda: "x86_64")
    return gh


@pytest.fixture
def system(layout):  # noqa: F811
    """A yt-dlp on PATH that is in no virtualenv, as one in /usr/local/bin."""
    path = str(layout["bin"] / "yt-dlp")
    os.remove(path)
    fake_tool(str(layout["bin"]), "yt-dlp", "2026.11.23")
    return path


def shown(client):
    return by_tool(client.post("/api/downloaders/check", headers=H).get_json())["yt-dlp"]


def update(client):
    r = client.post("/api/jobs", json={"kind": "yt-dlp-update", "params": {"tool": "yt-dlp"}}, headers=H)
    assert r.status_code == 200, r.get_json()
    return ended(r.get_json()["job"]["id"])


def kept():
    try:
        return sorted(os.listdir(ytdlp_copy.tools_dir()))
    except FileNotFoundError:
        return []


def test_a_system_yt_dlp_is_updated_as_a_copy(system, client, github):
    github.publish("2026.12.12")
    before = open(system, "rb").read()
    t = shown(client)
    assert (t["install"], t["path"], t["version"]) == ("system", system, "2026.11.23")
    assert t["update"] == {"possible": True, "command": None, "reason": None, "job": "yt-dlp-update"}
    job = update(client)
    assert (job["state"], job["message"], job["group"]) == ("done", "yt-dlp 2026.12.12 installed", "yt-dlp")
    own = os.path.join(ytdlp_copy.tools_dir(), "yt-dlp-2026.12.12")
    t = shown(client)
    assert (t["install"], t["path"], t["version"], t["found"]) == ("own", own, "2026.12.12", True)
    assert t["update"]["job"] == "yt-dlp-update"
    assert jobs.tool_path("yt-dlp") == own and kept() == ["yt-dlp-2026.12.12"]
    assert open(system, "rb").read() == before
    # What a job starts is the copy.
    job = ended(jobs.submit("tool-version", {"tool": "yt-dlp"})["id"])
    assert job["result"] == {"version": "2026.12.12"}
    # Nothing newer: said, not downloaded again.
    asked = len(github.fetched())
    job = update(client)
    assert (job["state"], job["message"]) == ("done", "yt-dlp 2026.12.12 is already the newest")
    assert len(github.fetched()) == asked


def test_the_newer_of_the_two_runs_and_the_version_before_is_kept(system, client, github):
    for tag in ("2026.12.12", "2026.12.20", "2026.12.31"):
        github.publish(tag)
        assert update(client)["state"] == "done"
    assert kept() == ["yt-dlp-2026.12.20", "yt-dlp-2026.12.31"]
    fake_tool(os.path.dirname(system), "yt-dlp", "2027.01.05")
    with open(system, "a") as f:                # another size: its version is asked again
        f.write("\n# updated\n")
    assert jobs.tool_path("yt-dlp") == system


def test_a_path_set_in_settings_wins_and_takes_no_copy(system, client, github, tmp_path):
    github.publish("2026.12.12")
    assert update(client)["state"] == "done"
    other = fake_tool(str(tmp_path / "opt"), "yt-dlp", "2026.01.01")
    assert client.post("/api/config", json={"tools": {"yt-dlp": other}}, headers=H).get_json()["ok"]
    t = shown(client)
    assert (t["path"], t["install"], t["update"]["possible"], t["update"]["job"]) == (other, "system", False, "tool-update")
    r = client.post("/api/jobs", json={"kind": "yt-dlp-update", "params": {"tool": "yt-dlp"}}, headers=H)
    assert r.status_code == 400 and "set in Settings" in r.get_json()["error"]


def test_one_in_a_virtualenv_is_still_updated_there(layout, client, github):  # noqa: F811
    assert shown(client)["update"]["job"] == "tool-update"
    r = client.post("/api/jobs", json={"kind": "yt-dlp-update", "params": {"tool": "yt-dlp"}}, headers=H)
    assert r.status_code == 400 and github.asked == []


def test_a_missing_yt_dlp_can_be_installed(layout, client, github):  # noqa: F811
    os.remove(layout["bin"] / "yt-dlp")
    github.publish("2026.12.12")
    t = shown(client)
    assert (t["found"], t["update"]["possible"], t["update"]["job"]) == (False, True, "yt-dlp-update")
    assert update(client)["state"] == "done"
    assert shown(client)["version"] == "2026.12.12"


@pytest.mark.parametrize("release, says", [
    ({"sums": f"{'0' * 64}  yt-dlp\n{'0' * 64}  yt-dlp_linux\n"}, "damaged"),
    ({"sums": "nothing here\n"}, "no checksum"),
    ({"small": program("x", 1), "standalone": program("x", 1)}, "doesn't start"),
    ({"small": program("2020.01.01"), "standalone": program("2020.01.01")}, "doesn't start"),
])
def test_a_bad_release_changes_nothing(system, client, github, release, says):
    github.publish("2026.12.12", **release)
    job = update(client)
    assert job["state"] == "failed" and says in job["message"]
    assert kept() == [] and jobs.tool_path("yt-dlp") == system


@pytest.mark.parametrize("answer, says", [
    (json.dumps({"tag_name": "../../evil"}).encode(), "isn't a version"),
    (b"not json", "makes no sense"),
    (OSError("no route"), "Could not reach GitHub"),
])
def test_an_odd_answer_is_refused(system, client, github, answer, says):
    github.pages[API] = answer
    job = update(client)
    assert job["state"] == "failed" and says in job["message"] and kept() == []


def test_the_standalone_build_when_the_small_one_does_not_run(system, client, github, monkeypatch):
    monkeypatch.setattr(ytdlp.YtDlp, "_assets", lambda self: ["yt-dlp", "yt-dlp_linux"])
    github.publish("2026.12.12", small=program("needs a newer Python", 1))
    assert update(client)["state"] == "done"
    assert github.fetched() == ["yt-dlp", "yt-dlp_linux"]


def test_without_a_copy_nothing_is_started_to_find_yt_dlp(system, monkeypatch):
    monkeypatch.setattr(ytdlp.subprocess, "run", lambda *a, **k: pytest.fail("started a program"))
    assert jobs.tool_path("yt-dlp") == system


def test_an_update_waits_for_a_running_sync(system, client, github):
    github.publish("2026.12.12")
    assert client.post("/api/config", json={"yt-dlp": {"pause": 0}}, headers=H).get_json()["ok"]
    hold = system + ".hold"
    open(hold, "w").close()
    src = client.post("/api/sources", json={"target": "https://www.youtube.com/@someone"}, headers=H).get_json()
    sync_job = client.post(f"/api/sources/{src['source']['id']}/sync", json={}, headers=H).get_json()["job"]
    end = time.time() + 10
    while not runs(system) and time.time() < end:
        time.sleep(0.02)
    job = jobs.submit("yt-dlp-update", {"tool": "yt-dlp"})
    assert jobs.get(job["id"])["state"] == "queued" and github.asked == []
    os.remove(hold)
    assert ended(sync_job["id"])["state"] == "done" and ended(job["id"])["state"] == "done"


class App:
    name, version, auto = "VidVlt", "v0.1.0", True

    def status(self):
        return {"auto": self.auto}


def test_the_daily_check_vidvlt_runs(system, github, tmp_path, monkeypatch):
    """start() is VidVlt's: FeedVlt asks PyPI, when told to (downloaders.latest)."""
    monkeypatch.setenv("PATH", os.path.dirname(system))
    app, github_day = App(), 86400
    y = ytdlp.YtDlp(app, str(tmp_path / "tools"), str(tmp_path / "s.json"))
    github.publish("2026.12.12")
    now = time.time()
    assert y._due(now) and not y.status()["available"]
    y.check()
    assert y.status()["available"] and not y._due(now + 60) and y._due(now + github_day + 60)
    assert ytdlp.YtDlp(app, str(tmp_path / "tools"), str(tmp_path / "s.json")).status()["latest"] == "2026.12.12"
    app.auto = False
    assert not y._due(now + github_day + 60)
    app.auto = True
    os.remove(system)
    assert not y._due(now + github_day + 60) and y.command() == ["yt-dlp", "--no-update"]


@pytest.mark.parametrize("text, key", [
    ("2026.12.12", (2026, 12, 12)), ("2026.12.12.232211\n", (2026, 12, 12, 232211)),
    ("v2026.12.12", None), ("2026.12", None), ("", None), (None, None), ("2026.12.12-x", None),
])
def test_version_key(text, key):
    assert ytdlp.version_key(text) == key
