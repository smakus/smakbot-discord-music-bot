"""
Smakbot: SomaFM internet radio (https://somafm.com), for the somafm command.

SomaFM publishes its channels as JSON (id, title, genre, description and
playlist files per format). A channel is asked for by name as people say it
("groove salad", "secret agent", "beatblender", "drone zone"); find_channel()
picks the best match. Each channel has playlists (.pls) listing a few mirror
stream URLs; stream_url() takes the highest-quality one, 256k MP3 where SomaFM
has it (https://ice2.somafm.com/groovesalad-256-mp3), else 128k AAC. It is
queued as a stream, like the stream command, without yt-dlp (which would try
to read an endless stream).

The channel list is cached for CHANNELS_TTL; if SomaFM can't be reached, the
last list is used when there is one.

While a channel plays, now_playing() reads what's on it from SomaFM's song
list (artist, title, album), polled once a minute (NOW_PLAYING_POLL) by the bot:
it becomes the Discord status and the status API's artist/track.
"""

import difflib
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

log = logging.getLogger(__name__)

CHANNELS_URL = "https://api.somafm.com/channels.json"
CHANNELS_TTL = 6 * 3600
SONGS_URL = "https://api.somafm.com/songs/{id}.json"
NOW_PLAYING_POLL = 60  # once a minute: kind to SomaFM; a track change shows up within a minute
TIMEOUT = aiohttp.ClientTimeout(total=10)

Channel = Dict[str, Any]

_cache: Tuple[float, List[Channel]] = (0.0, [])


def _squash(text: str) -> str:
    """'Groove Salad Classic' -> 'groovesaladclassic'."""
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _query(text: str) -> str:
    """What was asked for, without "SomaFM" or "radio" around it."""
    q = re.sub(r"\b(?:soma\s*fm|soma|radio|station|channel|stream)\b", " ", str(text or ""), flags=re.I)
    return _squash(q)


def find_channel(channels: List[Channel], asked: str) -> Optional[Channel]:
    """
    The channel meant by `asked`: its id or title exactly, then the one whose
    id or title starts with it, then contains it (shortest first, so "groove
    salad" is Groove Salad rather than Groove Salad Classic), then a close
    spelling ("grove salad"). None if nothing is close.
    """
    want = _query(asked)
    if not want:
        return None
    keyed = [(c, _squash(c.get("id", "")), _squash(c.get("title", ""))) for c in channels]
    for test in (
        lambda i, t: want in (i, t),
        lambda i, t: i.startswith(want) or t.startswith(want),
        lambda i, t: want in i or want in t,
    ):
        hits = [(c, i, t) for c, i, t in keyed if test(i, t)]
        if hits:
            return min(hits, key=lambda h: len(h[2]))[0]
    names = {t: c for c, _, t in keyed}
    names.update({i: c for c, i, _ in keyed})
    close = difflib.get_close_matches(want, list(names), n=1, cutoff=0.75)
    return names[close[0]] if close else None


def playlists_by_quality(channel: Channel) -> List[str]:
    """
    The channel's .pls URLs, most promising first: the "highest" ones (MP3 and
    AAC), then high, then low. Which "highest" one is better is only known from
    the stream URLs inside them (see stream_rank), so both are tried.
    """
    rank = {"highest": 0, "high": 1, "low": 2}
    playlists = sorted(channel.get("playlists") or [], key=lambda p: rank.get(p.get("quality"), 9))
    return [p["url"] for p in playlists if p.get("url")]


def stream_rank(url: str) -> Tuple[int, int]:
    """
    How good a stream is, from its URL (https://ice2.somafm.com/groovesalad-256-mp3):
    bitrate first, then AAC over MP3 at the same bitrate (AAC sounds better at
    128k). Unknown → (0, 0).
    """
    m = re.search(r"-(\d+)-(mp3|aacp?)$", str(url or "").rstrip("/"), flags=re.I)
    if not m:
        return (0, 0)
    return (int(m.group(1)), 1 if m.group(2).lower() == "aac" else 0)


