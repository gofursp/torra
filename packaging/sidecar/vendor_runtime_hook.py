"""PyInstaller runtime hook: make the bundled mpv findable.

When the sidecar is built with vendor artifacts (see
packaging/vendor/), the mpv binary is frozen under
``<bundle>/vendor/mpv/`` (Windows/Linux layout) or
``<bundle>/vendor/mpv/mpv.app/Contents/MacOS/`` (macOS). The mpv
adapter locates the player with ``shutil.which("mpv")``, so prepend
the bundled directory to PATH before any app code runs. A system mpv
remains reachable as a fallback if the bundle has none (e.g. Linux,
where no official standalone mpv artifact exists to bundle).

Also exports TORRA_VENDOR_MPV with the absolute bundled path when
found, for diagnostics/future adapter use.
"""
import os
import sys


def _install() -> None:
    base = getattr(sys, "_MEIPASS", None)
    if not base:
        return
    candidates = [
        os.path.join(base, "vendor", "mpv"),
        os.path.join(base, "vendor", "mpv", "mpv.app", "Contents",
                     "MacOS"),
    ]
    exe_names = ("mpv.exe", "mpv") if os.name == "nt" else ("mpv",)
    for directory in candidates:
        for exe in exe_names:
            path = os.path.join(directory, exe)
            if os.path.isfile(path):
                os.environ["TORRA_VENDOR_MPV"] = path
                current = os.environ.get("PATH", "")
                if directory not in current.split(os.pathsep):
                    os.environ["PATH"] = directory + (
                        os.pathsep + current if current else "")
                return


_install()
