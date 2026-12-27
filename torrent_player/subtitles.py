"""Subtitle aggregation, SRT->WebVTT conversion, and download.

Stdlib only.  Three jobs:

* :func:`aggregate_subtitles` -- ask every addon client for
  subtitles of one title, merge, dedupe by URL, and order by the
  caller's language preference.  An addon that fails (timeout,
  HTTP error, bad JSON) is skipped, never fatal: subtitles are an
  enhancement, not a playback prerequisite.
* :func:`srt_to_vtt` -- convert SubRip text to WebVTT for players
  (browser/mpv) that prefer VTT.
* :func:`download_subtitle` -- fetch one subtitle file over
  http(s) with a hard size cap; other schemes are rejected before
  any network traffic, and redirects may not leave http(s).
"""
from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request

__all__ = ["aggregate_subtitles", "srt_to_vtt", "download_subtitle"]

# ISO 639-1 -> ISO 639-2, so a preference for "id" matches an
# addon's "ind" (addons send 639-2, users usually type 639-1).
_LANG_ALIASES = {
    "id": "ind", "en": "eng", "ms": "msa", "ar": "ara", "zh": "zho",
    "ja": "jpn", "ko": "kor", "es": "spa", "fr": "fra", "de": "deu",
    "pt": "por", "ru": "rus", "hi": "hin", "th": "tha", "vi": "vie",
    "tl": "tgl", "nl": "nld", "it": "ita", "tr": "tur", "pl": "pol",
    "uk": "ukr", "fa": "fas", "ur": "urd", "bn": "ben", "ta": "tam",
    "te": "tel", "ml": "mal", "mr": "mar", "pa": "pan", "gu": "guj",
    "kn": "kan", "my": "mya", "km": "khm", "lo": "lao", "si": "sin",
    "ne": "nep", "sv": "swe", "da": "dan", "no": "nor", "fi": "fin",
    "cs": "ces", "el": "ell", "he": "heb", "hu": "hun", "ro": "ron",
}
# Bibliographic variants some addons still send.
_LANG_ALIASES.update({
    "may": "msa", "chi": "zho", "fre": "fra", "ger": "deu",
    "dut": "nld", "per": "fas", "cze": "ces", "gre": "ell",
    "rum": "ron", "in": "ind",
})


def _norm_lang(lang) -> str:
    code = str(lang or "").strip().lower()
    return _LANG_ALIASES.get(code, code)


def _subtitle_dict(item) -> dict | None:
    """Normalize a Subtitle model / dict to a plain dict, or None
    if it has no usable URL."""
    if isinstance(item, dict):
        data = dict(item)
    else:
        to_dict = getattr(item, "to_dict", None)
        if callable(to_dict):
            data = dict(to_dict())
        else:
            data = {"id": getattr(item, "id", None),
                    "url": getattr(item, "url", None),
                    "lang": getattr(item, "lang", None)}
    url = data.get("url")
    if not isinstance(url, str) or not url.strip():
        return None
    data["url"] = url.strip()
    data.setdefault("id", data["url"])
    data["lang"] = str(data.get("lang") or "")
    return data


def aggregate_subtitles(clients, type: str, id: str, langs=None,
                        extra=None) -> list[dict]:
    """Merge subtitles from every addon client for one title.

    Each client is asked via ``client.subtitles(type, id,
    extra=extra)`` (the :class:`~torrent_player.addons.AddonClient`
    contract); a client that raises is skipped.  Results are
    deduped by URL (first occurrence wins) and returned as plain
    dicts with at least ``id``/``url``/``lang``.

    ``langs`` is a language preference list, most preferred first
    (``["ind", "eng"]``; 639-1 codes like ``"id"``/``"en"`` match
    addon 639-2 codes).  Preferred languages come first in that
    order, everything else after; within one language the addon
    order is preserved.  Without ``langs``, plain addon order.
    """
    merged: list[dict] = []
    seen: set[str] = set()
    for client in clients or ():
        try:
            items = client.subtitles(type, id, extra=extra)
        except Exception:
            continue  # one broken addon must not sink the rest
        for item in items or ():
            data = _subtitle_dict(item)
            if data is None or data["url"] in seen:
                continue
            seen.add(data["url"])
            merged.append(data)
    if langs:
        rank = {}
        for i, lang in enumerate(langs):
            rank.setdefault(_norm_lang(lang), i)
        # Stable sort: preference rank, then original addon order.
        merged.sort(key=lambda d: rank.get(_norm_lang(d["lang"]),
                                           len(rank)))
    return merged


