"""
Smakbot: a small read-only HTTP endpoint saying what is playing, so other bots
on the same machine (Luna) can know without parsing chat messages.

    GET /now-playing[?guild=<id>]

Answers JSON for that guild's player (or the first one, without ?guild):

    {"playing": true, "paused": false, "title": "...", "artist": "...",
     "track": "...", "uploader": "...", "url": "...", "requested_by": "...",
     "elapsed": 73.2, "duration": 212.0, "stream": false, "voice_channel": "..."}

or {"playing": false} when nothing is. What comes next is in /queue.

    GET /queue[?guild=<id>]

The player's whole state: what is playing, everything queued after it, and
how long until the queue runs out (seconds):

    {"playing": true, "paused": false, "repeat": "off",
     "now_playing": {"title": "...", "artist": "...", "track": "...",
                     "uploader": "...", "url": "...", "requested_by": "...",
                     "elapsed": 73.2, "duration": 212.0, "remaining": 138.8},
     "queue": {"count": 12, "duration": 2460.0, "ends_in": 2598.8,
               "unknown_durations": 0,
               "songs": [{"position": 1, "title": "...", "requested_by": "...",
                          "duration": 225.0, "starts_in": 138.8}, ...]}}

"songs" lists at most 50; "count" and the times cover the whole queue.
"stream" (now playing and each queued song) is true for a live stream, which
plays until skipped, so everything queued after it waits.
"unknown_durations" counts songs with no known length (streams), which the
times leave out. "repeat" is "off", "song" or "queue"; while it repeats the
queue never ends, so "ends_in" is null. Nothing playing: "now_playing" is
null, and with an empty queue too {"playing": false, ...} still carries the
"queue" block (count 0).

    GET /top-songs[?count=<n>]

The most played songs in the audio cache, the same list !playtop queues
(count 1-50, default 10):

    {"songs": [{"title": "...", "plays": 13}, ...]}

    GET /top-songs?user=<name, user ID or mention>[&count=<n>]

The songs that person asked for most (request_history.py), whether or not
they are online. The name may be loose ("smak", "smackus"):

    {"user": "smakus", "songs": [{"title": "...", "requests": 4}, ...]}

or, when the name doesn't pick out one person,
{"user": null, "matches": ["closest", "names"]} (empty: nobody like that).
A known person who hasn't asked for anything yet gets "songs": [].

    GET /top-requesters[?count=<n>]

Who asks for the most songs (count 1-50, default 10), most first:

    {"requesters": [{"user": "smakus", "requests": 248, "songs": 192,
                     "top_song": "..."}, ...]}

("songs": how many different songs they asked for.)

    GET /top-streams[?count=<n>]

The most streamed radio channels (stream_history.py), kept apart from the
song stats above (count 1-50, default 10):

    {"streams": [{"channel": "groovesalad", "title": "Groove Salad",
                  "plays": 4, "minutes": 152, "top_listener": "smakus",
                  "last": 1797397330.0}, ...]}

    GET /stations[?genre=<text>]

Every internet radio station smakbot knows (radio.py), from all providers
alike (SomaFM, config/radio_stations.json), most listeners first where known.
"url" is what the stream command is given to play one. genre= keeps those
whose genre, name or description mentions it:

    {"stations": [{"key": "somafm:groovesalad", "provider": "SomaFM",
                   "id": "groovesalad", "title": "Groove Salad",
                   "name": "SomaFM: Groove Salad", "genre": "ambient|electronica",
                   "description": "...", "listeners": 512,
                   "url": "https://somafm.com/groovesalad/"}, ...],
     "unavailable": ["SomaFM"]}   ("unavailable": providers that couldn't be reached)

    GET /stations?name=<as people say it>

The station meant ("groove salad", "jazz 24", "secret agent on soma fm"),
matched as smakbot matches it, or the closest few when none is:

    {"station": {...} or null, "closest": [{...}, ...], "unavailable": [...]}

Enabled with StatusApiPort (0 = off).
There is no authentication: publish the port on 127.0.0.1 only.
"""

import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from aiohttp import web

from . import radio

if TYPE_CHECKING:
    from .bot import MusicBot
    from .player import MusicPlayer

log = logging.getLogger(__name__)