def parse_pls(text: str) -> List[str]:
    """The stream URLs in a .pls playlist, in order (File1=, File2=, …)."""
    found = []
    for line in str(text or "").splitlines():
        m = re.match(r"\s*File(\d+)\s*=\s*(\S+)", line, flags=re.I)
        if m and m.group(2).lower().startswith(("http://", "https://")):
            found.append((int(m.group(1)), m.group(2)))
    return [url for _, url in sorted(found)]


def by_genre(channels: List[Channel]) -> List[Tuple[str, List[Channel]]]:
    """Channels grouped by their first genre, genres A–Z, titles A–Z within."""
    groups: Dict[str, List[Channel]] = {}
    for c in channels:
        genre = (str(c.get("genre") or "other").split("|")[0].strip() or "other").lower()
        groups.setdefault(genre, []).append(c)
    return [(g, sorted(cs, key=lambda c: str(c.get("title", "")).lower())) for g, cs in sorted(groups.items())]


async def get_channels(session: aiohttp.ClientSession) -> List[Channel]:
    """SomaFM's channels, from the cache when it's fresh."""
    global _cache
    at, channels = _cache
    if channels and time.time() - at < CHANNELS_TTL:
        return channels
    try:
        async with session.get(CHANNELS_URL, timeout=TIMEOUT) as res:
            res.raise_for_status()
            data = await res.json(content_type=None)
        channels = [c for c in data.get("channels", []) if c.get("id") and c.get("playlists")]
        if channels:
            _cache = (time.time(), channels)
    except Exception as e:  # pylint: disable=broad-exception-caught
        if not channels:
            raise
        log.warning("Couldn't refresh the SomaFM channel list (%s), using the cached one", e)
    return channels


async def _first_stream(session: aiohttp.ClientSession, pls: str) -> Optional[str]:
    """The first stream URL in a .pls playlist, or None if it can't be read."""
    try:
        async with session.get(pls, timeout=TIMEOUT) as res:
            res.raise_for_status()
            urls = parse_pls(await res.text())
    except Exception as e:  # pylint: disable=broad-exception-caught
        log.warning("SomaFM playlist %s failed: %s", pls, e)
        return None
    return urls[0] if urls else None


async def stream_url(session: aiohttp.ClientSession, channel: Channel) -> Optional[str]:
    """
    The channel's best stream: the highest bitrate among its "highest"
    playlists (256k MP3 where SomaFM has it, else 128k AAC over 128k MP3).
    If none of those can be read, the first lower-quality one that can.
    """
    playlists = channel.get("playlists") or []
    top = [p["url"] for p in playlists if p.get("quality") == "highest" and p.get("url")]
    found = [u for u in [await _first_stream(session, pls) for pls in top] if u]
    if found:
        return max(found, key=stream_rank)
    for pls in playlists_by_quality(channel):
        if pls not in top:
            url = await _first_stream(session, pls)
            if url:
                return url
    return None


def stream_info(channel: Channel, url: str) -> Dict[str, Any]:
    """
    The entry info for queueing a channel's stream (bot wraps it in a
    YtdlpResponseDict). __input_subject is what a stream entry plays: without
    it the entry has no URL and playback fails (it did, before this).
    """
    title = f"SomaFM: {channel.get('title', channel['id'])}"
    return {
        "title": title,
        "extractor": None,
        "url": url,
        "__input_subject": url,
        "__force_stream": True,
        "somafm_id": channel["id"],
        "somafm_channel": channel.get("title", channel["id"]),
    }


async def now_playing(session: aiohttp.ClientSession, channel_id: str) -> Optional[Dict[str, str]]:
    """The track on a channel now, {artist, title, album}, or None."""
    async with session.get(SONGS_URL.format(id=channel_id), timeout=TIMEOUT) as res:
        res.raise_for_status()
        data = await res.json(content_type=None)
    songs = data.get("songs") or []
    if not songs:
        return None
    song = songs[0]
    title = str(song.get("title") or "").strip()
    if not title:
        return None
    return {
        "artist": str(song.get("artist") or "").strip(),
        "title": title,
        "album": str(song.get("album") or "").strip(),
    }
