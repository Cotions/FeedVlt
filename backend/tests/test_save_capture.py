"""Browser-captured single-post saves (POST /api/save/capture, save_capture.py)."""
import io
import json
import os
import sqlite3

import pytest

from conftest import H
import db
import save
import save_capture


# Minimal valid headers for magic-byte sniffing.
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00"
MP4_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"


def _post_capture(client, meta, files, headers=None):
    data = {"meta": json.dumps(meta) if isinstance(meta, dict) else meta}
    for key, val in files:
        data.setdefault(key, [])
        if isinstance(data[key], list):
            data[key].append(val)
    return client.post(
        "/api/save/capture",
        data=data,
        content_type="multipart/form-data",
        headers=headers or {**H, "Origin": "https://www.instagram.com"},
    )


def test_instagram_single_image_capture_places_indexes_and_remembers(env, client):
    r = _post_capture(
        client,
        {
            "platform": "instagram",
            "id": "CapImg12345",
            "author": "alice",
            "author_id": "42",
            "posted_at": 1717243200,
            "caption": "hello from browser",
        },
        [("file", (io.BytesIO(JPEG_BYTES), "anything.bin"))],
    )
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["have"] is True
    assert body["captured"] is True
    assert body["post"]["id"] == "instagram:CapImg12345"

    conn = db.connect()
    assert "instagram:CapImg12345" in save.saved_posts(conn)
    saved_dir = os.path.join(env["media"], "_saved")
    assert any(n.endswith(".jpg") for n in os.listdir(saved_dir))

    # Second capture of the same shortcode is a no-op returning have=True, captured=False.
    r2 = _post_capture(
        client,
        {"platform": "instagram", "id": "CapImg12345"},
        [("file", (io.BytesIO(JPEG_BYTES), "dup.jpg"))],
    )
    assert r2.status_code == 200
    assert r2.get_json()["have"] is True
    assert r2.get_json()["captured"] is False


def test_instagram_video_with_poster_and_existing_owner_folder(env, client):
    owner_dir = os.path.join(env["media"], "instagram", "bob")
    os.makedirs(owner_dir, exist_ok=True)

    r = _post_capture(
        client,
        {
            "platform": "instagram",
            "id": "CapVid98765",
            "author": "bob",
            "author_id": "99",
            "posted_at": 1717329600,
            "caption": "reel caption",
        },
        [
            ("file", (io.BytesIO(MP4_BYTES), "reel")),
            ("poster_1", (io.BytesIO(JPEG_BYTES), "thumb")),
        ],
    )
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["post"]["id"] == "instagram:CapVid98765"

    files = os.listdir(owner_dir)
    assert any(n.endswith(".mp4") for n in files)
    assert any(n.endswith(".jpg") for n in files)


def test_instagram_carousel_capture(env, client):
    r = _post_capture(
        client,
        {"platform": "instagram", "id": "CapCar54321", "author": "carol", "posted_at": 1717416000},
        [
            ("file", (io.BytesIO(JPEG_BYTES), "slide1")),
            ("file", (io.BytesIO(PNG_BYTES), "slide2")),
            ("file", (io.BytesIO(MP4_BYTES), "slide3")),
        ],
    )
    assert r.status_code == 200
    post_id = r.get_json()["post"]["id"]
    assert post_id == "instagram:CapCar54321"
    detail = client.get("/api/posts/instagram/CapCar54321", headers=H).get_json()
    assert len(detail["media"]) == 3


def test_redgifs_video_capture(env, client):
    r = _post_capture(
        client,
        {
            "platform": "redgifs",
            "id": "SunnyBreezyFox",
            "author": "creator1",
            "posted_at": 1717502400,
            "caption": "nice clip",
            "tags": ["nature", "loop"],
            "likes": 12,
            "views": 340,
        },
        [("file", (io.BytesIO(MP4_BYTES), "video.mp4"))],
        headers={**H, "Origin": "https://www.redgifs.com"},
    )
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["have"] is True
    assert body["captured"] is True
    assert body["post"]["id"] == "redgifs:sunnybreezyfox"

    detail = client.get("/api/posts/redgifs/sunnybreezyfox", headers=H).get_json()
    assert detail["author"]["handle"] == "creator1"
    assert detail["text"] == "nice clip"
    assert len(detail["media"]) == 1


