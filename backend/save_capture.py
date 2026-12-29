"""Save one post captured directly from the browser (userscript).

When the user clicks Save on a post the browser has already loaded, the
userscript sends either the post's metadata and captured CDN URLs (JSON —
the backend streams them directly from strict per-platform HTTPS CDN hosts
without invoking instaloader/gallery-dl or pumping large video blobs through
the userscript manager), or multipart/form-data media uploads. Every file is
checked by magic bytes and placed into the exact same folder, naming,
metadata, archive, and indexing pipeline as save.py / save_tools.py.

Instagram posts are written as instaloader writes them; RedGifs, Reddit, X
and Bluesky posts as gallery-dl does (a ``<file>.<ext>.json`` per file), so
the same parsers read them.

Unsupported platforms or failed browser captures fall back to POST /api/save
(instaloader / gallery-dl / yt-dlp) on the client.
"""
import contextlib
import json
import lzma
import os
import re
import socket
import ssl
import time
from urllib.parse import quote, urljoin, urlsplit

import biofetch
import config
import db
import people
import save
import save_tools
import scanner
import sources

MAX_FILES = 20
MAX_FILE_BYTES = 250 * 1024 * 1024             # 250 MB per uploaded file
MAX_BODY_BYTES = 1024 * 1024 * 1024            # 1 GB for the whole request, every part
MAX_PARTS = 2 * MAX_FILES + 8                  # meta, the files and a poster each, a little slack
MAX_CAPTION = 10_000
MAX_TAGS = 100
CHUNK_SIZE = 64 * 1024
MEDIA_URL_MAX = 4096
FETCH_TIMEOUT = 60                             # seconds per CDN media file
CAPTURE_TIMEOUT = 180                          # seconds for every file + poster in one capture
MAX_REDIRECTS = 3
MEDIA_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:136.0) Gecko/20100101 Firefox/136.0"

# Strict per-platform HTTPS CDN hosts for URL-based capture (no cookies, no
# site API endpoints, no redirects off the platform's own CDN hosts).
MEDIA_HOSTS = {
    "instagram": {"suffixes": ("cdninstagram.com", "fbcdn.net")},
    "redgifs": {"suffixes": ("redgifs.com",), "referer": "https://www.redgifs.com/"},
    "reddit": {"exact": frozenset({"i.redd.it"})},
    "twitter": {"exact": frozenset({"pbs.twimg.com", "video.twimg.com"})},
    "bluesky": {"exact": frozenset({"cdn.bsky.app"})},
}

_AUTHOR_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,80}", re.ASCII)
_HANDLE_RE = re.compile(r"[A-Za-z0-9._-]{1,64}", re.ASCII)
# Per-platform author handles and ids. Anything that does not match is
# dropped (the post is still saved, under no author), never used in a path.
_REDDIT_HANDLE_RE = re.compile(r"[A-Za-z0-9_-]{1,20}", re.ASCII)
_X_HANDLE_RE = re.compile(r"[A-Za-z0-9_]{1,20}", re.ASCII)
_BSKY_DID_RE = re.compile(r"did:(?:plc:[a-z2-7]{24}|web:[a-z0-9.-]{1,253})", re.ASCII)
_HANDLES = {
    "reddit": _REDDIT_HANDLE_RE,
    "twitter": _X_HANDLE_RE,
}
_AUTHOR_IDS = {
    "twitter": save_tools.ID_RE,
    "bluesky": _BSKY_DID_RE,
}
# A media item's own name on the site (a reddit image's, a bluesky blob's
# CID): gallery-dl's "filename", which its archive entries for those
# categories are made of, so a later sync skips the captured post.
_MEDIA_NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}", re.ASCII)


class BadCapture(ValueError):
    """Invalid capture metadata or media upload (400)."""