QUEUE_LIST_MAX = 50
TOP_SONGS_MAX = 50


def _info(entry: Any, key: str) -> Optional[str]:
    """A metadata field yt-dlp may have filled in, or None."""
    info = getattr(entry, "info", None)
    if info is None:
        return None
    try:
        value = info.get(key, None)
    except AttributeError:
        return None
    return str(value) if value else None


def describe_player(player: "MusicPlayer") -> Dict[str, Any]:
    """What one guild's player is doing, as plain JSON-able data."""
    entry = player.current_entry
    if entry is None or not (player.is_playing or player.is_paused):
        return {"playing": False}
    author = getattr(entry, "author", None)
    channel = getattr(player.voice_client, "channel", None)
    return {
        "playing": True,
        "paused": player.is_paused,
        "title": entry.title,
        # Song metadata, when the source has it (YouTube Music uploads often do).
        "artist": _info(entry, "artist") or _info(entry, "creator"),
        "track": _info(entry, "track"),
        "uploader": _info(entry, "uploader") or _info(entry, "channel"),
        "url": entry.url,
        "requested_by": author.display_name if author else None,
        "elapsed": round(player.progress, 1),
        "duration": entry.duration,
        "stream": _is_stream(entry),
        "voice_channel": channel.name if channel else None,
    }


def _is_stream(entry: Any) -> bool:
    """A live stream (a radio station, !stream): no known length, plays until skipped."""
    return type(entry).__name__ == "StreamPlaylistEntry" and _seconds(entry.duration) is None


def _seconds(value: Any) -> Optional[float]:
    """A duration in seconds, or None when unknown."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return round(seconds, 1) if seconds > 0 else None


def describe_queue(player: Optional["MusicPlayer"]) -> Dict[str, Any]:
    """The player's whole state: now playing, the queue, and its timings."""
    entry = player.current_entry if player else None
    playing = bool(
        player and entry is not None and (player.is_playing or player.is_paused)
    )
    repeat = "off"
    if player and player.repeatsong:
        repeat = "song"
    elif player and player.loopqueue:
        repeat = "queue"

    now = None
    clock: Optional[float] = 0.0  # seconds until the next queued song starts
    if playing and player and entry is not None:
        author = getattr(entry, "author", None)
        duration = _seconds(entry.duration)
        elapsed = round(player.progress, 1)
        remaining = round(max(0.0, duration - elapsed), 1) if duration else None
        now = {
            "title": entry.title,
            "artist": _info(entry, "artist") or _info(entry, "creator"),
            "track": _info(entry, "track"),
            "uploader": _info(entry, "uploader") or _info(entry, "channel"),
            "url": entry.url,
            "requested_by": author.display_name if author else None,
            "elapsed": elapsed,
            "duration": duration,
            "remaining": remaining,
            "stream": _is_stream(entry),
        }
        clock = remaining

    queued = list(player.playlist.entries) if player else []
    songs = []
    total = 0.0
    unknown = 0
    for position, item in enumerate(queued, start=1):
        duration = _seconds(item.duration)
        if position <= QUEUE_LIST_MAX:
            author = getattr(item, "author", None)
            songs.append(
                {
                    "position": position,
                    "title": item.title,
                    "requested_by": author.display_name if author else None,
                    "duration": duration,
                    "stream": _is_stream(item),
                    "starts_in": round(clock, 1) if clock is not None else None,
                }
            )
        if duration is None:
            unknown += 1
            clock = None  # songs after one of unknown length have no start time
        else:
            total += duration
            if clock is not None:
                clock += duration

    ends_in: Optional[float] = None
    if repeat == "off":
        current_left = now["remaining"] if now else 0.0
        if current_left is not None:
            ends_in = round(current_left + total, 1)

    return {
        "playing": playing,
        "paused": bool(player and player.is_paused),
        "repeat": repeat,
        "now_playing": now,
        "queue": {
            "count": len(queued),
            "duration": round(total, 1),
            "ends_in": ends_in,
            "unknown_durations": unknown,
            "songs": songs,
        },
    }


