"""
Smakbot: internet radio stations from any number of providers, all treated
alike: same naming, same stream command, same now-playing display, same stats.

A provider only knows where its stations come from:
  - SomaFM (somafm.py): its published channel list, 50-odd channels.
  - Stations listed in config/radio_stations.json (StaticStations): Jazz24,
    and any station added there later. Re-read when the file changes.

Each station is a plain dict:
    {"key": "somafm:groovesalad", "provider": "SomaFM", "id": "groovesalad",
     "title": "Groove Salad", "name": "SomaFM: Groove Salad",
     "genre": "ambient|electronica", "description": "...", "listeners": 512,
     "url": "https://somafm.com/groovesalad/"}
"url" is the station's own address: what the stream command is given to play
it (Luna gets it from the status API's /stations). The stream command also
knows a station by any of its direct stream URLs. Keys starting with "_" are
the provider's own and never leave this module.

There is no command per provider: the generic stream command plays a
station's URL, and Luna's LLM picks the station.
"""

import difflib
import json
import logging
import pathlib
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import aiohttp

log = logging.getLogger(__name__)

Station = Dict[str, Any]

RADIO_STATIONS_FILE = "radio_stations.json"
NOW_PLAYING_POLL = 60  # once a minute: kind to the providers


# ── names ────────────────────────────────────────────────────────────────────

_ONES = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if w != "_"}
_TENS_RE = re.compile(r"\b(" + "|".join(_TENS) + r")(?:[\s-]+(" + "|".join(list(_ONES)[1:10]) + r"))?\b")
_ONES_RE = re.compile(r"\b(" + "|".join(_ONES) + r")\b")


def _digits(text: str) -> str:
    """'jazz twenty four' -> 'jazz 24', 'deep space one' -> 'deep space 1'."""
    text = _TENS_RE.sub(lambda m: str(_TENS[m.group(1)] + _ONES.get(m.group(2) or "", 0)), text.lower())
    return _ONES_RE.sub(lambda m: str(_ONES[m.group(1)]), text)


def squash(text: str) -> str:
    """How names are compared: 'Jazz 24' and 'jazz twenty-four' -> 'jazz24'."""
    return re.sub(r"[^a-z0-9]", "", _digits(str(text or "")))


def display_name(provider: str, title: str) -> str:
    """'SomaFM: Groove Salad'; just 'Jazz24' when the station is its provider."""
    if not provider or squash(title).startswith(squash(provider)):
        return title
    return f"{provider}: {title}"


def make_station(provider: str, sid: str, title: str, url: str, **extra: Any) -> Station:
    """A station dict (see the module docstring)."""
    return {
        "key": f"{squash(provider)}:{sid}",
        "provider": provider,
        "id": sid,
        "title": title,
        "name": display_name(provider, title),
        "genre": extra.pop("genre", "") or "",
        "description": extra.pop("description", "") or "",
        "listeners": extra.pop("listeners", None),
        "url": url,
        **extra,
    }


def public(station: Station) -> Station:
    """The station without its provider's private keys, for the status API."""
    return {k: v for k, v in station.items() if not k.startswith("_")}


def _queries(asked: str, providers: List[str]) -> List[str]:
    """
    What was asked for, compared as squash() does, without the words around a
    station name ("radio", "station", "stream", "on SomaFM"); with the
    provider's name, then without it ("somafm groove salad", "groovesalad").
    """
    text = re.sub(r"\b(?:internet\s+)?(?:radio|station|channel|stream)s?\b", " ", _digits(str(asked or "")))
    out = [squash(text)]
    for p in providers:
        pattern = r"\b(?:(?:on|from|off)\s+)?" + r"\s*".join(map(re.escape, _digits(p).replace(" ", ""))) + r"(?:'s)?\b"
        stripped = squash(re.sub(pattern, " ", text, flags=re.I))
        if stripped and stripped not in out:
            out.append(stripped)
    return [q for q in out if q]


def find_station(stations: List[Station], asked: str) -> Tuple[Optional[Station], List[Station]]:
    """
    The station meant by `asked` and, when there is none, the closest few.
    Tried in order: an exact id or name, a name that starts with it, then one
    that contains it (shortest first, so "groove salad" is Groove Salad rather
    than Groove Salad Classic), then a close spelling ("grove salad").
    """
    wants = _queries(asked, sorted({s["provider"] for s in stations}, key=len, reverse=True))
    if not wants:
        return None, []
    keyed = [
        (s, {squash(s["id"]), squash(s["title"]), squash(s["provider"] + s["title"])})
        for s in stations
    ]
    for test in (
        lambda want, n: want == n,
        lambda want, n: n.startswith(want),
        lambda want, n: want in n,
    ):
        for want in wants:
            hits = [s for s, names in keyed if any(test(want, n) for n in names)]
            if hits:
                return min(hits, key=lambda s: len(s["title"])), []
    names: Dict[str, Station] = {}
    for s, ns in keyed:
        for n in ns:
            names.setdefault(n, s)
    for want in wants:
        close = difflib.get_close_matches(want, list(names), n=1, cutoff=0.75)
        if close:
            return names[close[0]], []
    closest: List[Station] = []
    for n in difflib.get_close_matches(wants[-1], list(names), n=8, cutoff=0.4):
        if names[n] not in closest:
            closest.append(names[n])
    return None, closest[:3]


