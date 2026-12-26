"""Tests for bounded concurrency and deduplication in thumbs.py."""
import threading
import time

from PIL import Image

import thumbs


def _make_jpeg(path, size=(1600, 1200)):
    img = Image.new("RGB", size, (40, 120, 200))
    img.save(path, "JPEG", quality=90)


def test_thumb_for_deduplicates_concurrent_requests(tmp_path, monkeypatch):
    src = tmp_path / "photo.jpg"
    _make_jpeg(src)
    data_dir = str(tmp_path / "data")
    row = {"path": str(src), "kind": "image", "poster_path": None}

    calls = 0
    calls_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()
    real_save = thumbs._save_image

    def slow_save(s, out):
        nonlocal calls
        with calls_lock:
            calls += 1
        entered.set()
        release.wait(timeout=5)
        return real_save(s, out)

    monkeypatch.setattr(thumbs, "_save_image", slow_save)

    results = []

    def worker():
        results.append(thumbs.thumb_for(data_dir, row))

    t1 = threading.Thread(target=worker)
    t1.start()
    assert entered.wait(timeout=5)

    others = [threading.Thread(target=worker) for _ in range(4)]
    for t in others:
        t.start()
    time.sleep(0.05)
    release.set()

    t1.join(timeout=5)
    for t in others:
        t.join(timeout=5)

    assert calls == 1
    assert len(results) == 5
    assert len(set(results)) == 1 and results[0] is not None


def test_thumb_for_bounds_parallel_workers(tmp_path, monkeypatch):
    data_dir = str(tmp_path / "data")
    rows = []
    for i in range(6):
        p = tmp_path / f"img_{i}.jpg"
        _make_jpeg(p, size=(800, 600))
        rows.append({"path": str(p), "kind": "image", "poster_path": None})

    monkeypatch.setattr(thumbs, "_sem", threading.Semaphore(2))
    active = 0
    peak = 0
    lock = threading.Lock()
    real_save = thumbs._save_image

    def tracked_save(s, out):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.05)
            return real_save(s, out)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(thumbs, "_save_image", tracked_save)

    threads = [threading.Thread(target=thumbs.thumb_for, args=(data_dir, r)) for r in rows]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert peak <= 2
    for r in rows:
        out = thumbs.cached(data_dir, r)
        assert out is not None
        with Image.open(out) as im:
            assert im.width <= thumbs.WIDTH
            assert im.height <= thumbs.MAX_HEIGHT