def _media_rows(pid):
    return [dict(r) for r in db.connect().execute(
        "SELECT idx, kind, path, poster_path FROM media WHERE post_id = ? ORDER BY idx", (pid,))]


def _media_files(pid):
    return [os.path.basename(m["path"]) for m in _media_rows(pid)]


def _archive_entries(env):
    path = os.path.join(env["tmp"], "data", "gallery-dl", "archive.sqlite3")
    if not os.path.exists(path):
        return set()
    conn = sqlite3.connect(path)
    try:
        return {row[0] for row in conn.execute("SELECT entry FROM archive")}
    finally:
        conn.close()


def _staging_left(env):
    saving = os.path.join(env["tmp"], "data", "gallery-dl", "saving")
    return [n for n in os.listdir(saving) if n.startswith("cap-")] if os.path.isdir(saving) else []


def test_reddit_gallery_capture(env, client):
    r = _post_capture(
        client,
        {
            "platform": "reddit",
            "id": "1ABC2DE",
            "author": "redditor_99",
            "posted_at": 1717588800,
            "caption": "Cool gallery",
            "media_names": ["firstimg01", "secondimg2"],
        },
        [
            ("file", (io.BytesIO(JPEG_BYTES), "img1")),
            ("file", (io.BytesIO(PNG_BYTES), "img2")),
        ],
        headers={**H, "Origin": "https://www.reddit.com"},
    )
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True and body["captured"] is True
    assert body["post"]["id"] == "reddit:1abc2de"

    detail = client.get("/api/posts/reddit/1abc2de", headers=H).get_json()
    assert detail["author"]["handle"] == "redditor_99"
    assert detail["text"] == "Cool gallery"
    assert detail["posted_at"] == 1717588800
    assert detail["url"] == "https://www.reddit.com/comments/1abc2de"
    # Both files, in the order they were sent.
    assert _media_files("reddit:1abc2de") == ["1abc2de_1.jpg", "1abc2de_2.png"]
    assert [m["kind"] for m in detail["media"]] == ["image", "image"]
    # A new account's folder, as a gallery-dl save of it would use.
    assert os.path.dirname(_media_rows("reddit:1abc2de")[0]["path"]) == os.path.join(env["media"], "reddit", "redditor_99")
    # gallery-dl's archive entries ("{filename}"): a sync of the account skips it.
    assert {"redditfirstimg01", "redditsecondimg2"} <= _archive_entries(env)
    assert _staging_left(env) == []

    # Already saved: answered without writing anything.
    r2 = _post_capture(
        client, {"platform": "reddit", "id": "1abc2de"},
        [("file", (io.BytesIO(JPEG_BYTES), "x"))], headers={**H, "Origin": "https://www.reddit.com"},
    )
    assert r2.status_code == 200 and r2.get_json()["captured"] is False


def test_twitter_video_capture_with_poster(env, client):
    r = _post_capture(
        client,
        {
            "platform": "twitter",
            "id": "1790000000000000123",
            "author": "@x_user",
            "author_id": "998877",
            "posted_at": 1717675200,
            "caption": "tweet text #Loop",
            "tags": ["Loop"],
            "likes": 42,
            "views": 1000,
        },
        [
            ("file", (io.BytesIO(MP4_BYTES), "clip.mp4")),
            ("poster_1", (io.BytesIO(JPEG_BYTES), "thumb")),
        ],
        headers={**H, "Origin": "https://x.com"},
    )
    assert r.status_code == 200
    assert r.get_json()["post"]["id"] == "twitter:1790000000000000123"
    tw = client.get("/api/posts/twitter/1790000000000000123", headers=H).get_json()
    assert tw["author"]["handle"] == "x_user"
    assert tw["author"]["id"] == "998877"
    assert tw["text"] == "tweet text #Loop"
    assert tw["posted_at"] == 1717675200
    assert tw["stats"]["likes"] == 42 and tw["stats"]["views"] == 1000
    assert tw["url"] == "https://x.com/x_user/status/1790000000000000123"
    assert len(tw["media"]) == 1
    video = _media_rows("twitter:1790000000000000123")[0]
    assert video["kind"] == "video"
    assert os.path.basename(video["poster_path"]) == "1790000000000000123_poster.jpg"
    # The tweet's archive entry ("{tweet_id}_{retweet_id}_{num}").
    assert "twitter1790000000000000123_0_1" in _archive_entries(env)