# ── URLs ─────────────────────────────────────────────────────────────────────

def norm_url(url: str) -> str:
    """'https://www.Jazz24.org/?x=1' -> 'jazz24.org' (host without www, path, no query)."""
    parts = urlsplit(str(url or "").strip())
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host + parts.path.rstrip("/")


# ── providers ────────────────────────────────────────────────────────────────

class Provider:
    """Where some stations come from. Subclasses override what differs."""

    async def stations(self, session: aiohttp.ClientSession) -> List[Station]:
        raise NotImplementedError

    def match_url(self, station: Station, url: str) -> Optional[str]:
        """'stream' if `url` is one of the station's streams, 'page' if it's the station's own URL."""
        u = norm_url(url)
        if u and u in {norm_url(s) for s in station.get("_streams", [])}:
            return "stream"
        if u and u == norm_url(station.get("url", "")):
            return "page"
        return None

    async def stream_url(self, session: aiohttp.ClientSession, station: Station) -> Optional[str]:
        """The station's best stream."""
        streams = station.get("_streams") or []
        return streams[0] if streams else None

    async def now_playing(self, session: aiohttp.ClientSession, station: Station) -> Optional[Dict[str, str]]:
        """The track on the station now, {artist, title, album}, or None (unknown)."""
        return None


class StaticStations(Provider):
    """
    Stations listed in a JSON file (config/radio_stations.json):
        {"stations": [{"provider": "Jazz24", "id": "jazz24", "title": "Jazz24",
                       "genre": "jazz", "description": "...",
                       "url": "https://www.jazz24.org/",
                       "streams": ["https://.../6285_128k"]}]}
    "streams": best first. A missing file means no stations from it.
    """

    label = RADIO_STATIONS_FILE

    def __init__(self, path: pathlib.Path) -> None:
        self.path = pathlib.Path(path)
        self._loaded: Tuple[float, List[Station]] = (-1.0, [])

    async def stations(self, session: aiohttp.ClientSession) -> List[Station]:
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            return []
        if mtime != self._loaded[0]:
            found = []
            try:
                for s in json.loads(self.path.read_text(encoding="utf-8")).get("stations", []):
                    if s.get("id") and s.get("streams") and s.get("url"):
                        found.append(make_station(
                            s.get("provider") or s.get("title") or s["id"], s["id"],
                            s.get("title") or s["id"], s["url"],
                            genre=s.get("genre"), description=s.get("description"),
                            _streams=list(s["streams"]),
                        ))
            except (OSError, ValueError, AttributeError) as e:
                log.warning("Could not read %s (%s); keeping the stations read before.", self.path, e)
                return self._loaded[1]
            self._loaded = (mtime, found)
        return self._loaded[1]


class Radio:
    """All the providers' stations as one list."""

    def __init__(self, providers: List[Provider]) -> None:
        self.providers = providers

    async def stations(self, session: Optional[aiohttp.ClientSession]) -> Tuple[List[Station], List[str]]:
        """Every station, and the providers that couldn't be reached."""
        found: List[Station] = []
        down: List[str] = []
        for p in self.providers:
            try:
                for s in await p.stations(session):  # type: ignore[arg-type]
                    found.append({**s, "_provider": p})
            except Exception as e:  # pylint: disable=broad-exception-caught
                log.warning("Radio stations from %s failed: %s", type(p).__name__, e)
                down.append(getattr(p, "label", type(p).__name__))
        return found, down

    async def find(self, session: Optional[aiohttp.ClientSession], asked: str) -> Tuple[Optional[Station], List[Station]]:
        stations, _ = await self.stations(session)
        return find_station(stations, asked)

    async def station_for_url(self, session: Optional[aiohttp.ClientSession], url: str) -> Tuple[Optional[Station], Optional[str]]:
        """The station `url` belongs to and how ('stream' or 'page'), or (None, None)."""
        stations, _ = await self.stations(session)
        for s in stations:
            how = s["_provider"].match_url(s, url)
            if how:
                return s, how
        return None, None

    async def by_key(self, session: Optional[aiohttp.ClientSession], key: str) -> Optional[Station]:
        stations, _ = await self.stations(session)
        return next((s for s in stations if s["key"] == key), None)

    @staticmethod
    async def stream_url(session: aiohttp.ClientSession, station: Station) -> Optional[str]:
        return await station["_provider"].stream_url(session, station)

    @staticmethod
    async def now_playing(session: aiohttp.ClientSession, station: Station) -> Optional[Dict[str, str]]:
        return await station["_provider"].now_playing(session, station)


def stream_info(station: Station, url: str) -> Dict[str, Any]:
    """
    The entry info for queueing a station's stream (the bot wraps it in a
    YtdlpResponseDict). __input_subject is what a stream entry plays: without
    it the entry has no URL and playback fails (it did, in December 2026).
    """
    return {
        "title": station["name"],
        "extractor": None,
        "url": url,
        "__input_subject": url,
        "__force_stream": True,
        "radio_key": station["key"],
        "radio_provider": station["provider"],
        "radio_station": station["title"],
        "radio_name": station["name"],
    }