def sniff_media(head):
    """Return (extension, kind) from the leading bytes of a media file, or None.
    Client-supplied filenames and Content-Types are never trusted."""
    if not isinstance(head, (bytes, bytearray)) or len(head) < 12:
        return None
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg", "image"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp", "image"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif", "image"
    if head[4:8] == b"ftyp":
        return "mp4", "video"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm", "video"
    return None


def _opt_int(value, *, minimum=0):
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    n = int(value)
    return n if n >= minimum else None


def _opt_str(value, *, max_len=MAX_CAPTION):
    if not isinstance(value, str):
        return ""
    return value[:max_len]


def _opt_tags(value):
    if not isinstance(value, list):
        return []
    out = []
    for item in value[:MAX_TAGS]:
        if isinstance(item, str):
            t = item.strip().lstrip("#")[:100]
            if t:
                out.append(t)
    return out


def _clean_author(platform, value):
    if not isinstance(value, str):
        return None
    handle = value.strip().lstrip("@")
    if not handle:
        return None
    if platform == "instagram":
        return handle.lower() if sources._HANDLE_RE.fullmatch(handle) else None
    if platform == "bluesky":
        # A domain handle (alice.bsky.social), never a DID: that is author_id.
        handle = handle.lower()
        ok = save_tools.BSKY_HANDLE_RE.fullmatch(handle) and not handle.startswith("did:")
        return handle if ok else None
    if handle.startswith("."):                 # "..", ".hidden": never a name to make a folder of
        return None
    return handle if _HANDLES.get(platform, _HANDLE_RE).fullmatch(handle) else None


def _clean_author_id(platform, value):
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        value = str(value)
    if not isinstance(value, str):
        return None
    v = value.strip()
    return v if _AUTHOR_IDS.get(platform, _AUTHOR_ID_RE).fullmatch(v) else None


def _media_names(value):
    """Optional per-file site names, in upload order; None for any that is
    missing or not a plain name."""
    if not isinstance(value, list):
        return []
    return [v if isinstance(v, str) and _MEDIA_NAME_RE.fullmatch(v) else None for v in value[:MAX_FILES]]


def parse_meta(raw):
    """Validate and normalize the JSON metadata sent alongside captured files."""
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except ValueError as e:
            raise BadCapture("meta must be valid JSON") from e
    elif isinstance(raw, dict):
        data = raw
    else:
        raise BadCapture("meta is required")
    if not isinstance(data, dict):
        raise BadCapture("meta must be a JSON object")

    platform = data.get("platform")
    if platform not in PLATFORMS:
        raise BadCapture(f"unsupported capture platform (supported: {', '.join(sorted(PLATFORMS))})")
    spec = PLATFORMS[platform]

    raw_id = data.get("id")
    if not isinstance(raw_id, str) or not spec["id_valid"](raw_id):
        raise BadCapture(f"invalid {platform} post id")
    post_id = spec["normalize_id"](raw_id)

    posted_at = _opt_int(data.get("posted_at"), minimum=1)
    if posted_at is None:
        posted_at = int(time.time())

    return {
        "platform": platform,
        "id": post_id,
        "author": _clean_author(platform, data.get("author")),
        "author_id": _clean_author_id(platform, data.get("author_id")),
        "posted_at": posted_at,
        "caption": _opt_str(data.get("caption")),
        "tags": _opt_tags(data.get("tags")),
        "likes": _opt_int(data.get("likes")),
        "views": _opt_int(data.get("views")),
        "media_names": _media_names(data.get("media_names")),
    }


