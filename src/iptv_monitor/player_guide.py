"""Shared live channel + EPG store for /watch.

Background sync writes state/watch_live.json and state/watch_epg.json.
All site users read this; category clicks do not hit the panel.
Now/next is computed at read time from the XMLTV window.
"""

from __future__ import annotations

import base64
import html
import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from iptv_monitor.config import resolve_paths
from iptv_monitor.player_tmdb import clean_title
from iptv_monitor.player_live_groups import (
    live_group_enabled,
    norm_live_group,
    set_live_group_enabled,
)

logger = logging.getLogger("iptv_monitor.player_guide")

LIVE_NAME = "watch_live.json"
VOD_NAME = "watch_vod.json"
SERIES_NAME = "watch_series.json"
EPG_NAME = "watch_epg.json"
META_NAME = "watch_sync.json"
_B64 = re.compile(r"^[A-Za-z0-9+/]{8,}={0,2}$")
_NOT_ALNUM = re.compile(r"[^a-z0-9]+")
# Old panel: "UK| Sky Sports". Other panels: "EU | UK | GENERAL", "EU | UK SPORT".
# \b keeps "EU | UKRAINE" out.
_UK_GROUP = re.compile(r"(^uk\s*\||\|\s*uk\s*\||^eu\s*\|\s*uk\b)", re.I)
_ARABIC_SCRIPT = re.compile(r"[\u0600-\u06FF]")
_SKIP_LIBRARY = re.compile(
    r"("
    r"\b(mena|osn|turkish|turksih|turkce|turk|arabic|hindi|urdu|farsi|persian|kurdish)\b"
    r"|netflix\s*asia"
    r"|disney\+?\s*asia"
    r"|arab(?:ic)?[\s\-_/]*audio"
    r"|audio[\s\-_/]*arab(?:ic)?"
    r"|\b(ramadan|maghreb|khaliji|bollywood|punjabi|telugu|tamil|malayalam|kannada)\b"
    r")",
    re.I,
)
# New panel tags language in the group name: "VOD | EN - NETFLIX" vs "VOD | FR - NETFLIX".
_EN_LIBRARY = re.compile(
    r"("
    r"(?:^|[\s\|])en\s*[-–:]"
    r"|\benglish\b"
    r"|\bimdb\b"
    r"|stand\s*up"
    r")",
    re.I,
)
_VIP_LIVE = re.compile(r"^vip\s*\|", re.I)
_VIP_LIVE_SKIP = re.compile(
    r"^vip\s*\|\s*(christmas|4\s*golden\s*relax|music\s*concerts|shahid|vip-premiun\s*ar|ramadan)\b",
    re.I,
)
_NON_EN_LANG = re.compile(
    r"(?:^|[\s\|])(?:fr|de|sc|it|es|pt|nl|pl|al|bg|tr|ar|ru|in|ca)\s*[-–:|]",
    re.I,
)
_NON_EN_PLACE = re.compile(
    r"("
    r"\b("
    r"portugal|italy|italian|albania|albanian|spanish|brazil|brazilian|"
    r"bulgarian|french|deutsch|german|indonesia|netherland|netherlands|"
    r"nordic|sweden|swedish|denmark|danish|china|chinese|japan|japanese|"
    r"malaysia|latino|greece|greek|polish|poland|korea|korean|africa|"
    r"somali|pakistan|thailand|romania|quebec|québec|ex-?yu|islam|"
    r"shqiptar|multi-?lang|malta|philippines|indian|russia|russian|"
    r"quebecois|québécois|quebécois|sports|fifa|world\s*cup"
    r")\b"
    r"|\[alb\]|\[bg\]|\[my\]|\[pk\]"
    r"|për\s+fëmijë|filmat\s+shqiptar"
    r"|india\s*en\b"
    r")",
    re.I,
)


def is_uk_live_group(name: str) -> bool:
    """Live groups tagged UK: 'UK| …' or '… | UK | …'."""
    return bool(_UK_GROUP.search((name or "").strip()))


def is_wanted_live_group(name: str) -> bool:
    """Live groups we sync: UK packs plus VIP sports/events (not Christmas / relax / concerts)."""
    text = (name or "").replace("\u00a0", " ").strip()
    if is_uk_live_group(text):
        return True
    return bool(_VIP_LIVE.match(text) and not _VIP_LIVE_SKIP.match(text))


_M3U_COUNTRY_PREFIX = re.compile(r"^(de|ch|ca)\s*\|", re.I)
_M3U_247 = re.compile(r"24\s*/\s*7")
_M3U_LOCALS = re.compile(r"\blocals?\b")
_M3U_DROP_LEAF = frozenset(
    {
        "austria",
        "new zealand",
        "australia",
        "ireland",
        "telemundo",
        "unimas",
        "univision",
        "deportes",
        "golden relax",
        "religious",
        "music",
        "flo sports",
        "espn plus",
        "espn+",
        "espn",
        "kids",
        "scottish football",
        "viaplay",
        "setanta",
        "dirtvision",
        "league one",
        "league two",
        "world cricket",
        "hulu",
        "entertainment",
        "news",
    }
)
# US / unprefixed packs only. UK | twins stay unless the leaf is in _M3U_DROP_LEAF.
_M3U_DROP_UNPREFIXED = frozenset(
    {
        "epgenius",
        "tv guide",
        "sports",
        "big brother",
        "lifestyle",
        "documentary",
        "kids",
        "nfl",
        "ncaa",
        "nba",
        "nba arena",
        "wnba",
        "mlb",
        "milb",
        "nhl",
        "spectrum network",
        "victory +",
        "victory+",
        "ahl",
        "tennis",
        "mls",
        "liga portugal betclic pt",
        "apple tv f1 ppv",
        "b1g+",
        "b1g",
        "triller tv",
        "thriller tv",
        "hbo max ppv",
        "peacock events",
        "pluto tv",
    }
)


def _norm_m3u_group(name: str) -> str:
    return norm_live_group(name)


def is_wanted_m3u_live_group(name: str) -> bool:
    """Magnum M3U TV tab: country packs, US locals/sports apps, 24/7, and listed leftovers."""
    norm = _norm_m3u_group(name)
    if not norm:
        return False
    if _M3U_COUNTRY_PREFIX.match(norm):
        return False
    if _M3U_247.search(norm):
        return False
    if _M3U_LOCALS.search(norm):
        return False
    leaf = norm.split("|")[-1].strip()
    if leaf in _M3U_DROP_LEAF or norm in _M3U_DROP_LEAF:
        return False
    uk = norm.startswith("uk |")
    if not uk and (leaf in _M3U_DROP_UNPREFIXED or norm in _M3U_DROP_UNPREFIXED):
        return False
    return True