def test_bluesky_capture_reads_handle_and_did(env, client):
    r = _post_capture(
        client,
        {
            "platform": "bluesky",
            "id": "3kxyz234567ab",
            "author": "Alice.bsky.social",
            "author_id": "did:plc:abcdefghijklmnopqrstuvwx",
            "posted_at": 1717761600,
            "caption": "hello sky",
            "media_names": ["bafkreiaaaa", "bafkreibbbb"],
        },
        [
            ("file", (io.BytesIO(JPEG_BYTES), "p1")),
            ("file", (io.BytesIO(PNG_BYTES), "p2")),
        ],
        headers={**H, "Origin": "https://bsky.app"},
    )
    assert r.status_code == 200
    assert r.get_json()["post"]["id"] == "bluesky:3kxyz234567ab"
    bs = client.get("/api/posts/bluesky/3kxyz234567ab", headers=H).get_json()
    assert bs["author"]["handle"] == "alice.bsky.social"
    assert bs["author"]["id"] == "did:plc:abcdefghijklmnopqrstuvwx"
    assert bs["text"] == "hello sky"
    assert bs["posted_at"] == 1717761600
    assert bs["url"] == "https://bsky.app/profile/alice.bsky.social/post/3kxyz234567ab"
    assert _media_files("bluesky:3kxyz234567ab") == ["3kxyz234567ab_1.jpg", "3kxyz234567ab_2.png"]
    assert {"blueskybafkreiaaaa", "blueskybafkreibbbb"} <= _archive_entries(env)


@pytest.mark.parametrize("platform,author,author_id", [
    ("reddit", "..", None),
    ("reddit", "../../etc", None),
    ("twitter", "a/b", "12ab"),
    ("twitter", "x" * 21, "-1"),
    ("bluesky", "did:plc:abcdefghijklmnopqrstuvwx", "did:evil:x"),
    ("bluesky", "../..", "did:plc:short"),
    ("bluesky", "a" * 254, None),
    ("redgifs", "..", None),
])
def test_capture_drops_unsafe_authors(env, client, platform, author, author_id):
    meta = save_capture.parse_meta({
        "platform": platform, "id": VALID_IDS[platform], "author": author, "author_id": author_id,
        "media_names": ["../evil", ".hidden", "ok_name"],
    })
    assert meta["author"] is None
    assert meta["author_id"] is None
    assert meta["media_names"] == [None, None, "ok_name"]


VALID_IDS = {"reddit": "1abc2de", "twitter": "1790000000000000123", "bluesky": "3kxyz234567ab",
             "redgifs": "sunnybreezyfox"}


@pytest.mark.parametrize("platform", ["reddit", "twitter", "bluesky"])
@pytest.mark.parametrize("bad_id", ["../x", "1abc/2de", "", "a" * 300, "1abc2de\n"])
def test_capture_rejects_unsafe_ids(env, client, platform, bad_id):
    r = _post_capture(client, {"platform": platform, "id": bad_id}, [("file", (io.BytesIO(JPEG_BYTES), "x"))])
    assert r.status_code == 400
    assert "invalid" in r.get_json()["error"]


@pytest.mark.parametrize("platform", ["reddit", "twitter", "bluesky", "redgifs"])
def test_failed_capture_leaves_nothing(env, client, platform):
    # The second file is not media: nothing is placed, indexed or left staged.
    files = [
        ("file", (io.BytesIO(MP4_BYTES if platform == "redgifs" else JPEG_BYTES), "a")),
        ("file", (io.BytesIO(b"<html><script>alert(1)</script></html>" + b" " * 64), "b.jpg")),
    ]
    if platform == "redgifs":
        files = [("file", (io.BytesIO(b"#!/bin/sh\necho hi" + b" " * 64), "v.mp4"))]
    r = _post_capture(client, {"platform": platform, "id": VALID_IDS[platform], "author": "someone"}, files)
    assert r.status_code == 400
    assert "unsupported media" in r.get_json()["error"]
    assert _staging_left(env) == []
    assert not any(files for _, _, files in os.walk(env["media"]))
    pid = f"{platform}:{save_capture.PLATFORMS[platform]['normalize_id'](VALID_IDS[platform])}"
    assert save.have_id(db.connect(), pid) is None