def _write_upload(stream, dst, kinds=None, *, max_bytes=None):
    """Stream an uploaded or fetched file to ``dst``, checking magic bytes
    and size limit. Returns (ext, kind, size). ``kinds``: the kinds accepted;
    a file of another kind is not written and None is returned (a poster that
    is not a picture must never land on its video's name)."""
    limit = MAX_FILE_BYTES if max_bytes is None else max_bytes
    head = stream.read(CHUNK_SIZE)
    if not head:
        raise BadCapture("empty media file")
    sniffed = sniff_media(head)
    if sniffed is None:
        raise BadCapture("unsupported media file (expected image or video)")
    ext, kind = sniffed
    if kinds is not None and kind not in kinds:
        return None
    final_path = f"{dst}.{ext}"
    total = 0
    try:
        with open(final_path, "wb") as f:
            chunk = head
            while chunk:
                total += len(chunk)
                if total > limit:
                    raise BadCapture("media file exceeds size limit")
                f.write(chunk)
                chunk = stream.read(CHUNK_SIZE)
    except Exception:
        try:
            os.remove(final_path)
        except OSError:
            pass
        raise
    return ext, kind, total


def _media_host(name):
    """Lowercase ASCII domain name (IDNA-encoded), no trailing dot; None for
    IP literals, empty labels, or invalid hostnames."""
    name = (name or "").lower()
    if name.endswith("."):
        name = name[:-1]
    try:
        name = name.encode("idna").decode("ascii").lower()
    except (UnicodeError, ValueError):
        return None
    return name if biofetch._HOST_RE.fullmatch(name) else None


def check_media_url(platform, text):
    """Validate a captured CDN media URL for ``platform``. Returns
    ``(host, request_target, normalized_url)`` or raises BadCapture."""
    spec = MEDIA_HOSTS.get(platform)
    if spec is None:
        raise BadCapture(f"unsupported capture platform: {platform}")
    if not isinstance(text, str) or not text.strip():
        raise BadCapture("media url is required")
    text = text.strip()
    if len(text) > MEDIA_URL_MAX:
        raise BadCapture("media url is too long")
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or c == "\\" for c in text):
        raise BadCapture("media url has spaces or control characters")
    try:
        u = urlsplit(text)
        port = u.port
    except ValueError as e:
        raise BadCapture("invalid media url") from e
    if u.scheme.lower() != "https":
        raise BadCapture("media url must use https")
    if "@" in u.netloc:
        raise BadCapture("media url must not contain credentials")
    if port not in (None, biofetch.PORT):
        raise BadCapture("media url must use port 443")
    host = _media_host(u.hostname)
    if not host:
        raise BadCapture("invalid media host")
    exact = spec.get("exact", ())
    suffixes = spec.get("suffixes", ())
    if host not in exact and not any(host.endswith("." + s) for s in suffixes):
        raise BadCapture(f"disallowed media host for {platform}: {host}")
    path = u.path or "/"
    target = quote(path, safe=biofetch._SAFE) + (f"?{quote(u.query, safe=biofetch._SAFE + '?')}" if u.query else "")
    return host, target, f"https://{host}{target}"