def top_songs(bot: "MusicBot", count: int) -> List[Dict[str, Any]]:
    """The `count` most played cached songs, titles and play counts."""
    return [
        {
            "title": stats.get("title") or bot.filecache.title_from_filename(path.name),
            "plays": int(stats.get("plays", 0)),
        }
        for path, stats in bot.filecache.most_played(count)
    ]


def _members(bot: "MusicBot", guild_id: Optional[str]) -> List[Tuple[int, List[str]]]:
    """(id, names) of the server members, online or not, bots left out."""
    guilds = bot.guilds
    if guild_id and guild_id.isdigit():
        guilds = [g for g in guilds if g.id == int(guild_id)] or guilds
    members = []
    for guild in guilds:
        for m in guild.members:
            if not m.bot:
                members.append((m.id, [m.display_name, m.global_name or "", m.name]))
    return members


def user_top_songs(
    bot: "MusicBot", said: str, count: int, guild_id: Optional[str] = None
) -> Dict[str, Any]:
    """The songs the person `said` names asked for most (see the docstring)."""
    members = _members(bot, guild_id)
    user_id, matches = bot.request_history.find_user(said, members)
    if user_id is None:
        return {"user": None, "matches": matches}
    name = bot.request_history.name_of(user_id)
    if name is None:
        name = next((ns[0] for uid, ns in members if uid == user_id), str(user_id))
    return {"user": name, "songs": bot.request_history.top(user_id, count)}


async def start_status_api(bot: "MusicBot", port: int) -> web.AppRunner:
    """Serve /now-playing, /queue, /top-songs and /top-requesters on 0.0.0.0:port (inside the container)."""

    def player_for(request: web.Request) -> Optional["MusicPlayer"]:
        guild_id = request.query.get("guild")
        if guild_id and guild_id.isdigit():
            return bot.players.get(int(guild_id))
        if bot.players:
            return next(iter(bot.players.values()))
        return None

    async def now_playing(request: web.Request) -> web.Response:
        player = player_for(request)
        return web.json_response(describe_player(player) if player else {"playing": False})

    async def queue(request: web.Request) -> web.Response:
        return web.json_response(describe_queue(player_for(request)))

    async def top(request: web.Request) -> web.Response:
        try:
            count = int(request.query.get("count", "10"))
        except ValueError:
            count = 10
        count = max(1, min(count, TOP_SONGS_MAX))
        user = request.query.get("user", "").strip()
        if user:
            return web.json_response(
                user_top_songs(bot, user, count, request.query.get("guild"))
            )
        return web.json_response({"songs": top_songs(bot, count)})

    async def requesters(request: web.Request) -> web.Response:
        try:
            count = int(request.query.get("count", "10"))
        except ValueError:
            count = 10
        count = max(1, min(count, TOP_SONGS_MAX))
        return web.json_response({"requesters": bot.request_history.top_requesters(count)})

    async def streams(request: web.Request) -> web.Response:
        try:
            count = int(request.query.get("count", "10"))
        except ValueError:
            count = 10
        count = max(1, min(count, TOP_SONGS_MAX))
        return web.json_response({"streams": bot.stream_history.top(count)})

    async def stations(request: web.Request) -> web.Response:
        found, down = await bot.radio.stations(bot.session)
        name = request.query.get("name", "").strip()
        if name:
            station, closest = radio.find_station(found, name)
            return web.json_response({
                "station": radio.public(station) if station else None,
                "closest": [radio.public(s) for s in closest],
                "unavailable": down,
            })
        genre = request.query.get("genre", "").strip().lower()
        if genre:
            found = [s for s in found if genre in f"{s['genre']} {s['name']} {s['description']}".lower()]
        found.sort(key=lambda s: (-(s["listeners"] or 0), s["name"].lower()))
        return web.json_response({"stations": [radio.public(s) for s in found], "unavailable": down})

    app = web.Application()
    app.router.add_get("/now-playing", now_playing)
    app.router.add_get("/queue", queue)
    app.router.add_get("/top-songs", top)
    app.router.add_get("/top-requesters", requesters)
    app.router.add_get("/top-streams", streams)
    app.router.add_get("/stations", stations)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info(
        "Status API: http://0.0.0.0:%s/now-playing, /queue, /top-songs, /top-requesters, /top-streams and /stations",
        port,
    )
    return runner