def is_wanted_library_group(name: str) -> bool:
    """Movies/Shows: English catalogues. Skip Arabic/Turkish/MENA and non-English language packs."""
    text = (name or "").strip()
    if not text:
        return False
    if _ARABIC_SCRIPT.search(text):
        return False
    if _SKIP_LIBRARY.search(text):
        return False
    if _EN_LIBRARY.search(text):
        return True
    if _NON_EN_LANG.search(text) or _NON_EN_PLACE.search(text):
        return False
    return True


_SEARCH_SPLIT = re.compile(r"[^a-z0-9]+")
_SEARCH_STOP = frozenset({"a", "an", "the", "of", "and", "or", "to", "in", "on"})
_SEARCH_NUM = {
    "1": "one",
    "2": "two",
    "3": "three",
    "4": "four",
    "5": "five",
    "6": "six",
    "7": "seven",
    "8": "eight",
    "9": "nine",
    "10": "ten",
    "one": "1",
    "two": "2",
    "three": "3",
    "four": "4",
    "five": "5",
    "six": "6",
    "seven": "7",
    "eight": "8",
    "nine": "9",
    "ten": "10",
}


def search_norm(value: str) -> str:
    return _SEARCH_SPLIT.sub(" ", (value or "").lower()).strip()


def search_tokens(value: str) -> list[str]:
    tokens = [part for part in search_norm(value).split() if part]
    useful = [part for part in tokens if part not in _SEARCH_STOP]
    return useful or tokens


def _expand_tokens(tokens: list[str]) -> set[str]:
    out = set(tokens)
    for token in tokens:
        mapped = _SEARCH_NUM.get(token)
        if mapped:
            out.add(mapped)
    return out


def _name_for_match(name: str) -> str:
    text = search_norm(name)
    if text.startswith("uk "):
        text = text[3:]
    return text


def score_search(query: str, name: str, extras: list[str]) -> tuple[int, str]:
    """Rank a title. Higher is better; 0 means no match. extras are plot/genre/EPG/group."""
    q_tokens = search_tokens(query)
    if not q_tokens:
        return 0, ""
    q_norm = " ".join(q_tokens)
    q_compact = "".join(q_tokens)
    q_exp = _expand_tokens(q_tokens)
    name_n = _name_for_match(name)
    name_c = name_n.replace(" ", "")
    name_set = set(name_n.split())
    if not name_n and not any(extras):
        return 0, ""
    if name_n == q_norm:
        return 100, "Title"
    if name_n.startswith(q_norm):
        return 94, "Title"
    if q_compact and len(q_compact) >= 2 and q_compact in name_c:
        return 90, "Title"
    if q_exp <= name_set or all(token in name_n for token in q_tokens):
        return 84, "Title"
    if any(token in name_set for token in q_exp if len(token) >= 2):
        return 76 if len(q_tokens) == 1 else 58, "Title"
    extra_bits = [search_norm(item) for item in extras if item]
    extra_n = " ".join(extra_bits)
    extra_c = extra_n.replace(" ", "")
    extra_set = set(extra_n.split())
    if not extra_n:
        return 0, ""
    if q_compact and len(q_compact) >= 3 and q_compact in extra_c:
        return 42, "Details"
    if all(token in extra_n for token in q_tokens):
        return 38, "Details"
    if any(token in extra_set for token in q_exp if len(token) >= 3):
        return 24, "Details"
    return 0, ""


def _has_future_row(rows: list[dict[str, Any]], stamp: int) -> bool:
    """True if any listing has not finished yet."""
    for row in rows:
        try:
            if int(row["stop"]) > stamp:
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