def test_oversized_upload_is_refused_and_cleaned(env, client, monkeypatch):
    monkeypatch.setattr(save_capture, "MAX_FILE_BYTES", 100)
    monkeypatch.setattr(save_capture, "CHUNK_SIZE", 32)
    big = JPEG_BYTES + b"\0" * 500
    r = _post_capture(client, {"platform": "bluesky", "id": "3kxyz234567ab"}, [("file", (io.BytesIO(big), "big"))])
    assert r.status_code == 400
    assert "size limit" in r.get_json()["error"]
    assert _staging_left(env) == []
    assert not any(files for _, _, files in os.walk(env["media"]))


def test_too_many_files_refused(env, client):
    files = [("file", (io.BytesIO(JPEG_BYTES), f"f{i}")) for i in range(save_capture.MAX_FILES + 1)]
    r = _post_capture(client, {"platform": "reddit", "id": "1abc2de"}, files)
    assert r.status_code == 400
    assert "at most" in r.get_json()["error"]


def test_video_poster_never_replaces_its_video(env, client):
    # A "poster" that is itself a video is dropped, not written over the video.
    for platform, pid in (("instagram", "CapVidPoster1"), ("twitter", "1790000000000000999")):
        r = _post_capture(
            client,
            {"platform": platform, "id": pid, "author": "vidowner"},
            [
                ("file", (io.BytesIO(MP4_BYTES), "v")),
                ("poster_1", (io.BytesIO(b"\x1a\x45\xdf\xa3" + b"\0" * 32), "p")),
            ],
        )
        assert r.status_code == 200, r.get_json()
        detail = client.get(f"/api/posts/{platform}/{pid}", headers=H).get_json()
        assert len(detail["media"]) == 1
        video = _media_rows(f"{platform}:{pid}")[0]
        assert video["kind"] == "video" and not video.get("poster_path")
        with open(video["path"], "rb") as f:
            assert f.read() == MP4_BYTES


def test_capture_rejects_bad_inputs_and_spoofed_files(env, client):
    # Unsupported platform
    r = _post_capture(
        client,
        {"platform": "tiktok", "id": "1234567890"},
        [("file", (io.BytesIO(MP4_BYTES), "v.mp4"))],
    )
    assert r.status_code == 400
    assert r.get_json()["ok"] is False

    # Invalid shortcode
    r = _post_capture(
        client,
        {"platform": "instagram", "id": "../etc/passwd"},
        [("file", (io.BytesIO(JPEG_BYTES), "x.jpg"))],
    )
    assert r.status_code == 400

    # Spoofed non-media bytes named .jpg
    r = _post_capture(
        client,
        {"platform": "instagram", "id": "Spoof12345"},
        [("file", (io.BytesIO(b"<html><script>alert(1)</script></html>"), "fake.jpg"))],
    )
    assert r.status_code == 400
    assert "unsupported media" in r.get_json()["error"]

    # Missing files
    r = _post_capture(client, {"platform": "instagram", "id": "NoFile12345"}, [])
    assert r.status_code == 400


def test_capture_poster_that_is_a_video_never_replaces_the_video(env, client):
    """A poster_<n> is written only when it is an image: one sniffed as a
    video used to be written over its video's own file and then removed,
    leaving the post without its video."""
    owner_dir = os.path.join(env["media"], "instagram", "dave")
    os.makedirs(owner_dir, exist_ok=True)
    video = MP4_BYTES + b"the real video"
    r = _post_capture(
        client,
        {"platform": "instagram", "id": "CapPst24680", "author": "dave", "posted_at": 1717329600},
        [
            ("file", (io.BytesIO(video), "reel")),
            ("poster_1", (io.BytesIO(MP4_BYTES + b"not a poster"), "thumb")),
            ("poster_99", (io.BytesIO(JPEG_BYTES), "stray")),
        ],
    )
    assert r.status_code == 200, r.get_json()
    mp4s = [n for n in os.listdir(owner_dir) if n.endswith(".mp4")]
    assert len(mp4s) == 1
    with open(os.path.join(owner_dir, mp4s[0]), "rb") as f:
        assert f.read() == video
    assert not [n for n in os.listdir(owner_dir) if n.endswith(".jpg")]