# ------------------------------------------------------------------ SRT
_TIMING = re.compile(
    r"^\s*(\d{1,2}:\d{2}:\d{2}|\d{1,2}:\d{2})[,.](\d{1,3})\s*-->\s*"
    r"(\d{1,2}:\d{2}:\d{2}|\d{1,2}:\d{2})[,.](\d{1,3})(.*)$")
_OVERRIDE = re.compile(r"\{\\[^}]*\}")  # {\an8} and friends


def _vtt_time(clock: str, millis: str) -> str:
    parts = clock.split(":")
    if len(parts) == 2:  # MM:SS -> 00:MM:SS
        parts = ["00", *parts]
    return ":".join(p.zfill(2) for p in parts) \
        + "." + millis.ljust(3, "0")[:3]


def srt_to_vtt(text: str) -> str:
    """Convert SubRip (SRT) subtitle text to WebVTT.

    Handles a BOM, CRLF/CR line endings, numeric cue indexes
    (dropped), ``MM:SS,mmm`` short timestamps, cue settings after
    the end time (kept), and ``{\\an8}``-style override tags
    (removed -- WebVTT has no equivalent inline form).  Blocks
    without a timing line are skipped.  Text that is already
    WebVTT is returned with normalized line endings.  Empty input
    yields a bare ``WEBVTT`` header.
    """
    if not isinstance(text, str):
        raise TypeError(f"srt_to_vtt expects str, got "
                        f"{type(text).__name__}")
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if text.lstrip().startswith("WEBVTT"):
        return text.strip() + "\n"

    cues: list[str] = []
    for block in re.split(r"\n[ \t]*\n", text.strip()):
        lines = [ln.rstrip() for ln in block.split("\n") if ln.strip()]
        timing_at = next(
            (i for i, ln in enumerate(lines) if _TIMING.match(ln)), None)
        if timing_at is None:
            continue
        m = _TIMING.match(lines[timing_at])
        timing = (f"{_vtt_time(m.group(1), m.group(2))} --> "
                  f"{_vtt_time(m.group(3), m.group(4))}"
                  f"{m.group(5).rstrip()}")
        # A non-numeric line before the timing is a cue identifier;
        # the SRT sequence number is not carried over.
        identifier = [ln for ln in lines[:timing_at]
                      if not ln.strip().isdigit()]
        body = [_OVERRIDE.sub("", ln).strip()
                for ln in lines[timing_at + 1:]]
        body = [ln for ln in body if ln]
        cues.append("\n".join([*identifier, timing, *body]))
    if not cues:
        return "WEBVTT\n"
    return "WEBVTT\n\n" + "\n\n".join(cues) + "\n"


# -------------------------------------------------------------- download
class _HttpOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects that leave http(s) (e.g. to file://)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        scheme = urllib.parse.urlsplit(newurl).scheme
        if scheme not in ("http", "https"):
            raise urllib.error.URLError(
                f"refusing redirect to non-http(s) URL: {newurl!r}")
        return super().redirect_request(req, fp, code, msg,
                                        headers, newurl)


def download_subtitle(url: str, timeout: float = 10,
                      max_bytes: int = 2_000_000) -> bytes:
    """Download one subtitle file, returning its raw bytes.

    Only ``http``/``https`` URLs with a host are accepted
    (``ValueError`` otherwise, before any network traffic).
    The body is capped at ``max_bytes``: a larger response raises
    ``ValueError`` instead of being returned truncated, so a
    hostile or broken server cannot exhaust memory.  HTTP and
    connection failures propagate as ``urllib.error.URLError``
    (``HTTPError`` for non-2xx).
    """
    if not isinstance(url, str):
        raise ValueError(f"subtitle url must be a string: {url!r}")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"subtitle url must be http(s) with a host: "
                         f"{url!r}")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    req = urllib.request.Request(url, headers={
        "Accept": "text/plain, application/x-subrip, text/vtt, */*",
        "User-Agent": "Torra/0.1 (subtitle-download)",
    })
    handlers: list = [_HttpOnlyRedirectHandler()]
    if (parts.hostname or "") in ("127.0.0.1", "::1", "localhost"):
        # Never route loopback through http_proxy / the Windows
        # registry proxy (urllib does, unless NO_PROXY lists it).
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(max_bytes + 1)
    except urllib.error.HTTPError:
        raise
    except ConnectionError as e:
        # Raw reset/abort while reading (WinError 10053/10054) is not
        # wrapped in URLError by urllib; keep the documented type.
        raise urllib.error.URLError(e) from e
    if len(body) > max_bytes:
        raise ValueError(
            f"subtitle at {url} exceeds {max_bytes} bytes")
    return body