def listings_to_guide_rows(listings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Xtream get_short_epg rows → the start/stop/title shape decorate() expects."""
    rows: list[dict[str, Any]] = []
    for item in listings:
        if not isinstance(item, dict):
            continue
        start = item.get("start_timestamp")
        if start in (None, "", 0, "0"):
            start = item.get("start")
        stop = item.get("stop_timestamp")
        if stop in (None, "", 0, "0"):
            stop = item.get("end") or item.get("stop")
        try:
            start_i = int(float(str(start)))
            stop_i = int(float(str(stop)))
        except (TypeError, ValueError):
            continue
        if stop_i <= start_i:
            continue
        rows.append(
            {
                "start": start_i,
                "stop": stop_i,
                "title": decode_xtream_text(str(item.get("title") or "")),
                "desc": decode_xtream_text(str(item.get("description") or item.get("desc") or ""))[:400],
            }
        )
    rows.sort(key=lambda row: int(row["start"]))
    return rows


def norm_epg_key(value: str) -> str:
    """Collapse XMLTV ids, display-names, and stream names for matching."""
    return _NOT_ALNUM.sub("", (value or "").lower())


def epg_alias_keys(raw: str) -> list[str]:
    """Variants: full id, id without a trailing .uk/.com-style suffix."""
    text = (raw or "").strip()
    if not text:
        return []
    keys = [norm_epg_key(text)]
    if "." in text:
        keys.append(norm_epg_key(text.rsplit(".", 1)[0]))
    return [key for key in keys if key]


def decode_xtream_text(value: str | None) -> str:
    """Xtream XMLTV titles/descriptions are often base64. Plain text is left as-is."""
    raw = html.unescape((value or "").strip())
    if not raw or not _B64.match(raw):
        return raw
    try:
        pad = "=" * ((4 - len(raw) % 4) % 4)
        out = base64.b64decode(raw + pad).decode("utf-8")
    except Exception:
        return raw
    if not out or "\x00" in out:
        return raw
    return html.unescape(out).strip() or raw


def _state_dir(root: Path | None) -> Path:
    path = resolve_paths(root).root / "state"
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_write_json(path: Path, payload: object) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def load_json(path: Path) -> Any | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("Could not read %s", path.name)
        return None


def category_ids_of(stream: dict[str, Any]) -> list[str]:
    """Xtream may send category_id as int, string, CSV, or category_ids list."""
    raw = stream.get("category_ids")
    if isinstance(raw, list) and raw:
        return [str(item).strip() for item in raw if str(item).strip()]
    raw = stream.get("category_id")
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    text = str(raw or "").strip()
    if not text:
        return []
    if "," in text:
        return [part.strip() for part in text.split(",") if part.strip()]
    return [text]


@dataclass
class GuideData:
    categories: list[dict[str, Any]] = field(default_factory=list)
    streams: list[dict[str, Any]] = field(default_factory=list)
    by_cat: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    epg: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    updated_at: float = 0.0
    epg_updated_at: float = 0.0
    source: str = "xtream"


def index_items(
    items: list[dict[str, Any]], id_key: str
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    by_cat: dict[str, list[dict[str, Any]]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for item in items:
        sid = str(item.get(id_key) or "").strip()
        if sid:
            by_id[sid] = item
        for cid in category_ids_of(item):
            by_cat.setdefault(cid, []).append(item)
    return by_cat, by_id


def index_streams(streams: list[dict[str, Any]]) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    return index_items(streams, "stream_id")


@dataclass
class ItemLibrary:
    categories: list[dict[str, Any]] = field(default_factory=list)
    items: list[dict[str, Any]] = field(default_factory=list)
    by_cat: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    updated_at: float = 0.0


def with_counts(categories: list[dict[str, Any]], by_cat: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in categories:
        item = dict(row)
        cid = str(item.get("category_id") or "")
        item["stream_count"] = len(by_cat.get(cid, []))
        out.append(item)
    return out


def _home_feature_score(row: dict[str, Any]) -> float:
    score = 0.0
    if row.get("backdrop"):
        score += 8
    if row.get("tmdb"):
        score += 4
    if row.get("poster"):
        score += 2
    added = str(row.get("added") or "")
    if added.isdigit():
        score += min(3.0, int(added) / 2_000_000_000)
    return score


def _home_feature_score_raw(row: dict[str, Any], kind: str, store: Any) -> float:
    """Score a Magnum row using the TMDB cache without copying the whole catalogue."""
    sid = str(row.get("series_id" if kind == "series" else "stream_id") or "")
    meta = store.get(kind, sid) if store is not None and sid else None
    if meta and meta.get("matched"):
        painted = {
            "backdrop": meta.get("backdrop") or "",
            "tmdb": True,
            "poster": meta.get("poster") or "",
            "added": row.get("added"),
        }
        return _home_feature_score(painted)
    backdrop = ""
    raw_bd = row.get("backdrop_path")
    if isinstance(raw_bd, list) and raw_bd:
        backdrop = str(raw_bd[0] or "")
    elif raw_bd:
        backdrop = str(raw_bd)
    return _home_feature_score(
        {
            "backdrop": backdrop or row.get("cover_big") or "",
            "tmdb": False,
            "poster": row.get("stream_icon") or row.get("cover") or "",
            "added": row.get("added"),
        }
    )


class WatchGuide:
    """In-memory snapshot of the last successful live + EPG sync."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root
        self.data = GuideData()
        self.running = False
        self.progress = ""
        self.last_error = ""
        self.interval_seconds = 14400
        self.library_interval_seconds = 14400
        self.vod = ItemLibrary()
        self.series = ItemLibrary()
        self.tmdb = None
        self._lock = threading.Lock()
        self.sync_started_at = 0.0
        self.phase = ""
        self.phase_started_at = 0.0
        self.phase_done = 0
        self.phase_total = 0
        self.phase_item = ""
        self.inflight: list[str] = []
        self.epg_bytes = 0
        self.epg_size = 0
        self._finished_phases: set[str] = set()
        self._last_meta = 0.0
        from iptv_monitor.player_tmdb import TmdbStore

        self.tmdb = TmdbStore(root)
        self.load_disk()

    def paths(self) -> tuple[Path, Path, Path, Path, Path]:
        folder = _state_dir(self.root)
        return (
            folder / LIVE_NAME,
            folder / VOD_NAME,
            folder / SERIES_NAME,
            folder / EPG_NAME,
            folder / META_NAME,
        )

    def _load_library(self, path: Path, id_key: str) -> ItemLibrary:
        raw = load_json(path)
        lib = ItemLibrary()
        if not isinstance(raw, dict):
            return lib
        lib.categories = [row for row in (raw.get("categories") or []) if isinstance(row, dict)]
        lib.items = [row for row in (raw.get("items") or raw.get("streams") or raw.get("series") or []) if isinstance(row, dict)]
        lib.updated_at = float(raw.get("updated_at") or 0)
        lib.by_cat, lib.by_id = index_items(lib.items, id_key)
        lib.categories = with_counts(lib.categories, lib.by_cat)
        return lib

    def load_disk(self) -> None:
        live_path, vod_path, series_path, epg_path, _meta = self.paths()
        live = load_json(live_path)
        epg_raw = load_json(epg_path)
        streams: list[dict[str, Any]] = []
        categories: list[dict[str, Any]] = []
        updated = 0.0
        if isinstance(live, dict):
            categories = [row for row in (live.get("categories") or []) if isinstance(row, dict)]
            streams = [row for row in (live.get("streams") or []) if isinstance(row, dict)]
            updated = float(live.get("updated_at") or 0)
        epg: dict[str, list[dict[str, Any]]] = {}
        aliases: dict[str, str] = {}
        epg_updated = 0.0
        if isinstance(epg_raw, dict):
            epg_updated = float(epg_raw.get("updated_at") or 0)
            channels = epg_raw.get("channels") or {}
            if isinstance(channels, dict):
                for key, rows in channels.items():
                    if not isinstance(rows, list):
                        continue
                    cleaned = [row for row in rows if isinstance(row, dict) and "start" in row]
                    if cleaned:
                        epg[str(key)] = cleaned
            raw_alias = epg_raw.get("aliases") or {}
            if isinstance(raw_alias, dict):
                aliases = {
                    str(key): str(val)
                    for key, val in raw_alias.items()
                    if str(key).strip() and str(val).strip()
                }
        by_cat, by_id = index_streams(streams)
        source = str(live.get("source") or "").strip().lower() if isinstance(live, dict) else ""
        if source not in {"m3u", "xtream"}:
            source = "m3u" if any(bool(row.get("playback_url")) for row in streams[:8]) else "xtream"
        self.data = GuideData(
            categories=with_counts(categories, by_cat),
            streams=streams,
            by_cat=by_cat,
            by_id=by_id,
            epg=epg,
            aliases=aliases,
            updated_at=updated,
            epg_updated_at=epg_updated,
            source=source,
        )
        self.link_stream_aliases(persist=False)
        self.vod = self._load_library(vod_path, "stream_id")
        self.series = self._load_library(series_path, "series_id")
        logger.info(
            "Watch guide loaded: %s live, %s movies, %s series, %s EPG channels",
            len(self.data.streams),
            len(self.vod.items),
            len(self.series.items),
            len(self.data.epg),
        )

    def replace_live(
        self,
        categories: list[dict[str, Any]],
        streams: list[dict[str, Any]],
        *,
        source: str = "xtream",
    ) -> None:
        by_cat, by_id = index_streams(streams)
        now = time.time()
        origin = "m3u" if source == "m3u" else "xtream"
        prev_source = self.data.source
        epg = self.data.epg
        aliases = self.data.aliases
        epg_updated = self.data.epg_updated_at
        switched = origin != prev_source
        if switched:
            epg = {}
            aliases = {}
            epg_updated = 0.0
        self.data = GuideData(
            categories=with_counts(categories, by_cat),
            streams=streams,
            by_cat=by_cat,
            by_id=by_id,
            epg=epg,
            aliases=aliases,
            updated_at=now,
            epg_updated_at=epg_updated,
            source=origin,
        )
        if switched:
            self._write_epg()
        else:
            self.link_stream_aliases(persist=True)
        live_path, _vod, _series, _epg, _meta = self.paths()
        atomic_write_json(
            live_path,
            {
                "updated_at": now,
                "source": origin,
                "categories": self.data.categories,
                "streams": streams,
            },
        )

    def _replace_library(
        self, lib: ItemLibrary, path: Path, categories: list[dict[str, Any]], items: list[dict[str, Any]], id_key: str
    ) -> ItemLibrary:
        now = time.time()
        by_cat, by_id = index_items(items, id_key)
        lib = ItemLibrary(
            categories=with_counts(categories, by_cat),
            items=items,
            by_cat=by_cat,
            by_id=by_id,
            updated_at=now,
        )
        atomic_write_json(
            path,
            {"updated_at": now, "categories": lib.categories, "items": items},
        )
        return lib

    def replace_vod(self, categories: list[dict[str, Any]], items: list[dict[str, Any]]) -> None:
        _live, vod_path, _series, _epg, _meta = self.paths()
        self.vod = self._replace_library(self.vod, vod_path, categories, items, "stream_id")

    def replace_series(self, categories: list[dict[str, Any]], items: list[dict[str, Any]]) -> None:
        _live, _vod, series_path, _epg, _meta = self.paths()
        self.series = self._replace_library(self.series, series_path, categories, items, "series_id")

    def replace_epg(
        self,
        channels: dict[str, list[dict[str, Any]]],
        aliases: dict[str, str] | None = None,
    ) -> None:
        now = time.time()
        self.data.epg = channels
        if aliases is not None:
            self.data.aliases = dict(aliases)
        self.data.epg_updated_at = now
        self.link_stream_aliases(persist=True)

    def ingest_short_epg(self, stream: dict[str, Any], rows: list[dict[str, Any]], *, persist: bool = False) -> None:
        """Store now/next for one live stream from get_short_epg (no xmltv.php)."""
        sid = str(stream.get("stream_id") or "").strip()
        if not sid or not rows:
            return
        epg_id = str(stream.get("epg_channel_id") or "").strip()
        with self._lock:
            self.data.epg[sid] = rows
            if epg_id:
                # Overwrite: setdefault kept the first (long expired) listings under the EPG id
                # forever, and lookups try the EPG id first, so channels showed no now/next.
                self.data.epg[epg_id] = rows
            for raw in (sid, epg_id, str(stream.get("name") or "").strip()):
                for key in epg_alias_keys(raw):
                    self.data.aliases.setdefault(key, sid)
            self.data.epg_updated_at = time.time()
        if persist:
            self._write_epg()

    def persist_epg(self) -> None:
        if self.data.epg_updated_at:
            self._write_epg()

    def _write_epg(self) -> None:
        _live, _vod, _series, epg_path, _meta = self.paths()
        atomic_write_json(
            epg_path,
            {
                "updated_at": self.data.epg_updated_at,
                "channels": self.data.epg,
                "aliases": self.data.aliases,
            },
        )

    def link_stream_aliases(self, *, persist: bool) -> None:
        """Map stream names / epg_channel_id / stream_id onto XMLTV channel ids."""
        if not self.data.epg:
            return
        aliases = dict(self.data.aliases)
        for stream in self.data.streams:
            candidates = [
                str(stream.get("epg_channel_id") or "").strip(),
                str(stream.get("stream_id") or "").strip(),
                str(stream.get("name") or "").strip(),
            ]
            canon = None
            for cand in candidates:
                if not cand:
                    continue
                if cand in self.data.epg or cand.lower() in self.data.epg:
                    canon = cand if cand in self.data.epg else cand.lower()
                    break
                mapped = aliases.get(norm_epg_key(cand))
                if mapped and (mapped in self.data.epg or mapped.lower() in self.data.epg):
                    canon = mapped if mapped in self.data.epg else mapped.lower()
                    break
            if not canon:
                continue
            for cand in candidates:
                for key in epg_alias_keys(cand):
                    aliases.setdefault(key, canon)
        self.data.aliases = aliases
        if persist and self.data.epg_updated_at:
            self._write_epg()

    def write_meta(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_meta < 1.0:
            return
        self._last_meta = now
        *_rest, meta_path = self.paths()
        atomic_write_json(meta_path, self.status())

    def begin_sync(self) -> None:
        with self._lock:
            self.running = True
            self.sync_started_at = time.time()
            self.phase = ""
            self.phase_started_at = 0.0
            self.phase_done = 0
            self.phase_total = 0
            self.phase_item = ""
            self.inflight = []
            self.epg_bytes = 0
            self.epg_size = 0
            self._finished_phases = set()
            self.last_error = ""
            self.progress = "Starting guide sync…"
        self.write_meta(force=True)

    def finish_sync(self) -> None:
        with self._lock:
            self.running = False
            self.progress = ""
            self.phase = ""
            self.phase_item = ""
            self.inflight = []
        self.write_meta(force=True)

    def set_phase(self, phase: str, *, message: str = "", total: int = 0, item: str = "") -> None:
        with self._lock:
            if self.phase and self.phase != phase:
                self._finished_phases.add(self.phase)
            self.phase = phase
            self.phase_started_at = time.time()
            self.phase_done = 0
            self.phase_total = total
            self.phase_item = item
            self.inflight = []
            if phase != "epg":
                self.epg_bytes = 0
                self.epg_size = 0
            self.progress = message or self._progress_line_unlocked()
        self.write_meta(force=True)

    def group_start(self, name: str, phase: str, total: int) -> None:
        label = (name or "").strip()
        with self._lock:
            if label and label not in self.inflight:
                self.inflight.append(label)
            self.phase = phase
            self.phase_total = total
            self.phase_item = label
            self.progress = self._progress_line_unlocked()
        self.write_meta()

    def group_done(self, name: str, done: int, total: int, phase: str) -> None:
        label = (name or "").strip()
        with self._lock:
            self.inflight = [item for item in self.inflight if item != label]
            self.phase = phase
            self.phase_done = done
            self.phase_total = total
            self.progress = self._progress_line_unlocked()
        self.write_meta()

    def set_epg_bytes(self, written: int, total: int = 0) -> None:
        with self._lock:
            self.epg_bytes = max(0, int(written))
            if total:
                self.epg_size = max(0, int(total))
            self.progress = self._progress_line_unlocked()
        self.write_meta()

    def note(self, item: str, message: str | None = None) -> None:
        with self._lock:
            self.phase_item = (item or "").strip()
            self.progress = message or self._progress_line_unlocked()
        self.write_meta(force=True)

    def _progress_line_unlocked(self) -> str:
        phase = self.phase or "sync"
        if phase in {"live", "movies", "series"}:
            label = {"live": "Live", "movies": "Movies", "series": "Shows"}[phase]
            counts = f"{self.phase_done}/{self.phase_total} groups" if self.phase_total else label
            current = ", ".join(self.inflight[-4:]) or self.phase_item
            if current:
                return f"{label} {counts} · {current}"
            return f"{label} {counts}"
        if phase == "epg":
            if self.phase_total:
                counts = f"{self.phase_done}/{self.phase_total} channels"
                current = self.phase_item
                if current:
                    return f"EPG {counts} · {current}"
                return f"EPG {counts}"
            if self.phase_item:
                return self.phase_item
            mb = self.epg_bytes / 1_000_000
            if self.epg_size:
                return f"EPG {mb:.1f}/{self.epg_size / 1_000_000:.1f} MB"
            if self.epg_bytes:
                return f"EPG {mb:.1f} MB downloaded"
            return "Downloading EPG…"
        return self.progress or "Syncing…"

    def _fraction_unlocked(self) -> float:
        weights = {"live": 0.35, "movies": 0.25, "series": 0.20, "epg": 0.20}
        done_w = sum(weights[name] for name in self._finished_phases if name in weights)
        if self.phase in weights:
            frac = 0.0
            if self.phase_total > 0:
                frac = self.phase_done / self.phase_total
            elif self.phase == "epg":
                if self.epg_size > 0 and self.epg_bytes:
                    frac = min(0.95, self.epg_bytes / self.epg_size)
                elif self.epg_bytes > 0:
                    frac = min(0.7, 0.12 + self.epg_bytes / 80_000_000)
            done_w += weights[self.phase] * frac
        return min(0.99, max(0.0, done_w))

    def _eta_unlocked(self) -> int | None:
        if not self.running or not self.phase_started_at:
            return None
        phase_elapsed = max(0.1, time.time() - self.phase_started_at)
        remain: float | None = None
        if self.phase in {"live", "movies", "series", "epg"}:
            if self.phase_done >= 2 and self.phase_total:
                rate = phase_elapsed / self.phase_done
                remain = max(0.0, (self.phase_total - self.phase_done) * rate)
        if remain is None:
            return None
        hints = {"movies": 240, "series": 240, "epg": 180}
        seen = False
        extra = 0
        for name in ("live", "movies", "series", "epg"):
            if name == self.phase:
                seen = True
                continue
            if seen:
                extra += hints.get(name, 120)
        return min(int(remain + extra), 4 * 3600)

    def has_live(self) -> bool:
        return bool(self.data.streams)

    def age_seconds(self) -> float | None:
        if not self.data.updated_at:
            return None
        return max(0.0, time.time() - self.data.updated_at)

    def library_age_seconds(self, lib: ItemLibrary) -> float | None:
        if not lib.items or not lib.updated_at:
            return None
        return max(0.0, time.time() - lib.updated_at)

    def visible_live_counts(self) -> tuple[int, int, int]:
        """TV-tab groups, channels, and channels that have EPG — after the live group filter."""
        groups = 0
        streams = 0
        with_epg = 0
        for cat in self.data.categories:
            name = str(cat.get("category_name") or "")
            if not self.live_group_visible(name):
                continue
            groups += 1
            rows = self.data.by_cat.get(str(cat.get("category_id") or ""), [])
            streams += len(rows)
            for stream in rows:
                if self._epg_rows_for_stream(stream):
                    with_epg += 1
        return groups, streams, with_epg

    def status(self) -> dict[str, Any]:
        age = self.age_seconds()
        last_ok = None
        if self.data.updated_at:
            last_ok = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.data.updated_at))
        groups, streams, epg_channels = self.visible_live_counts()
        with self._lock:
            elapsed = None
            if self.running and self.sync_started_at:
                elapsed = int(max(0, time.time() - self.sync_started_at))
            percent = int(round(self._fraction_unlocked() * 100)) if self.running else None
            eta = self._eta_unlocked() if self.running else None
            return {
                "ready": self.has_live(),
                "running": self.running,
                "progress": self.progress,
                "phase": self.phase or None,
                "phase_done": self.phase_done,
                "phase_total": self.phase_total,
                "phase_item": self.phase_item or None,
                "inflight": list(self.inflight),
                "elapsed_seconds": elapsed,
                "eta_seconds": eta,
                "percent": percent,
                "epg_bytes": self.epg_bytes,
                "last_ok": last_ok,
                "age_seconds": None if age is None else int(age),
                "categories": groups,
                "streams": streams,
                "movies": len(self.vod.items),
                "series": len(self.series.items),
                "epg_channels": epg_channels,
                "live_source": self.data.source or "xtream",
                "interval_seconds": int(self.interval_seconds),
                "library_interval_seconds": int(self.library_interval_seconds),
                "last_error": self.last_error or None,
            }

    def live_from_m3u(self) -> bool:
        return self.data.source == "m3u"

    def live_group_default(self, name: str) -> bool:
        """Built-in Magnum / Xtream filter, before any /owner override."""
        text = (name or "").strip()
        if self.live_from_m3u():
            return is_wanted_m3u_live_group(text)
        return is_wanted_live_group(text)

    def live_group_visible(self, name: str) -> bool:
        """Whether /watch Live TV should list this Magnum (or Xtream) group."""
        text = (name or "").strip()
        if not text:
            return False
        path = resolve_paths(self.root).watch_live_groups
        return live_group_enabled(path, text, self.live_group_default(text))

    def _find_live_category(
        self, *, name: str = "", category_id: str = ""
    ) -> dict[str, Any] | None:
        cid = str(category_id or "").strip()
        if cid:
            for row in self.data.categories:
                if str(row.get("category_id") or "") == cid:
                    return row
        wanted = norm_live_group(name)
        if not wanted:
            return None
        for row in self.data.categories:
            if norm_live_group(str(row.get("category_name") or "")) == wanted:
                return row
        return None

    def owner_live_groups(self) -> dict[str, Any]:
        """Every Magnum group in the cached playlist, with current ON/OFF for /owner."""
        groups: list[dict[str, Any]] = []
        for cat in self.data.categories:
            name = str(cat.get("category_name") or "").strip()
            if not name:
                continue
            cid = str(cat.get("category_id") or "")
            groups.append(
                {
                    "name": name,
                    "category_id": cid,
                    "channels": len(self.data.by_cat.get(cid, [])),
                    "enabled": self.live_group_visible(name),
                }
            )
        groups.sort(key=lambda row: str(row["name"]).lower())
        on = sum(1 for row in groups if row["enabled"])
        return {
            "groups": groups,
            "on": on,
            "off": len(groups) - on,
            "total": len(groups),
            "source": self.data.source or "m3u",
        }

    def set_owner_live_group(
        self, *, name: str = "", category_id: str = "", enabled: bool
    ) -> dict[str, Any]:
        """Show or hide one live group on /watch. Writes YAML; next list fetch sees it."""
        cat = self._find_live_category(name=name, category_id=category_id)
        if not cat:
            raise KeyError("Unknown live group")
        display = str(cat.get("category_name") or "").strip()
        if not display:
            raise KeyError("Unknown live group")
        set_live_group_enabled(resolve_paths(self.root).watch_live_groups, display, enabled)
        return self.owner_live_groups()

    def rewrite_live_playback_host(self, old_dns: str, new_dns: str) -> int:
        """Point cached M3U stream URLs at the new Magnum host until the playlist re-downloads."""
        try:
            old_host = urlparse(old_dns if "://" in old_dns else f"http://{old_dns}").netloc.lower()
            new_parsed = urlparse(new_dns if "://" in new_dns else f"http://{new_dns}")
        except ValueError:
            return 0
        new_host = new_parsed.netloc
        new_scheme = new_parsed.scheme or "http"
        if not old_host or not new_host or old_host == new_host.lower():
            return 0
        with self._lock:
            count = 0
            for row in self.data.streams:
                url = str(row.get("playback_url") or "").strip()
                if not url:
                    continue
                parsed = urlparse(url)
                if parsed.netloc.lower() != old_host:
                    continue
                row["playback_url"] = urlunparse(
                    parsed._replace(scheme=new_scheme or parsed.scheme, netloc=new_host)
                )
                count += 1
            if not count:
                return 0
            live_path, _vod, _series, _epg, _meta = self.paths()
            atomic_write_json(
                live_path,
                {
                    "updated_at": self.data.updated_at,
                    "source": self.data.source or "m3u",
                    "categories": self.data.categories,
                    "streams": self.data.streams,
                },
            )
            return count

    def live_playback_url(self, stream_id: str) -> str:
        row = self.data.by_id.get(str(stream_id or "").strip()) or {}
        return str(row.get("playback_url") or "").strip()

    def live_categories(self) -> list[dict[str, Any]] | None:
        if not self.has_live():
            return None
        return [
            row
            for row in self.data.categories
            if self.live_group_visible(str(row.get("category_name") or ""))
        ]

    def live_streams(self, category_id: str) -> list[dict[str, Any]] | None:
        if not self.has_live():
            return None
        cid = str(category_id or "").strip()
        if not cid:
            return []
        cat = next(
            (
                row
                for row in self.data.categories
                if str(row.get("category_id") or "") == cid
            ),
            None,
        )
        if not cat:
            return []
        group_name = str(cat.get("category_name") or "")
        if not self.live_group_visible(group_name):
            return []
        rows = self.data.by_cat.get(cid, [])
        return [self.decorate(stream) for stream in rows]

    def _library_categories(self, lib: ItemLibrary) -> list[dict[str, Any]] | None:
        if not lib.items:
            return None
        return [
            row
            for row in lib.categories
            if is_wanted_library_group(str(row.get("category_name") or ""))
        ]

    def _library_items(self, lib: ItemLibrary, category_id: str) -> list[dict[str, Any]] | None:
        if not lib.items:
            return None
        cid = str(category_id or "").strip()
        if not cid:
            return []
        cat = next(
            (row for row in lib.categories if str(row.get("category_id") or "") == cid),
            None,
        )
        if not cat or not is_wanted_library_group(str(cat.get("category_name") or "")):
            return []
        return list(lib.by_cat.get(cid, []))

    def vod_categories(self) -> list[dict[str, Any]] | None:
        return self._library_categories(self.vod)

    def vod_streams(self, category_id: str) -> list[dict[str, Any]] | None:
        rows = self._library_items(self.vod, category_id)
        if rows is None:
            return None
        return [self.paint_library_item(row, "movie") for row in rows]

    def series_categories(self) -> list[dict[str, Any]] | None:
        return self._library_categories(self.series)

    def series_list(self, category_id: str) -> list[dict[str, Any]] | None:
        rows = self._library_items(self.series, category_id)
        if rows is None:
            return None
        return [self.paint_library_item(row, "series") for row in rows]

    def paint_library_item(self, item: dict[str, Any], kind: str) -> dict[str, Any]:
        store = self.tmdb
        if store is None:
            out = dict(item)
            out.setdefault("display_name", out.get("name") or "")
            out.setdefault(
                "poster",
                out.get("stream_icon") or out.get("cover") or out.get("cover_big") or "",
            )
            out.setdefault("backdrop", "")
            return out
        return store.paint(item, kind)

    def library_home(self, kind: str, *, per_group: int = 24) -> dict[str, Any]:
        """Featured title plus Magnum groups with a short poster list. Memory only."""
        series = kind == "series"
        lib = self.series if series else self.vod
        id_key = "series_id" if series else "stream_id"
        paint_kind = "series" if series else "movie"
        limit = max(1, int(per_group))
        cats = self._library_categories(lib) or []
        groups: list[dict[str, Any]] = []
        featured_raw: dict[str, Any] | None = None
        featured_score = -1.0
        store = self.tmdb
        for cat in cats:
            cid = str(cat.get("category_id") or "")
            raw_items = list(lib.by_cat.get(cid, []))
            preview = [self.paint_library_item(row, paint_kind) for row in raw_items[:limit]]
            groups.append(
                {
                    "category_id": cid,
                    "category_name": cat.get("category_name") or cid,
                    "stream_count": len(raw_items),
                    "items": preview,
                }
            )
            for row in raw_items:
                score = _home_feature_score_raw(row, paint_kind, store)
                if score > featured_score:
                    featured_score = score
                    featured_raw = row
        featured = self.paint_library_item(featured_raw, paint_kind) if featured_raw else None
        if featured is None and groups:
            for group in groups:
                if group["items"]:
                    featured = group["items"][0]
                    break
        return {
            "kind": paint_kind,
            "featured": featured,
            "groups": groups,
            "id_key": id_key,
        }

    def decorate(self, stream: dict[str, Any], *, guide: bool = True) -> dict[str, Any]:
        out = dict(stream)
        out.pop("playback_url", None)
        out.pop("url", None)
        out.pop("direct_source", None)
        current, nxt = self.now_next_for_stream(out)
        title = (current or {}).get("title") or ""
        if not title:
            extra = decode_xtream_text(str(out.get("title") or ""))
            name = str(out.get("name") or "").strip()
            if extra and extra.lower() != name.lower():
                title = extra
        out["now_title"] = title
        out["next_title"] = (nxt or {}).get("title") or ""
        if current:
            if current.get("start"):
                out["now_start"] = current["start"]
            if current.get("stop"):
                out["now_stop"] = current["stop"]
            if current.get("desc"):
                out["now_desc"] = current["desc"]
        if guide:
            window = self.guide_window_for_stream(out)
            if window:
                out["guide"] = window
        return out

    def describe_media(self, kind: str, stream_id: str) -> tuple[str, str]:
        """Cheap in-memory title/detail for owner presence. Never hits the panel."""
        sid = str(stream_id or "").strip()
        if not sid:
            return "", ""
        try:
            if kind == "live":
                row = self.data.by_id.get(sid) or {}
                name = str(row.get("name") or "").strip() or f"Live {sid}"
                current, _nxt = self.now_next_for_stream(row) if row else (None, None)
                detail = str((current or {}).get("title") or row.get("category_name") or "").strip()
                return name, detail
            if kind == "movie":
                row = self.vod.by_id.get(sid) or {}
                name = str(row.get("name") or "").strip() or f"Movie {sid}"
                return name, str(row.get("category_name") or "").strip()
            if kind == "series":
                return f"Episode {sid}", "Series"
        except Exception:  # noqa: BLE001
            return sid, kind
        return sid, kind

    def now_next_for_stream(
        self, stream: dict[str, Any], now: int | None = None
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        rows = self._epg_rows_for_stream(stream)
        if not rows:
            return None, None
        current, nxt = self._now_next_from_rows(rows, now)
        if current:
            return current, nxt
        stamp = int(now or time.time())
        rest: list[dict[str, Any]] = []
        for row in rows:
            try:
                if int(row["stop"]) > stamp:
                    rest.append(row)
            except (KeyError, TypeError, ValueError):
                continue
        if not rest:
            return None, None
        return rest[0], rest[1] if len(rest) > 1 else None

    def now_next(self, epg_id: str, now: int | None = None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        rows = self._epg_rows(epg_id)
        if not rows:
            return None, None
        return self._now_next_from_rows(rows, now)

    def _epg_rows_for_stream(self, stream: dict[str, Any]) -> list[dict[str, Any]] | None:
        return self._epg_rows(
            str(stream.get("epg_channel_id") or ""),
            str(stream.get("stream_id") or ""),
            str(stream.get("name") or ""),
        )

    def _epg_rows(self, *keys: str) -> list[dict[str, Any]] | None:
        """First listings found under any key that still have a programme ending in the future.

        A key whose listings have all finished is skipped, so stale data under one key
        cannot hide fresh data under the next.
        """
        stamp = int(time.time())
        fallback: list[dict[str, Any]] | None = None
        for raw in keys:
            key = str(raw or "").strip()
            if not key:
                continue
            candidates = [self.data.epg.get(key) or self.data.epg.get(key.lower())]
            mapped = self.data.aliases.get(norm_epg_key(key))
            if not mapped and "." in key:
                mapped = self.data.aliases.get(norm_epg_key(key.rsplit(".", 1)[0]))
            if mapped:
                candidates.append(self.data.epg.get(mapped) or self.data.epg.get(mapped.lower()))
            for rows in candidates:
                if not rows:
                    continue
                if _has_future_row(rows, stamp):
                    return rows
                if fallback is None:
                    fallback = rows
        return fallback

    def _now_next_from_rows(
        self, rows: list[dict[str, Any]], now: int | None = None
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        stamp = int(now or time.time())
        current = None
        nxt = None
        for row in rows:
            try:
                start = int(row["start"])
                stop = int(row["stop"])
            except (KeyError, TypeError, ValueError):
                continue
            if start <= stamp < stop:
                current = row
            elif start >= stamp:
                nxt = row
                break
        return current, nxt

    def guide_window_for_stream(
        self,
        stream: dict[str, Any],
        *,
        ahead: int = 8 * 3600,
        behind: int = 20 * 60,
        limit: int = 18,
    ) -> list[dict[str, Any]]:
        """Compact on-now + upcoming blocks for the TV guide grid. No descriptions."""
        rows = self._epg_rows_for_stream(stream)
        if not rows:
            return []
        now = int(time.time())
        lo = now - behind
        hi = now + ahead
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                start = int(row["start"])
                stop = int(row["stop"])
            except (KeyError, TypeError, ValueError):
                continue
            if stop <= lo or start >= hi:
                continue
            out.append(
                {
                    "title": str(row.get("title") or "").strip(),
                    "start": start,
                    "stop": stop,
                }
            )
            if len(out) >= limit:
                break
        return out

    def listings_for_stream(self, stream_id: str, *, limit: int = 16) -> list[dict[str, Any]] | None:
        if not self.data.epg:
            return None
        stream = self.data.by_id.get(str(stream_id).strip())
        if not stream:
            return None
        rows = self._epg_rows_for_stream(stream)
        if not rows:
            return None
        stamp = int(time.time()) - 60
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                stop = int(row["stop"])
                start = int(row["start"])
            except (KeyError, TypeError, ValueError):
                continue
            if stop <= stamp:
                continue
            out.append(
                {
                    "title": row.get("title") or "",
                    "description": row.get("desc") or "",
                    "start_timestamp": start,
                    "stop_timestamp": stop,
                    "start": start,
                    "end": stop,
                }
            )
            if len(out) >= limit:
                break
        return out or None

    def _category_names(self, categories: list[dict[str, Any]]) -> dict[str, str]:
        return {
            str(row.get("category_id") or ""): str(row.get("category_name") or "").strip()
            for row in categories
            if str(row.get("category_id") or "").strip()
        }

    def _group_label(self, item: dict[str, Any], names: dict[str, str]) -> str:
        labels: list[str] = []
        for cid in category_ids_of(item):
            label = names.get(cid)
            if label and label not in labels:
                labels.append(label)
        return labels[0] if labels else ""

    def _take_hits(
        self, ranked: list[tuple[int, str, dict[str, Any]]], limit: int
    ) -> list[dict[str, Any]]:
        ranked.sort(key=lambda row: (-row[0], row[1]))
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for _score, key, item in ranked:
            if key in seen:
                continue
            seen.add(key)
            out.append(item)
            if len(out) >= limit:
                break
        return out

    def _library_search_fields(
        self, item: dict[str, Any], kind: str
    ) -> tuple[list[str], list[str]]:
        raw = str(item.get("name") or "")
        cleaned, year = clean_title(raw)
        sid = str(item.get("series_id" if kind == "series" else "stream_id") or "")
        meta = self.tmdb.get(kind, sid) if self.tmdb and sid else None
        names = [raw]
        if cleaned and cleaned.casefold() != raw.casefold():
            names.append(cleaned)
        plot = str(item.get("plot") or "")
        if meta and meta.get("matched"):
            title = str(meta.get("title") or "")
            if title:
                names.append(title)
            plot = str(meta.get("plot") or "") or plot
            if meta.get("year"):
                year = meta.get("year")
        extras = [
            plot[:240],
            str(item.get("genre") or ""),
            str(year or ""),
            str(item.get("director") or ""),
        ]
        if kind == "series":
            extras.append(str(item.get("cast") or ""))
        return names, extras

    def _best_title_score(self, query: str, names: list[str], extras: list[str]) -> tuple[int, str]:
        best_s, best_w = 0, ""
        for name in names:
            score, why = score_search(query, name, [])
            if score > best_s:
                best_s, best_w = score, why
        if best_s >= 76:
            return best_s, best_w
        score, why = score_search(query, names[0] if names else "", extras)
        if score > best_s:
            return score, why
        return best_s, best_w

    def _search_hit_payload(
        self, item: dict[str, Any], kind: str, names: dict[str, str]
    ) -> dict[str, Any]:
        painted = self.paint_library_item(item, kind)
        group = self._group_label(item, names)
        title = str(painted.get("display_name") or painted.get("name") or "")
        plot = str(painted.get("plot") or "")[:240]
        genre = str(painted.get("genre") or "")
        poster = painted.get("poster") or ""
        if kind == "series":
            return {
                "kind": "series",
                "series_id": str(item.get("series_id") or ""),
                "name": title,
                "display_name": title,
                "cover": poster or item.get("cover") or "",
                "poster": poster,
                "backdrop": painted.get("backdrop") or "",
                "year": painted.get("year"),
                "tmdb_rating": painted.get("tmdb_rating"),
                "plot": plot,
                "genre": genre,
                "category_name": group,
            }
        return {
            "kind": "movie",
            "stream_id": str(item.get("stream_id") or ""),
            "name": title,
            "display_name": title,
            "stream_icon": poster or item.get("stream_icon") or "",
            "poster": poster,
            "backdrop": painted.get("backdrop") or "",
            "year": painted.get("year"),
            "tmdb_rating": painted.get("tmdb_rating"),
            "container_extension": item.get("container_extension") or "mp4",
            "plot": plot,
            "genre": genre,
            "category_name": group,
        }

    def search(self, query: str, *, per_kind: int = 40, kind: str = "all") -> dict[str, Any]:
        """Live + movies + shows. Ranked against names first; does not hit the panel."""
        text = (query or "").strip()
        want = (kind or "all").strip().lower()
        want_live = want in {"all", "live", "tv"}
        want_movie = want in {"all", "movie", "movies", "vod"}
        want_series = want in {"all", "series", "show", "shows"}
        if want_movie and not want_live and not want_series:
            per_kind = max(int(per_kind), 80)
        if want_series and not want_live and not want_movie:
            per_kind = max(int(per_kind), 80)
        if len(text) < 2:
            return {"query": text, "kind": want, "live": [], "movies": [], "series": []}

        live_hits: list[tuple[int, str, dict[str, Any]]] = []
        movie_ranked: list[tuple[int, str, dict[str, Any]]] = []
        series_ranked: list[tuple[int, str, dict[str, Any]]] = []

        if want_live:
            live_names = self._category_names(self.data.categories)
            for stream in self.data.streams:
                group = self._group_label(stream, live_names)
                if not self.live_group_visible(group):
                    continue
                decorated = self.decorate(stream, guide=False)
                score, why = score_search(
                    text,
                    str(decorated.get("name") or ""),
                    [
                        str(decorated.get("now_title") or ""),
                        str(decorated.get("next_title") or ""),
                    ],
                )
                if score <= 0:
                    continue
                sid = str(stream.get("stream_id") or "")
                if why == "Details" and decorated.get("now_title"):
                    match = str(decorated.get("now_title") or "")
                else:
                    match = group or why
                live_hits.append(
                    (
                        score,
                        str(decorated.get("name") or "").lower(),
                        {
                            "kind": "live",
                            "stream_id": sid,
                            "name": decorated.get("name") or "",
                            "stream_icon": decorated.get("stream_icon") or "",
                            "num": decorated.get("num"),
                            "now_title": decorated.get("now_title") or "",
                            "next_title": decorated.get("next_title") or "",
                            "now_start": decorated.get("now_start"),
                            "now_stop": decorated.get("now_stop"),
                            "category_name": group,
                            "match": match,
                        },
                    )
                )

        if want_movie:
            for item in self.vod.items:
                names, extras = self._library_search_fields(item, "movie")
                score, _why = self._best_title_score(text, names, extras)
                if score <= 0:
                    continue
                movie_ranked.append((score, str(item.get("stream_id") or ""), item))

        if want_series:
            for item in self.series.items:
                names, extras = self._library_search_fields(item, "series")
                score, _why = self._best_title_score(text, names, extras)
                if score <= 0:
                    continue
                series_ranked.append((score, str(item.get("series_id") or ""), item))

        vod_names = self._category_names(self.vod.categories) if want_movie else {}
        series_names = self._category_names(self.series.categories) if want_series else {}
        movies = [
            self._search_hit_payload(item, "movie", vod_names)
            for item in self._take_hits(movie_ranked, per_kind)
        ]
        series = [
            self._search_hit_payload(item, "series", series_names)
            for item in self._take_hits(series_ranked, per_kind)
        ]
        return {
            "query": text,
            "kind": want,
            "live": self._take_hits(live_hits, per_kind) if want_live else [],
            "movies": movies,
            "series": series,
        }