def test_capture_body_and_parts_are_capped_before_anything_is_spooled(env, client, monkeypatch):
    """Werkzeug spools every part of a multipart body to a temp file before
    the route runs: the request's size and its number of parts are capped
    (413, JSON), and nothing is saved."""
    import save_capture
    monkeypatch.setattr(save_capture, "MAX_BODY_BYTES", 4096)
    r = _post_capture(
        client,
        {"platform": "instagram", "id": "CapBig13579"},
        [("file", (io.BytesIO(JPEG_BYTES + b"\0" * 10_000), "big.jpg"))],
    )
    assert r.status_code == 413
    assert r.get_json() == {"ok": False, "error": "the request body is too large"}
    assert "instagram:CapBig13579" not in save.saved_posts(db.connect())

    monkeypatch.setattr(save_capture, "MAX_BODY_BYTES", 10 * 1024 * 1024)
    monkeypatch.setattr(save_capture, "MAX_PARTS", 4)
    r = _post_capture(
        client,
        {"platform": "instagram", "id": "CapMany1357"},
        [("file", (io.BytesIO(JPEG_BYTES), f"{i}.jpg")) for i in range(6)],
    )
    assert r.status_code == 413
    assert "instagram:CapMany1357" not in save.saved_posts(db.connect())


def test_every_other_request_body_is_capped(env, client, monkeypatch):
    """A JSON body (or an avatar) past MAX_BODY is a JSON 413 before a route
    reads it, never held in memory whole."""
    import app as app_module
    assert app_module.app.config["MAX_CONTENT_LENGTH"] == app_module.MAX_BODY == 64 * 1024 * 1024
    monkeypatch.setitem(app_module.app.config, "MAX_CONTENT_LENGTH", 1024)
    r = client.post("/api/saved", data=json.dumps({"ids": ["instagram:x" * 200]}),
                    content_type="application/json", headers=H)
    assert r.status_code == 413
    assert r.get_json()["ok"] is False


def test_capture_takes_a_body_past_the_global_cap(env, client, monkeypatch):
    """The 64 MB cap on every other request does not apply to a capture: its
    own MAX_BODY_BYTES is the limit there."""
    import app as app_module
    monkeypatch.setitem(app_module.app.config, "MAX_CONTENT_LENGTH", 1024)
    r = _post_capture(
        client,
        {"platform": "instagram", "id": "CapLarge2468"},
        [("file", (io.BytesIO(JPEG_BYTES + b"\0" * 10_000), "large.jpg"))],
    )
    assert r.status_code == 200, r.get_json()
    assert "instagram:CapLarge2468" in save.saved_posts(db.connect())


# ---------------------------------------------------------------------------
# JSON URL-based capture (streaming directly from allowlisted HTTPS CDNs)
# ---------------------------------------------------------------------------

class _FakeSocket:
    def __init__(self, raw_response, sent_log):
        self._buf = raw_response
        self._sent = sent_log
        self.closed = False

    def settimeout(self, _t):
        pass

    def sendall(self, data):
        self._sent.append(data.decode("latin-1"))

    def recv(self, n):
        if not self._buf:
            return b""
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def close(self):
        self.closed = True


def _http_resp(status, body=b"", headers=None):
    hdrs = {"Content-Length": str(len(body))} if headers is None else dict(headers)
    head = f"HTTP/1.1 {status} OK\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
    return head.encode("latin-1") + body


def _chunked_body(parts):
    return b"".join(f"{len(p):x}\r\n".encode("ascii") + p + b"\r\n" for p in parts) + b"0\r\n\r\n"


def _make_fetcher(routes, ips=None):
    """Build a MediaFetcher backed by in-memory HTTP responses keyed by
    ``(host, target)``; records every raw HTTP request sent."""
    sent = []
    addr_map = ips or {}

    def resolve(host, port, _timeout):
        ip = addr_map.get(host, "93.184.216.34")
        return [(2, (ip, port))]

    sockets = []

    def connect(_family, sockaddr, _timeout):
        return _FakeSocket(b"", sent)

    def wrap(_sock, host):
        class _RoutingSock(_FakeSocket):
            def sendall(self, data):
                req = data.decode("latin-1")
                sent.append((host, req))
                target = req.split(" ", 2)[1]
                raw = routes.get((host, target))
                if raw is None:
                    raw = _http_resp(404, b"not found")
                self._buf = raw
        s = _RoutingSock(b"", sent)
        sockets.append(s)
        return s

    fetcher = save_capture.MediaFetcher(resolve=resolve, connect=connect, wrap=wrap)
    return fetcher, sent, sockets


