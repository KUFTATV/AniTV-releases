"""Build the compact AniList -> Kitsu/IMDb/TVDB mapping file bundled in the TV app (CLAUDE.md §6).

The TV never parses the big datasets. This script downloads them, builds the index with the same
rules the legacy middleware used (`middleware/animetv_middleware/mapping.py`: parse_manami,
parse_fribb, build_index, apply_override, copied here so the script stands alone), and writes:

  <out>/anime-mapping.tsv.gzip one row per AniList id, sorted (format below). Not ".gz": the Android build
                               strips that suffix from assets and stores the file decompressed.
  <out>/mapping-meta.json      schema, generation time, entry counts, sha256 of the .gz
  <out>/anime-titles.tsv.gzip  the local search index (CLAUDE.md §6, 0.8.3), format below
  <golden> (optional)          resolve() results for a deterministic sample, checked by the Kotlin tests

File format (UTF-8 text, gzip, mtime 0 so identical input gives identical bytes):
  line 1:  #animetv-mapping<TAB>1
  rows:    anilist_id  kitsu_id  kitsu_episode_offset  imdb_id  tvdb_season  tvdb_episode_offset  is_movie
           empty field = null; is_movie is 0/1.

Title index (same gzip rules):
  line 1:  #animetv-titles<TAB>1
  rows:    anilist_id  format  year  score  title  synonym...
           one row per anime-offline-database entry with an AniList id (adult tags left out), plus the shows
           AniList lists from Spring 2026 on (that database was archived in July 2026), sorted by id;
           format = TV|MOVIE|OVA|ONA|SPECIAL or empty; score = mean score x 10, 0-100, empty if unknown;
           title = the database's main (romaji) title; synonyms = Latin-script ones only (the TV keyboard
           types a-z and 0-9), deduplicated, at most MAX_SYNONYMS. Tabs and newlines in titles become spaces.

An id the sources no longer map keeps the mapping of the previous output (<out>/anime-mapping.tsv.gzip): Fribb
sometimes drops a link for a while. To really remove one, set it to null in overrides.json.

Stdlib only. Run in Docker (no local Python needed), from the repo root:
  docker run --rm -v "$PWD:/repo" -w /repo python:3.12-slim python -I tools/mapping/build_mapping.py
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import random
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

MANAMI_URL = ("https://github.com/manami-project/anime-offline-database/releases/latest/download/"
              "anime-offline-database-minified.json")
FRIBB_URL = "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json"
ANILIST_URL = "https://graphql.anilist.co"
ANILIST_PAUSE_S = 2.2  # AniList allows 30 requests a minute
ANILIST_MAX_PAGES = 100  # AniList serves at most 5,000 results per query
ANILIST_FIRST_SEASON = (2026, 1)  # Spring 2026: the last season anime-offline-database saw complete is Winter 2026
SEASONS = ("WINTER", "SPRING", "SUMMER", "FALL")
SCHEMA = 1
HEADER = f"#animetv-mapping\t{SCHEMA}"
MIN_ENTRIES = 1000
TITLES_HEADER = "#animetv-titles\t1"
MAX_SYNONYMS = 8
ADULT_TAGS = {"hentai"}
FORMATS = {"TV", "MOVIE", "OVA", "ONA", "SPECIAL"}
USER_AGENT = "AnimeTV-mapping-builder/1"

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT = ROOT / "tv-app" / "app" / "src" / "main" / "assets" / "mapping"
DEFAULT_GOLDEN = ROOT / "tv-app" / "app" / "src" / "test" / "resources" / "mapping" / "golden.json"
DEFAULT_OVERRIDES = Path(__file__).resolve().parent / "overrides.json"

_ANILIST = re.compile(r"^https?://(?:www\.)?anilist\.co/anime/(\d+)", re.I)
_KITSU = re.compile(r"^https?://(?:www\.)?kitsu\.(?:app|io)/anime/(\d+)", re.I)
_IMDB = re.compile(r"^tt\d+$")


# ---------------------------------------------------------------- legacy rules (verbatim port)

@dataclass(frozen=True)
class Mapping:
    anilist_id: int
    kitsu_id: int
    kitsu_episode_offset: int = 0
    imdb_id: str | None = None
    tvdb_season: int | None = None
    tvdb_episode_offset: int = 0
    is_movie: bool = False
    source: str = "manami"


def _int(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def _imdb(v: Any) -> str | None:
    if isinstance(v, list):
        v = next((x for x in v if isinstance(x, str) and _IMDB.match(x)), None)
    return v if isinstance(v, str) and _IMDB.match(v) else None


def parse_manami(doc: Any) -> dict[int, tuple[int, bool]]:
    out: dict[int, tuple[int, bool]] = {}
    entries = doc.get("data") if isinstance(doc, dict) else None
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        anilist: list[int] = []
        kitsu: list[int] = []
        for src in entry.get("sources") or []:
            if not isinstance(src, str):
                continue
            if m := _ANILIST.match(src):
                anilist.append(int(m.group(1)))
            elif m := _KITSU.match(src):
                kitsu.append(int(m.group(1)))
        if not anilist or not kitsu:
            continue
        is_movie = str(entry.get("type", "")).upper() == "MOVIE"
        for a in anilist:
            out.setdefault(a, (kitsu[0], is_movie))
    return out


def parse_fribb(doc: Any) -> dict[int, dict[str, Any]]:
    out: dict[int, dict[str, Any]] = {}
    for entry in doc if isinstance(doc, list) else []:
        if not isinstance(entry, dict):
            continue
        a = _int(entry.get("anilist_id"))
        if a is None:
            continue
        raw_season, raw_offset = entry.get("season"), entry.get("episode_offset")
        season: dict[str, Any] = raw_season if isinstance(raw_season, dict) else {}
        offset: dict[str, Any] = raw_offset if isinstance(raw_offset, dict) else {}
        rec = {
            "kitsu_id": _int(entry.get("kitsu_id")),
            "imdb_id": _imdb(entry.get("imdb_id")),
            "tvdb_season": _int(season.get("tvdb")),
            "tvdb_episode_offset": _int(offset.get("tvdb")) or 0,
            "is_movie": str(entry.get("type", "")).upper() == "MOVIE",
        }
        prev = out.get(a)
        if prev is None or sum(v is not None for v in rec.values()) > sum(v is not None for v in prev.values()):
            out[a] = rec
    return out


def apply_override(anilist_id: int, base: Mapping | None, o: dict[str, Any]) -> Mapping | None:
    kitsu = _int(o.get("kitsu_id")) or (base.kitsu_id if base else None)
    if kitsu is None:
        return base

    def pick(key: str, current: Any, conv: Callable[[Any], Any]) -> Any:
        return conv(o[key]) if key in o else current

    return Mapping(
        anilist_id=anilist_id, kitsu_id=kitsu,
        kitsu_episode_offset=pick("kitsu_episode_offset", base.kitsu_episode_offset if base else 0,
                                  lambda v: _int(v) or 0),
        imdb_id=pick("imdb_id", base.imdb_id if base else None, _imdb),
        tvdb_season=pick("season", base.tvdb_season if base else None, _int),
        tvdb_episode_offset=pick("episode_offset", base.tvdb_episode_offset if base else 0, lambda v: _int(v) or 0),
        is_movie=pick("is_movie", base.is_movie if base else False, bool),
        source="override")


def build_index(manami: dict[int, tuple[int, bool]], fribb: dict[int, dict[str, Any]],
                overrides: dict[str, Any] | None = None) -> dict[int, Mapping]:
    index: dict[int, Mapping] = {}
    for a in set(manami) | set(fribb):
        f = fribb.get(a, {})
        if a in manami:
            kitsu, is_movie = manami[a]
            source = "manami"
        elif f.get("kitsu_id"):
            kitsu, is_movie = int(f["kitsu_id"]), bool(f.get("is_movie"))
            source = "fribb"
        else:
            continue
        index[a] = Mapping(anilist_id=a, kitsu_id=kitsu, imdb_id=f.get("imdb_id"),
                           tvdb_season=f.get("tvdb_season"), tvdb_episode_offset=int(f.get("tvdb_episode_offset") or 0),
                           is_movie=is_movie or bool(f.get("is_movie")), source=source)
    for key, o in (overrides or {}).items():
        aid = _int(key)
        if aid is not None and o is None:
            index.pop(aid, None)
            continue
        if aid is not None and isinstance(o, dict) and (m := apply_override(aid, index.get(aid), o)) is not None:
            index[aid] = m
    return index


def resolve(index: dict[int, Mapping], anilist_id: int, episode: int) -> dict[str, Any] | None:
    m = index.get(anilist_id)
    if m is None:
        return None
    kitsu_episode = episode + m.kitsu_episode_offset
    if kitsu_episode < 1:
        return None
    imdb_id = imdb_season = imdb_episode = None
    if m.imdb_id and not m.is_movie:
        imdb_id = m.imdb_id
        imdb_season = m.tvdb_season if m.tvdb_season is not None else None
        imdb_episode = episode + m.tvdb_episode_offset
    return {"kitsu_id": m.kitsu_id, "kitsu_episode": kitsu_episode, "imdb_id": imdb_id,
            "imdb_season": imdb_season, "imdb_episode": imdb_episode}


# ---------------------------------------------------------------- title index (0.8.3)


def search_key(text: str) -> str:
    """What the TV matches on: lowercase a-z/0-9 words, accents dropped (the Kotlin side does the same)."""
    t = unicodedata.normalize("NFKD", text)
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


def _latin(text: str) -> bool:
    letters = [c for c in unicodedata.normalize("NFKD", text) if c.isalpha()]
    return bool(letters) and sum(c.isascii() for c in letters) / len(letters) >= 0.9


def _clean(text: str) -> str:
    return " ".join(text.split())  # str.split() also splits on tabs, CR and LF


def pick_synonyms(title: str, raw: list[Any], first: str | None = None) -> list[str]:
    """Latin-script synonyms that add something to search; [first] (AniList's English title) never loses its place."""
    seen = {search_key(title)}
    synonyms: list[str] = []
    # Plain-ASCII titles first (most often the English one), then the shortest: the cap keeps the useful ones.
    candidates = sorted({_clean(x) for x in raw if isinstance(x, str) and _latin(x)},
                        key=lambda x: (not x.isascii(), len(x), x))
    if first and _latin(first):
        candidates.insert(0, _clean(first))
    for syn in candidates:
        key = search_key(syn)
        if not key or key in seen:
            continue
        seen.add(key)
        synonyms.append(syn)
        if len(synonyms) >= MAX_SYNONYMS:
            break
    return synonyms


def anilist_seasons(today: date) -> list[tuple[str, int]]:
    """Every season from ANILIST_FIRST_SEASON to the one after today's."""
    year, i = ANILIST_FIRST_SEASON
    last = today.year * 4 + (today.month - 1) // 3 + 1
    return [(SEASONS[n % 4], n // 4) for n in range(year * 4 + i, last + 1)]


def merge_anilist(rows: list[tuple[int, str, str, str, str, list[str]]],
                  media: list[dict[str, Any]]) -> list[tuple[int, str, str, str, str, list[str]]]:
    """Add the shows the database lacks; fill what it left empty for the ones it has."""
    out = {r[0]: r for r in rows}
    for m in media:
        a = _int(m.get("id"))
        names = m.get("title") or {}
        title = _clean(names.get("romaji") or names.get("english") or "")
        if a is None or not title or m.get("isAdult") or m.get("format") == "MUSIC":
            continue
        fmt = "TV" if m.get("format") == "TV_SHORT" else str(m.get("format") or "")
        year = _int(m.get("seasonYear")) or _int((m.get("startDate") or {}).get("year"))
        old = out.get(a, (a, "", "", "", title, []))
        raw = [*old[5], *(m.get("synonyms") or []), title]
        out[a] = (a, old[1] or (fmt if fmt in FORMATS else ""), old[2] or str(year or ""),
                  old[3] or str(_int(m.get("averageScore")) or ""), old[4],
                  pick_synonyms(old[4], raw, first=names.get("english")))
    return [out[a] for a in sorted(out)]


def build_titles(doc: Any) -> list[tuple[int, str, str, str, str, list[str]]]:
    rows: dict[int, tuple[int, str, str, str, str, list[str]]] = {}
    entries = doc.get("data") if isinstance(doc, dict) else None
    for entry in entries or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("title"), str):
            continue
        tags = {t.lower() for t in entry.get("tags") or [] if isinstance(t, str)}
        if tags & ADULT_TAGS:
            continue
        ids = [int(m.group(1)) for s in entry.get("sources") or [] if isinstance(s, str) and (m := _ANILIST.match(s))]
        if not ids:
            continue
        title = _clean(entry["title"])
        fmt = str(entry.get("type", "")).upper()
        season = entry.get("animeSeason") if isinstance(entry.get("animeSeason"), dict) else {}
        year = _int(season.get("year"))
        score = entry.get("score") if isinstance(entry.get("score"), dict) else {}
        mean = score.get("arithmeticMean")
        synonyms = pick_synonyms(title, entry.get("synonyms") or [])
        for a in ids:
            rows.setdefault(a, (a, fmt if fmt in FORMATS else "", str(year or ""),
                                str(round(mean * 10)) if isinstance(mean, (int, float)) else "", title, synonyms))
    return [rows[a] for a in sorted(rows)]


def titles_tsv(rows: list[tuple[int, str, str, str, str, list[str]]]) -> bytes:
    lines = [TITLES_HEADER] + ["\t".join([str(a), f, y, sc, t, *syn]) for a, f, y, sc, t, syn in rows]
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as gz:
        gz.write(("\n".join(lines) + "\n").encode("utf-8"))
    return buf.getvalue()


# ---------------------------------------------------------------- output

def _field(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "1" if v else "0"
    return str(v)


def to_tsv(index: dict[int, Mapping]) -> bytes:
    lines = [HEADER]
    for a in sorted(index):
        m = index[a]
        lines.append("\t".join(_field(v) for v in (m.anilist_id, m.kitsu_id, m.kitsu_episode_offset, m.imdb_id,
                                                    m.tvdb_season, m.tvdb_episode_offset, m.is_movie)))
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as gz:
        gz.write(raw)
    return buf.getvalue()


def read_tsv(data: bytes) -> dict[int, Mapping]:
    """The inverse of to_tsv, for the previous output."""
    lines = gzip.decompress(data).decode("utf-8").split("\n")
    if lines[0] != HEADER:
        raise ValueError("unknown mapping file header")
    out: dict[int, Mapping] = {}
    for line in filter(None, lines[1:]):
        a, kitsu, offset, imdb, season, tvdb_offset, movie = line.split("\t")
        out[int(a)] = Mapping(int(a), int(kitsu), int(offset or 0), imdb or None, int(season) if season else None,
                              int(tvdb_offset or 0), movie == "1", "previous")
    return out


def carry_over(index: dict[int, Mapping], previous: dict[int, Mapping], overrides: dict[str, Any]) -> int:
    """Keep what the sources dropped since the previous output; returns how many."""
    removed = {_int(k) for k, o in overrides.items() if o is None}
    lost = [a for a in previous if a not in index and a not in removed]
    index.update({a: previous[a] for a in lost})
    return len(lost)


def golden(index: dict[int, Mapping], sample: int, seed: int = 7) -> list[dict[str, Any]]:
    """resolve() for every override-style edge we care about plus a deterministic random sample."""
    ids = sorted(index)
    rng = random.Random(seed)
    picks = sorted(set(rng.sample(ids, min(sample, len(ids)))))
    # Required §6 cases when present in the real data, plus ids that must stay unmapped.
    fixed = [(1535, 5), (21, 1), (21, 1100), (21519, 1), (131681, 1), (0, 1), (999999999, 1)]
    cases = fixed + [(a, rng.choice([1, 2, 12, 25])) for a in picks]
    return [{"anilist_id": a, "episode": e, "resolved": resolve(index, a, e)} for a, e in cases]


# ---------------------------------------------------------------- I/O

def fetch_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=300) as resp:  # noqa: S310 - fixed https dataset URLs
        return json.load(resp)


def anilist_page(filters: str, page: int) -> tuple[list[dict[str, Any]], bool]:
    query = (f"query {{ Page(page: {page}, perPage: 50) {{ pageInfo {{ hasNextPage }} "
             f"media(type: ANIME, isAdult: false, sort: ID, {filters}) {{ id title {{ romaji english }} synonyms "
             "format seasonYear startDate { year } averageScore isAdult } } }")
    body = json.dumps({"query": query}).encode()
    for attempt in range(5):
        time.sleep(ANILIST_PAUSE_S)
        req = urllib.request.Request(ANILIST_URL, data=body, headers={
            "User-Agent": USER_AGENT, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed https URL
                result = json.load(resp)["data"]["Page"]
            return result["media"], bool(result["pageInfo"]["hasNextPage"])
        except urllib.error.HTTPError as e:
            if attempt == 4 or (e.code != 429 and e.code < 500):
                raise
            time.sleep(min(90, _int(e.headers.get("Retry-After")) or 15 * (attempt + 1)))
        except (urllib.error.URLError, TimeoutError):
            if attempt == 4:
                raise
            time.sleep(15 * (attempt + 1))
    raise AssertionError("unreachable")


def fetch_anilist(today: date) -> list[dict[str, Any]]:
    queries = [f"season: {s}, seasonYear: {y}" for s, y in anilist_seasons(today)]
    queries.append("status: NOT_YET_RELEASED")  # announced, often without a season
    out: list[dict[str, Any]] = []
    for filters in queries:
        for page in range(1, ANILIST_MAX_PAGES + 1):
            media, more = anilist_page(filters, page)
            out += media
            if not more:
                break
    return out


def load(path_or_url: str) -> Any:
    if path_or_url.startswith(("http://", "https://")):
        return fetch_json(path_or_url)
    with open(path_or_url, "rb") as fh:
        return json.load(fh)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--manami", default=MANAMI_URL, help="URL or local path")
    ap.add_argument("--fribb", default=FRIBB_URL, help="URL or local path")
    ap.add_argument("--no-anilist", action="store_true", help="titles from the frozen database only")
    ap.add_argument("--overrides", default=str(DEFAULT_OVERRIDES))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--golden", default=str(DEFAULT_GOLDEN), help="'' to skip")
    ap.add_argument("--golden-sample", type=int, default=300)
    ap.add_argument("--min-entries", type=int, default=MIN_ENTRIES)
    ap.add_argument("--no-previous", action="store_true", help="don't keep mappings the sources dropped")
    args = ap.parse_args(argv)
    out = Path(args.out)

    manami_doc = load(args.manami)
    manami = parse_manami(manami_doc)
    title_rows = build_titles(manami_doc)
    database_titles = len(title_rows)
    if not args.no_anilist:
        title_rows = merge_anilist(title_rows, fetch_anilist(datetime.now(UTC).date()))
    titles = titles_tsv(title_rows)
    manami_updated = manami_doc.get("lastUpdate") if isinstance(manami_doc, dict) else None
    del manami_doc
    fribb = parse_fribb(load(args.fribb))
    overrides_path = Path(args.overrides)
    overrides = json.loads(overrides_path.read_text(encoding="utf-8")) if overrides_path.exists() else {}
    overrides = overrides if isinstance(overrides, dict) else {}
    index = build_index(manami, fribb, overrides)
    previous = out / "anime-mapping.tsv.gzip"
    carried = 0
    if previous.exists() and not args.no_previous:
        carried = carry_over(index, read_tsv(previous.read_bytes()), overrides)
    if len(index) < args.min_entries:
        print(f"refusing to write: only {len(index)} entries (< {args.min_entries})", file=sys.stderr)
        return 1
    old_meta = out / "mapping-meta.json"
    old_titles = json.loads(old_meta.read_text(encoding="utf-8")).get("titles", 0) if old_meta.exists() else 0
    if len(title_rows) < old_titles * 0.95:
        print(f"refusing to write: titles fell from {old_titles} to {len(title_rows)}", file=sys.stderr)
        return 1

    out.mkdir(parents=True, exist_ok=True)
    data = to_tsv(index)
    (out / "anime-mapping.tsv.gzip").write_bytes(data)
    (out / "anime-titles.tsv.gzip").write_bytes(titles)
    meta = {
        "schema": SCHEMA,
        "generated_at": datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "manami_last_update": manami_updated,
        "entries": len(index),
        "manami_entries": len(manami),
        "fribb_entries": len(fribb),
        "overrides": len(overrides),
        "carried_over": carried,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "titles": len(title_rows),
        "titles_from_anilist": len(title_rows) - database_titles,
        "titles_sha256": hashlib.sha256(titles).hexdigest(),
        "titles_bytes": len(titles),
    }
    (out / "mapping-meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    if args.golden:
        g = Path(args.golden)
        g.parent.mkdir(parents=True, exist_ok=True)
        g.write_text(json.dumps({"sha256": meta["sha256"], "cases": golden(index, args.golden_sample)},
                                indent=1) + "\n", encoding="utf-8")
    print(json.dumps(meta))
    return 0


if __name__ == "__main__":
    sys.exit(main())
