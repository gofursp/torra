"""Example local addon: public-domain films catalog.

Demonstrates the full addon protocol (manifest, catalog with
search/genre/skip extras, meta, stream, subtitles) with data that
needs no account and no scraping.  Run it with:

    python3 -m torrent_player.example_addon [--port 7000]

then point an AddonClient (or any Stremio-style client) at the
printed manifest URL.

Stream URLs are placeholders on example.invalid, except Nosferatu,
which points at a real Internet Archive file (item
``Nosferatu_most_complete_version_93_mins.``, file
``Nosferatu_1922_Symphony_of_Horror_512kb.mp4``).  Replace the
placeholders with real sources -- e.g. ``Stream(info_hash=...)``
from a torrent index -- to make the catalog playable end to end.
Public-domain status below is the US status; restorations and
modern scores can carry separate rights.
"""
from __future__ import annotations

import argparse

from .addons import (AddonRouter, AddonServer, Catalog, CatalogExtra,
                     Manifest, Meta, Resource, Stream, Subtitle)

ID_PREFIX = "torra-pd:"

MANIFEST = Manifest(
    id="org.torra.example.public-domain",
    version="0.1.0",
    name="Torra Public Domain Films (example)",
    description="Example addon: classic public-domain films.",
    resources=[
        "catalog",
        Resource("meta", types=["movie"], id_prefixes=[ID_PREFIX]),
        Resource("stream", types=["movie"], id_prefixes=[ID_PREFIX]),
        Resource("subtitles", types=["movie"], id_prefixes=[ID_PREFIX]),
    ],
    types=["movie"],
    id_prefixes=[ID_PREFIX],
    catalogs=[Catalog(
        type="movie", id="public-domain", name="Public Domain Films",
        extra=[
            CatalogExtra("search"),
            CatalogExtra("genre", options=[
                "Horror", "Comedy", "Drama", "Film-Noir", "Romance",
                "Sci-Fi", "Thriller"]),
            CatalogExtra("skip"),
        ],
    )],
)

# id slug, title, year, director, genres, runtime, one-line synopsis
_FILMS = [
    ("nosferatu-1922", "Nosferatu", "1922", ["F. W. Murnau"],
     ["Horror", "Drama"], "94 min",
     "A vampire count brings plague and dread to a German town."),
    ("the-cabinet-of-dr-caligari-1920", "The Cabinet of Dr. Caligari",
     "1920", ["Robert Wiene"], ["Horror", "Thriller"], "67 min",
     "A hypnotist's somnambulist is blamed for a string of murders."),
    ("night-of-the-living-dead-1968", "Night of the Living Dead",
     "1968", ["George A. Romero"], ["Horror", "Thriller"], "96 min",
     "Strangers barricade a farmhouse against the reanimated dead."),
    ("charade-1963", "Charade", "1963", ["Stanley Donen"],
     ["Romance", "Thriller", "Comedy"], "113 min",
     "A widow in Paris is hunted for her late husband's stolen loot."),
    ("plan-9-from-outer-space-1959", "Plan 9 from Outer Space",
     "1959", ["Edward D. Wood Jr."], ["Sci-Fi", "Horror"], "79 min",
     "Aliens raise the dead to stop humanity's doomsday weapon."),
    ("house-on-haunted-hill-1959", "House on Haunted Hill", "1959",
     ["William Castle"], ["Horror", "Thriller"], "75 min",
     "Five guests are offered $10,000 to survive a night in a "
     "haunted mansion."),
    ("detour-1945", "Detour", "1945", ["Edgar G. Ulmer"],
     ["Film-Noir", "Drama"], "68 min",
     "A hitchhiking pianist's ride west turns into a noir trap."),
    ("his-girl-friday-1940", "His Girl Friday", "1940",
     ["Howard Hawks"], ["Comedy", "Romance"], "92 min",
     "A newspaper editor schemes to keep his star reporter -- and "
     "ex-wife -- from remarrying."),
]

FILMS: list[Meta] = [
    Meta(id=ID_PREFIX + slug, type="movie", name=title,
         release_info=year, director=director, genres=genres,
         runtime=runtime, description=synopsis)
    for slug, title, year, director, genres, runtime, synopsis in _FILMS
]
_BY_ID = {film.id: film for film in FILMS}

_NOSFERATU_URL = (
    "https://archive.org/download/"
    "Nosferatu_most_complete_version_93_mins./"
    "Nosferatu_1922_Symphony_of_Horror_512kb.mp4")


def _streams_for(film: Meta) -> list[Stream]:
    if film.id == ID_PREFIX + "nosferatu-1922":
        return [Stream(
            name="Internet Archive",
            title=f"{film.name} ({film.release_info}) - 512kb MP4",
            url=_NOSFERATU_URL)]
    slug = film.id[len(ID_PREFIX):]
    return [Stream(
        name="Example placeholder",
        title=f"{film.name} ({film.release_info}) - placeholder, "
              f"replace with a real source",
        url=f"https://example.invalid/public-domain/{slug}.mp4")]


def build_router() -> AddonRouter:
    router = AddonRouter(MANIFEST)

    @router.catalog("movie", "public-domain")
    def public_domain(extra: dict) -> list[Meta]:
        films = FILMS
        search = (extra.get("search") or "").strip().lower()
        if search:
            films = [f for f in films if search in f.name.lower()]
        genre = (extra.get("genre") or "").strip().lower()
        if genre:
            films = [f for f in films
                     if genre in (g.lower() for g in f.genres)]
        try:
            skip = max(0, int(extra.get("skip") or 0))
        except ValueError:
            skip = 0
        return films[skip:]

    @router.meta()
    def meta(type: str, id: str) -> Meta | None:
        if type != "movie":
            return None
        return _BY_ID.get(id)

    @router.stream()
    def stream(type: str, id: str) -> list[Stream]:
        film = _BY_ID.get(id) if type == "movie" else None
        return _streams_for(film) if film else []

    @router.subtitles()
    def subtitles(type: str, id: str, extra: dict) -> list[Subtitle]:
        film = _BY_ID.get(id) if type == "movie" else None
        if not film:
            return []
        slug = film.id[len(ID_PREFIX):]
        # Placeholder entry showing the shape; no real subtitle file.
        return [Subtitle(
            id=f"{slug}-eng-example", lang="eng",
            url=f"https://example.invalid/subtitles/{slug}.en.srt")]

    return router


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Serve the Torra example public-domain addon.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7000)
    args = parser.parse_args(argv)
    server = AddonServer(build_router(), host=args.host, port=args.port)
    print(f"Example addon manifest: {server.manifest_url}")
    print("Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()


if __name__ == "__main__":
    main()