def _post_url_capture(client, meta, media, headers=None):
    return client.post(
        "/api/save/capture",
        json={"meta": meta, "media": media},
        headers=headers or {**H, "Origin": "https://www.instagram.com"},
    )


def test_url_capture_instagram_video_and_poster_streams_and_skips_dup(env, client, monkeypatch):
    owner_dir = os.path.join(env["media"], "instagram", "eve")
    os.makedirs(owner_dir, exist_ok=True)
    fetcher, sent, sockets = _make_fetcher({
        ("scontent-iad3-1.cdninstagram.com", "/v/reel.mp4?token=abc%3D1"): _http_resp(200, MP4_BYTES),
        ("scontent-iad3-1.cdninstagram.com", "/v/thumb.jpg"): _http_resp(200, JPEG_BYTES),
    })
    monkeypatch.setattr(save_capture, "MEDIA_FETCHER", fetcher)

    r = _post_url_capture(
        client,
        {"platform": "instagram", "id": "UrlCap12345", "author": "eve", "author_id": "77", "posted_at": 1717329600},
        [{"url": "https://scontent-iad3-1.cdninstagram.com/v/reel.mp4?token=abc%3D1",
          "poster": "https://scontent-iad3-1.cdninstagram.com/v/thumb.jpg"}],
    )
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["ok"] is True and body["have"] is True and body["captured"] is True
    assert body["post"]["id"] == "instagram:UrlCap12345"
    assert len(sent) == 2
    assert all(s.closed for s in sockets)
    files = os.listdir(owner_dir)
    assert any(n.endswith(".mp4") for n in files)
    assert any(n.endswith(".jpg") for n in files)

    # Duplicate capture answers immediately with zero outbound network calls.
    sent.clear()
    r2 = _post_url_capture(
        client,
        {"platform": "instagram", "id": "UrlCap12345"},
        [{"url": "https://scontent-iad3-1.cdninstagram.com/v/reel.mp4?token=abc%3D1"}],
    )
    assert r2.status_code == 200
    assert r2.get_json()["captured"] is False
    assert sent == []


def test_url_capture_chunked_redirect_and_redgifs_referer(env, client, monkeypatch):
    fetcher, sent, _ = _make_fetcher({
        ("media.redgifs.com", "/OldClip.mp4"): _http_resp(
            302, b"", {"Location": "https://thumbs4.redgifs.com/RealClip.mp4"},
        ),
        ("thumbs4.redgifs.com", "/RealClip.mp4"): _http_resp(
            200, _chunked_body([MP4_BYTES[:12], MP4_BYTES[12:]]), {"Transfer-Encoding": "chunked"},
        ),
    })
    monkeypatch.setattr(save_capture, "MEDIA_FETCHER", fetcher)

    r = _post_url_capture(
        client,
        {"platform": "redgifs", "id": "ChunkyRedFox", "author": "creator2", "posted_at": 1717502400},
        [{"url": "https://media.redgifs.com/OldClip.mp4"}],
        headers={**H, "Origin": "https://www.redgifs.com"},
    )
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["post"]["id"] == "redgifs:chunkyredfox"
    assert len(sent) == 2
    assert "Referer: https://www.redgifs.com/\r\n" in sent[0][1]
    assert "Referer: https://www.redgifs.com/\r\n" in sent[1][1]


def test_url_capture_twitter_carousel_with_poster(env, client, monkeypatch):
    fetcher, _, _ = _make_fetcher({
        ("pbs.twimg.com", "/media/AAA.jpg?name=orig"): _http_resp(200, JPEG_BYTES),
        ("video.twimg.com", "/high.mp4"): _http_resp(200, MP4_BYTES),
        ("pbs.twimg.com", "/thumb/BBB.jpg"): _http_resp(200, PNG_BYTES),
    })
    monkeypatch.setattr(save_capture, "MEDIA_FETCHER", fetcher)

    r = _post_url_capture(
        client,
        {"platform": "twitter", "id": "1790000000000000555", "author": "x_user", "posted_at": 1717675200},
        [
            {"url": "https://pbs.twimg.com/media/AAA.jpg?name=orig"},
            {"url": "https://video.twimg.com/high.mp4", "poster": "https://pbs.twimg.com/thumb/BBB.jpg"},
        ],
        headers={**H, "Origin": "https://x.com"},
    )
    assert r.status_code == 200, r.get_json()
    rows = _media_rows("twitter:1790000000000000555")
    assert [row["kind"] for row in rows] == ["image", "video"]
    assert os.path.basename(rows[1]["poster_path"]) == "1790000000000000555_2_poster.png"