class _HttpBodyStream:
    """File-like streaming reader over an HTTP/1.1 response body on a TLS
    socket, supporting Content-Length, Transfer-Encoding: chunked, and EOF
    framing without buffering the full file in RAM."""

    def __init__(self, sock, reader, *, content_length=None, chunked=False, max_bytes=MAX_FILE_BYTES, budget=None):
        self._sock = sock
        self._r = reader
        self._content_length = content_length
        self._chunked = chunked
        self._max_bytes = max_bytes
        self._budget = budget
        self._read_total = 0
        self._chunk_rem = 0
        self._done = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()

    def close(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _charge(self, n):
        self._read_total += n
        if self._read_total > self._max_bytes:
            raise BadCapture("media file exceeds size limit")
        if self._budget is not None:
            self._budget[0] -= n
            if self._budget[0] < 0:
                raise BadCapture("captured post exceeds total size limit")

    def _raw_read(self, limit):
        if not self._r.buf and not self._r.eof:
            self._r._more()
        if not self._r.buf:
            return b""
        take = min(limit, len(self._r.buf))
        out, self._r.buf = self._r.buf[:take], self._r.buf[take:]
        return out

    def read(self, size=CHUNK_SIZE):
        if self._done or size <= 0:
            return b""
        try:
            if self._chunked:
                return self._read_chunked(size)
            if self._content_length is not None:
                rem = self._content_length - self._read_total
                if rem <= 0:
                    self._done = True
                    return b""
                chunk = self._raw_read(min(size, rem))
                if not chunk:
                    raise BadCapture("media download cut short")
                self._charge(len(chunk))
                if self._read_total >= self._content_length:
                    self._done = True
                return chunk
            chunk = self._raw_read(size)
            if not chunk:
                self._done = True
                return b""
            self._charge(len(chunk))
            return chunk
        except (biofetch._Late, socket.timeout) as e:
            raise BadCapture("media download timed out") from e
        except biofetch.Refused as e:
            raise BadCapture(str(e)) from e
        except ssl.SSLError as e:
            raise BadCapture(f"TLS error while reading media: {e}") from e
        except OSError as e:
            raise BadCapture(f"network error while reading media: {e.strerror or type(e).__name__}") from e

    def _read_chunked(self, size):
        if self._chunk_rem == 0:
            line = self._r.line(1024)
            n = line.split(b";", 1)[0].strip()
            if not n or not re.fullmatch(rb"[0-9A-Fa-f]{1,8}", n):
                raise BadCapture("malformed chunked media response")
            self._chunk_rem = int(n, 16)
            if self._chunk_rem == 0:
                for _ in range(biofetch.HEADERS_MAX + 1):
                    if not self._r.line(biofetch.HEAD_MAX):
                        self._done = True
                        return b""
                raise BadCapture("malformed chunked media trailers")
        chunk = self._raw_read(min(size, self._chunk_rem))
        if not chunk:
            raise BadCapture("media download cut short")
        self._chunk_rem -= len(chunk)
        self._charge(len(chunk))
        if self._chunk_rem == 0:
            if self._r.exactly(2) != b"\r\n":
                raise BadCapture("malformed chunked media response")
        return chunk


class MediaFetcher:
    """Streams captured media directly from allowlisted HTTPS CDN hosts.
    Uses the same DNS-pinned, public-IP-only, TLS-verified socket primitives
    as biofetch.Fetcher so tests can swap ``resolve``/``connect``/``wrap``
    without opening real sockets."""

    def __init__(self, resolve=biofetch.system_resolve, connect=biofetch.system_connect,
                 wrap=biofetch.system_wrap, clock=time.monotonic,
                 timeout=FETCH_TIMEOUT, max_redirects=MAX_REDIRECTS, max_bytes=MAX_FILE_BYTES):
        self.resolve, self.connect, self.wrap, self.clock = resolve, connect, wrap, clock
        self.timeout, self.max_redirects, self.max_bytes = timeout, max_redirects, max_bytes

    def _addresses(self, host, deadline):
        found = self.resolve(host, biofetch.PORT, deadline - self.clock())
        if not found:
            raise BadCapture(f"no address found for {host}")
        for _, sockaddr in found:
            if not biofetch.public(sockaddr[0]):
                raise BadCapture(f"media host address is not public ({sockaddr[0]})")
        return found

    def _head(self, r):
        used = 0
        line = r.line(biofetch.HEAD_MAX)
        used += len(line)
        m = re.fullmatch(rb"HTTP/1\.[01] (\d{3})(?: .*)?", line)
        if m is None:
            raise BadCapture("media host answer is not HTTP")
        status, headers = int(m.group(1)), {}
        for _ in range(biofetch.HEADERS_MAX + 1):
            line = r.line(biofetch.HEAD_MAX - used)
            used += len(line) + 2
            if not line:
                return status, headers
            name, sep, value = line.partition(b":")
            if not sep or not name.strip() or name != name.strip():
                raise BadCapture("media host answer is malformed")
            name = name.decode("latin-1").lower()
            value = value.strip().decode("latin-1")
            if name in headers and name in ("content-length", "location", "content-type", "transfer-encoding",
                                            "content-encoding") and headers[name] != value:
                raise BadCapture("media host answer is malformed")
            headers[name] = value
        raise BadCapture("media host answer has too many headers")

    def open(self, platform, url, *, deadline=None, max_bytes=None, budget=None):
        """Open a streaming HTTP/1.1 GET to ``url`` (checking allowlist,
        public IPs, TLS, and up to ``max_redirects`` redirects). Returns an
        ``_HttpBodyStream`` context manager or raises BadCapture."""
        file_cap = self.max_bytes if max_bytes is None else min(max_bytes, self.max_bytes)
        file_deadline = self.clock() + self.timeout
        end = min(deadline, file_deadline) if deadline is not None else file_deadline
        host, target, current_url = check_media_url(platform, url)
        referer = MEDIA_HOSTS[platform].get("referer")

        for hop in range(self.max_redirects + 1):
            tls = None
            try:
                if end - self.clock() <= 0:
                    raise biofetch._Late()
                found = self._addresses(host, end)
                sock, err = None, None
                for family, sockaddr in found:
                    left = end - self.clock()
                    if left <= 0:
                        raise biofetch._Late()
                    try:
                        sock = self.connect(family, sockaddr, left)
                        break
                    except OSError as e:
                        err = e
                if sock is None:
                    raise err
                try:
                    left = end - self.clock()
                    if left <= 0:
                        raise biofetch._Late()
                    sock.settimeout(left)
                    tls = self.wrap(sock, host)
                except BaseException:
                    sock.close()
                    raise

                hdrs = [
                    f"GET {target} HTTP/1.1",
                    f"Host: {host}",
                    f"User-Agent: {MEDIA_USER_AGENT}",
                    "Accept: */*",
                    "Accept-Encoding: identity",
                ]
                if referer:
                    hdrs.append(f"Referer: {referer}")
                hdrs.append("Connection: close")
                req = ("\r\n".join(hdrs) + "\r\n\r\n").encode("ascii")
                left = end - self.clock()
                if left <= 0:
                    raise biofetch._Late()
                tls.settimeout(left)
                tls.sendall(req)

                reader = biofetch._Reader(tls, end, self.clock)
                status, headers = self._head(reader)
                if status in biofetch.REDIRECTS:
                    location = headers.get("location")
                    tls.close()
                    tls = None
                    if not location:
                        raise BadCapture(f"media host answered {status} without Location")
                    if hop == self.max_redirects:
                        raise BadCapture("too many media redirects")
                    host, target, current_url = check_media_url(platform, urljoin(current_url, location))
                    continue

                if not 200 <= status < 300:
                    raise BadCapture(f"media host answered {status}")
                if headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
                    raise BadCapture("compressed media response refused")
                te = headers.get("transfer-encoding", "").strip().lower()
                if te and te != "chunked":
                    raise BadCapture("unsupported transfer encoding from media host")
                content_length = None
                if not te and "content-length" in headers:
                    raw_len = headers["content-length"]
                    if not re.fullmatch(r"[0-9]{1,15}", raw_len):
                        raise BadCapture("malformed Content-Length from media host")
                    content_length = int(raw_len)
                    if content_length > file_cap:
                        raise BadCapture("media file exceeds size limit")
                    if budget is not None and content_length > budget[0]:
                        raise BadCapture("captured post exceeds total size limit")

                stream = _HttpBodyStream(
                    tls, reader, content_length=content_length, chunked=(te == "chunked"),
                    max_bytes=file_cap, budget=budget,
                )
                tls = None                     # ownership transferred to stream
                return stream
            except BadCapture:
                raise
            except (biofetch._Late, socket.timeout) as e:
                raise BadCapture("media download timed out") from e
            except biofetch.Refused as e:
                raise BadCapture(str(e)) from e
            except ssl.SSLCertVerificationError as e:
                raise BadCapture(f"{host}'s certificate is not valid") from e
            except ssl.SSLError as e:
                raise BadCapture(f"could not establish TLS to {host}") from e
            except OSError as e:
                raise BadCapture(f"could not reach {host}: {e.strerror or type(e).__name__}") from e
            finally:
                if tls is not None:
                    try:
                        tls.close()
                    except OSError:
                        pass

        raise BadCapture("too many media redirects")


MEDIA_FETCHER = MediaFetcher()                 # tests replace it


def _stage_and_place_instagram(meta, items, cfg, roots):
    code = meta["id"]
    stage = save.staging(f"cap-{code}", cfg)
    save._clear(stage)
    config.make_private_dir(stage)
    notes = []
    pid = f"instagram:{code}"
    had = bool(db.saved_ids(db.connect(), [pid]))
    try:
        saved_items = []
        multi = len(items) > 1
        for idx, (open_main, open_poster) in enumerate(items, 1):
            stem = os.path.join(stage, f"{code}_{idx}" if multi else code)
            with open_main() as stream:
                ext, kind, _ = _write_upload(stream, stem)
            saved_items.append((idx, ext, kind))
            if kind == "video" and open_poster is not None:
                try:
                    with open_poster() as p_stream:
                        _write_upload(p_stream, stem, kinds=("image",))
                except BadCapture:
                    pass                       # the poster is optional

        is_video = any(k == "video" for _, _, k in saved_items)
        typename = "GraphSidecar" if multi else ("GraphVideo" if is_video else "GraphImage")
        owner = {}
        if meta["author_id"]:
            owner["id"] = meta["author_id"]
        if meta["author"]:
            owner["username"] = meta["author"]
        node = {
            "__typename": typename,
            "shortcode": code,
            "id": code,
            "is_video": is_video,
            "taken_at_timestamp": meta["posted_at"],
            "owner": owner,
            "edge_media_to_caption": (
                {"edges": [{"node": {"text": meta["caption"]}}]} if meta["caption"] else {"edges": []}
            ),
        }
        payload = {"instaloader": {"node_type": "Post", "version": "capture"}, "node": node}
        with lzma.open(os.path.join(stage, f"{code}.json.xz"), "wt", encoding="utf-8") as f:
            json.dump(payload, f)

        folder, key = save._place(code, stage, roots, notes.append)
    finally:
        save._clear(stage)

    for text in notes:
        print(f"[capture] instagram:{code}: {text}")
    if not folder:
        raise BadCapture("could not place captured post")

    scanner.index_dirs(roots, [folder], new=True)
    conn = db.connect()
    post = save.have(conn, code)
    if post and not had:
        save.remember(conn, pid)
    return post


def _stage_and_place_gallery_dl(platform, meta, items, cfg, roots, build_doc, poster_type=None,
                                site_names=False):
    """Write the items with gallery-dl-style ``<file>.<ext>.json`` sidecars
    (``build_doc``) into a private saving folder, then place and index them
    as save_tools does a gallery-dl save. ``poster_type``: the file "type"
    the category's parser reads as a video's thumbnail (posters are dropped
    where it has none). ``site_names``: the sidecars' "filename" is the
    file's name on the site when meta gives one (media_names). The saving
    folder is removed whatever happens."""
    pid = meta["id"]
    stage = os.path.join(cfg["data_directory"], "gallery-dl", "saving", f"cap-{platform}-{pid}")
    save._clear(stage)
    config.make_private_dir(stage)
    notes = []
    names = (meta.get("media_names") or []) if site_names else []
    try:
        multi = len(items) > 1
        for idx, (open_main, open_poster) in enumerate(items, 1):
            stem_name = f"{pid}_{idx}" if multi else pid
            stem = os.path.join(stage, stem_name)
            with open_main() as stream:
                ext, kind, _ = _write_upload(stream, stem)
            site_name = names[idx - 1] if idx <= len(names) else None
            doc = build_doc(meta, site_name or stem_name, ext, idx)
            with open(os.path.join(stage, f"{stem_name}.{ext}.json"), "w", encoding="utf-8") as f:
                json.dump(doc, f)
            if poster_type and kind == "video" and open_poster is not None:
                # Sorts right after its video (same num, longer name).
                p_stem = f"{stem_name}_poster"
                try:
                    with open_poster() as p_stream:
                        written = _write_upload(p_stream, os.path.join(stage, p_stem), kinds=("image",))
                except BadCapture:
                    written = None             # the poster is optional
                if written is None:
                    continue
                p_ext = written[0]
                p_doc = build_doc(meta, p_stem, p_ext, idx)
                p_doc["type"] = poster_type
                with open(os.path.join(stage, f"{p_stem}.{p_ext}.json"), "w", encoding="utf-8") as f:
                    json.dump(p_doc, f)

        folder, entries, full_pid = save_tools._place({"platform": platform, "id": pid}, stage, roots, notes.append)
    finally:
        save._clear(stage)

    for text in notes:
        print(f"[capture] {platform}:{pid}: {text}")
    if not folder or not full_pid:
        raise BadCapture("could not place captured post")

    scanner.index_dirs(roots, [folder], new=True)
    conn = db.connect()
    save_tools.record(conn, full_pid, entries)
    return save.have_id(conn, full_pid)


def _redgifs_doc(meta, stem, ext, idx):
    doc = {
        "category": "redgifs",
        "subcategory": "watch",
        "id": meta["id"],
        "userName": meta["author"] or "",
        "description": meta["caption"],
        "createDate": meta["posted_at"],
        "tags": meta["tags"],
        "num": idx,
        "filename": stem,
        "extension": ext,
    }
    if meta["likes"] is not None:
        doc["likes"] = meta["likes"]
    if meta["views"] is not None:
        doc["views"] = meta["views"]
    return doc


def _reddit_doc(meta, stem, ext, idx):
    return {
        "category": "reddit",
        "subcategory": "submission",
        "id": meta["id"],
        "author": meta["author"] or "",
        "title": meta["caption"],
        "date": meta["posted_at"],
        "num": idx,
        "filename": stem,
        "extension": ext,
    }


def _twitter_doc(meta, stem, ext, idx):
    author = {}
    if meta["author_id"]:
        author["id"] = meta["author_id"]
    if meta["author"]:
        author["name"] = meta["author"]
    doc = {
        "category": "twitter",
        "subcategory": "tweet",
        "tweet_id": meta["id"],
        "retweet_id": 0,                       # an original tweet, as gallery-dl writes one
        "author": author,
        "content": meta["caption"],
        "date": meta["posted_at"],
        "hashtags": meta["tags"],
        "num": idx,
        "filename": stem,
        "extension": ext,
    }
    if meta["likes"] is not None:
        doc["favorite_count"] = meta["likes"]
    if meta["views"] is not None:
        doc["view_count"] = meta["views"]
    return doc


def _bluesky_doc(meta, stem, ext, idx):
    author = {}
    if meta["author_id"]:
        author["did"] = meta["author_id"]
    if meta["author"]:
        author["handle"] = meta["author"]
    return {
        "category": "bluesky",
        "subcategory": "post",
        "post_id": meta["id"],
        "author": author,
        "text": meta["caption"],
        "date": meta["posted_at"],
        "num": idx,
        "filename": stem,
        "extension": ext,
    }


def _gallery_dl_spec(platform, id_re, build_doc, *, lower=True, single_only=False, poster_type=None,
                     site_names=False):
    norm = (lambda s: s.lower()) if lower else (lambda s: s)
    return {
        "id_valid": lambda s: isinstance(s, str) and id_re.fullmatch(norm(s)) is not None,
        "normalize_id": norm,
        "have": lambda conn, pid: save.have_id(conn, f"{platform}:{pid}"),
        "place": lambda meta, items, cfg, roots: _stage_and_place_gallery_dl(
            platform, meta, items[:1] if single_only else items, cfg, roots, build_doc, poster_type,
            site_names,
        ),
    }


PLATFORMS = {
    "instagram": {
        "id_valid": save.valid_shortcode,
        "normalize_id": lambda s: s,
        "have": lambda conn, pid: save.have(conn, pid),
        "place": _stage_and_place_instagram,
    },
    "redgifs": _gallery_dl_spec("redgifs", save_tools.REDGIFS_ID_RE, _redgifs_doc, single_only=True),
    "reddit": _gallery_dl_spec("reddit", save_tools.REDDIT_ID_RE, _reddit_doc, site_names=True),
    "twitter": _gallery_dl_spec("twitter", save_tools.ID_RE, _twitter_doc, lower=False, poster_type="preview"),
    "bluesky": _gallery_dl_spec("bluesky", save_tools.BSKY_ID_RE, _bluesky_doc, site_names=True),
}


def ingest(raw_meta, uploads, posters=None):
    """Validate and save one browser-captured post from multipart uploads.
    Returns (post, already_had)."""
    meta = parse_meta(raw_meta)
    cfg = config.load()
    roots = cfg["media_roots"]
    if not roots:
        raise BadCapture("add a media root in Settings first")

    spec = PLATFORMS[meta["platform"]]
    existing = spec["have"](db.connect(), meta["id"])
    if existing is not None:
        return existing, True

    if not uploads:
        raise BadCapture("at least one media file is required")
    if len(uploads) > MAX_FILES:
        raise BadCapture(f"at most {MAX_FILES} media files per post")

    posters = posters or {}
    items = []
    for idx, upload in enumerate(uploads, 1):
        poster = posters.get(idx)
        open_main = lambda u=upload: contextlib.nullcontext(u.stream)
        open_poster = (lambda p=poster: contextlib.nullcontext(p.stream)) if poster is not None else None
        items.append((open_main, open_poster))

    post = spec["place"](meta, items, cfg, roots)
    if post is None:
        raise BadCapture("captured post was not indexed")
    return post, False


def ingest_urls(raw_meta, raw_media, *, fetcher=None):
    """Validate and save one browser-captured post by streaming its media
    directly from allowlisted HTTPS CDN URLs. Returns (post, already_had)."""
    meta = parse_meta(raw_meta)
    cfg = config.load()
    roots = cfg["media_roots"]
    if not roots:
        raise BadCapture("add a media root in Settings first")

    spec = PLATFORMS[meta["platform"]]
    existing = spec["have"](db.connect(), meta["id"])
    if existing is not None:
        return existing, True

    if not isinstance(raw_media, list) or not raw_media:
        raise BadCapture("at least one media item is required")
    if len(raw_media) > MAX_FILES:
        raise BadCapture(f"at most {MAX_FILES} media files per post")

    platform = meta["platform"]
    validated = []
    for entry in raw_media:
        if not isinstance(entry, dict):
            raise BadCapture("each media entry must be an object")
        _, _, url = check_media_url(platform, entry.get("url"))
        poster_url = None
        if entry.get("poster") is not None:
            _, _, poster_url = check_media_url(platform, entry.get("poster"))
        validated.append((url, poster_url))

    active_fetcher = fetcher or MEDIA_FETCHER
    deadline = active_fetcher.clock() + CAPTURE_TIMEOUT
    budget = [MAX_BODY_BYTES]
    items = []
    for url, poster_url in validated:
        open_main = lambda u=url: active_fetcher.open(platform, u, deadline=deadline, budget=budget)
        open_poster = (
            (lambda p=poster_url: active_fetcher.open(platform, p, deadline=deadline, budget=budget))
            if poster_url is not None else None
        )
        items.append((open_main, open_poster))

    post = spec["place"](meta, items, cfg, roots)
    if post is None:
        raise BadCapture("captured post was not indexed")
    return post, False
