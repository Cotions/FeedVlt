# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec: the Flask backend, its native part (native/, Rust), the
# built React UI (its fonts are in frontend/dist/assets) and the userscript
# in one self-contained executable.
# Built by ./bundle.sh. The downloaders and ffmpeg are not in it: they stay
# separate programs, found on PATH or set in Settings.
import os
import subprocess

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))


def describe():
    """The last release and what came after it: v0.2.0-5-g1a2b3c4. The updater
    compares it with the newest release, so a local build isn't offered an
    older one. A release build has its tag stamped in and ignores this."""
    try:
        return subprocess.run(
            ["git", "-C", ROOT, "describe", "--tags", "--match", "v[0-9]*", "--dirty"],
            capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


VERSION_FILE = os.path.join(workpath, "VERSION")
os.makedirs(workpath, exist_ok=True)
with open(VERSION_FILE, "w", encoding="utf-8") as f:
    f.write(describe() + "\n")

# (in the repo, folder in the bundle): config.static_dir() and
# config.bundled() look for the second one (backend/tests/test_frozen.py).
datas = [
    (os.path.join(ROOT, "frontend", "dist"), "static"),
    (os.path.join(ROOT, "userscript", "feedvlt.user.js"), "userscript"),
    # native.py: the front server and the dHash library (bundle.sh builds them).
    (os.path.join(ROOT, "native", "target", "release", "feedvlt-front"), "native"),
    (os.path.join(ROOT, "native", "target", "release", "libfeedvlt_native.so"), "native"),
    (VERSION_FILE, "."),
]

a = Analysis(
    [os.path.join(ROOT, "backend", "app.py")],
    pathex=[os.path.join(ROOT, "backend")],
    binaries=[],
    datas=datas,
    hiddenimports=[
        # Pillow opens a file with whichever plugin knows its format and
        # imports them by name (PIL.Image.init): thumbs.FORMATS, and the two
        # the JPEG one reaches for (a multi-picture file, EXIF).
        "PIL.Image",
        "PIL._imaging",
        "PIL.JpegImagePlugin",
        "PIL.PngImagePlugin",
        "PIL.WebPImagePlugin",
        "PIL.GifImagePlugin",
        "PIL.AvifImagePlugin",
        "PIL.MpoImagePlugin",
        "PIL.TiffImagePlugin",
    ],
    excludes=["tkinter", "matplotlib", "numpy", "pytest", "PIL.ImageTk", "PIL.ImageQt"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    name="feedvlt",
    console=True,
    strip=False,
    upx=False,
    icon=None,
)