@pytest.mark.parametrize("platform,bad_url", [
    ("instagram", "http://scontent.cdninstagram.com/v.mp4"),
    ("instagram", "https://scontent.cdninstagram.com:8443/v.mp4"),
    ("instagram", "https://user:pass@scontent.cdninstagram.com/v.mp4"),
    ("instagram", "https://evilcdninstagram.com/v.mp4"),
    ("instagram", "https://cdninstagram.com/v.mp4"),
    ("instagram", "https://i.redd.it/abc.jpg"),
    ("instagram", "https://127.0.0.1/v.mp4"),
    ("reddit", "https://evil.i.redd.it/abc.jpg"),
    ("twitter", "https://evil.twimg.com/v.mp4"),
    ("bluesky", "https://bsky.app/img.jpg"),
])
def test_url_capture_rejects_disallowed_urls_before_network(env, client, monkeypatch, platform, bad_url):
    called = []
    fetcher, _, _ = _make_fetcher({})
    fetcher.resolve = lambda *a: called.append(a) or []
    monkeypatch.setattr(save_capture, "MEDIA_FETCHER", fetcher)

    pid = "UrlBad12345" if platform == "instagram" else VALID_IDS[platform]
    r = _post_url_capture(client, {"platform": platform, "id": pid}, [{"url": bad_url}])
    assert r.status_code == 400
    assert called == []


@pytest.mark.parametrize("bad_ip", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1"])
def test_url_capture_blocks_non_public_ips(env, client, monkeypatch, bad_ip):
    fetcher, sent, _ = _make_fetcher(
        {("i.redd.it", "/abc.jpg"): _http_resp(200, JPEG_BYTES)},
        ips={"i.redd.it": bad_ip},
    )
    monkeypatch.setattr(save_capture, "MEDIA_FETCHER", fetcher)

    r = _post_url_capture(
        client,
        {"platform": "reddit", "id": "1abc2de"},
        [{"url": "https://i.redd.it/abc.jpg"}],
        headers={**H, "Origin": "https://www.reddit.com"},
    )
    assert r.status_code == 400
    assert "not public" in r.get_json()["error"]
    assert sent == []


def test_url_capture_blocks_redirect_off_allowlist_and_cleans_up(env, client, monkeypatch):
    fetcher, _, _ = _make_fetcher({
        ("scontent.cdninstagram.com", "/v.mp4"): _http_resp(
            302, b"", {"Location": "https://evil.example/v.mp4"},
        ),
    })
    monkeypatch.setattr(save_capture, "MEDIA_FETCHER", fetcher)

    r = _post_url_capture(
        client,
        {"platform": "instagram", "id": "UrlRedir123"},
        [{"url": "https://scontent.cdninstagram.com/v.mp4"}],
    )
    assert r.status_code == 400
    assert "disallowed media host" in r.get_json()["error"]
    assert not any(files for _, _, files in os.walk(env["media"]))


def test_url_capture_enforces_size_limit_and_rejects_non_media(env, client, monkeypatch):
    fetcher, _, _ = _make_fetcher({
        ("cdn.bsky.app", "/img/big.jpg"): _http_resp(200, JPEG_BYTES + b"\0" * 500),
        ("cdn.bsky.app", "/img/html.jpg"): _http_resp(200, b"<html>not an image</html>"),
    })
    fetcher.max_bytes = 100
    monkeypatch.setattr(save_capture, "MEDIA_FETCHER", fetcher)

    r_big = _post_url_capture(
        client,
        {"platform": "bluesky", "id": "3kxyz234567ab"},
        [{"url": "https://cdn.bsky.app/img/big.jpg"}],
        headers={**H, "Origin": "https://bsky.app"},
    )
    assert r_big.status_code == 400
    assert "size limit" in r_big.get_json()["error"]

    fetcher.max_bytes = save_capture.MAX_FILE_BYTES
    r_html = _post_url_capture(
        client,
        {"platform": "bluesky", "id": "3kxyz234567ab"},
        [{"url": "https://cdn.bsky.app/img/html.jpg"}],
        headers={**H, "Origin": "https://bsky.app"},
    )
    assert r_html.status_code == 400
    assert "unsupported media" in r_html.get_json()["error"]
    assert _staging_left(env) == []
