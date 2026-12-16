"""
Smakbot: internet radio (musicbot/radio.py, somafm.py), offline.

Run in the image:
  docker compose build && docker run --rm --entrypoint python smak/musicbot:latest -m unittest discover -s tests -v

Every provider is treated alike: a station is played with the generic stream
command given its URL. The StreamCommand tests run the real cmd_stream and the
real Playlist, and check what the queued entry plays: the December 2026 bug
was an entry with no URL (ffmpeg was given "" and nothing played).
"""

import asyncio
import json
import pathlib
import tempfile
import time
import unittest
from types import SimpleNamespace

from musicbot.logs import install_logger

install_logger()  # smakbot's log levels (log.noise …), before any musicbot logger exists, as run.py does

import builtins  # noqa: E402

for _name in ("_L", "_Ln", "_D", "_Dn"):  # no translations: replies in English, as smakbot sends them here
    builtins.__dict__.setdefault(_name, None)

from musicbot import radio, somafm
from musicbot.bot import MusicBot
from musicbot.playlist import Playlist

GS = "https://ice2.somafm.com/groovesalad-256-mp3"
JAZZ24_STREAM = "https://knkx-live-a.edge.audiocdn.com/6285_128k"


def channel(cid, title, listeners=0):
    return {"id": cid, "title": title, "genre": "ambient|chill", "description": f"{title} desc",
            "listeners": str(listeners),
            "playlists": [{"url": f"https://api.somafm.com/{cid}256.pls", "format": "mp3", "quality": "highest"}]}


CHANNELS = [
    channel("groovesalad", "Groove Salad", 500),
    channel("gsclassic", "Groove Salad Classic", 90),
    channel("secretagent", "Secret Agent", 200),
    channel("deepspaceone", "Deep Space One", 80),
    channel("defcon", "DEF CON Radio", 40),
    channel("beatblender", "Beat Blender", 60),
]

JAZZ24 = {"provider": "Jazz24", "id": "jazz24", "title": "Jazz24", "genre": "jazz",
          "description": "Jazz around the clock.", "url": "https://www.jazz24.org/",
          "streams": [JAZZ24_STREAM]}


def run(coro):
    return asyncio.run(coro)


class RadioRig(unittest.TestCase):
    def setUp(self):
        somafm._cache = (time.time(), CHANNELS)  # SomaFM's list, without asking SomaFM
        self.dir = tempfile.TemporaryDirectory()
        self.file = pathlib.Path(self.dir.name) / "radio_stations.json"
        self.file.write_text(json.dumps({"stations": [JAZZ24, {"id": "broken"}]}))
        self.radio = radio.Radio([somafm.SomaFM(), radio.StaticStations(self.file)])

    def tearDown(self):
        somafm._cache = (0.0, [])
        self.dir.cleanup()

    def stations(self):
        return run(self.radio.stations(None))[0]


class Catalog(RadioRig):
    def test_every_provider_alike(self):
        st = {s["key"]: radio.public(s) for s in self.stations()}
        self.assertEqual(st["jazz24:jazz24"], {
            "key": "jazz24:jazz24", "provider": "Jazz24", "id": "jazz24", "title": "Jazz24", "name": "Jazz24",
            "genre": "jazz", "description": "Jazz around the clock.", "listeners": None, "url": "https://www.jazz24.org/"})
        gs = st["somafm:groovesalad"]
        self.assertEqual((gs["name"], gs["listeners"], gs["url"]), ("SomaFM: Groove Salad", 500, "https://somafm.com/groovesalad/"))
        self.assertNotIn("broken", str(st), "a station without url/streams is left out")
        self.assertFalse(any(k.startswith("_") for s in st.values() for k in s))

    def test_the_station_file_is_reread_when_it_changes(self):
        self.assertEqual(len(self.stations()), len(CHANNELS) + 1)
        extra = dict(JAZZ24, id="kexp", provider="KEXP", title="KEXP", url="https://kexp.org/", streams=["https://x/kexp"])
        self.file.write_text(json.dumps({"stations": [JAZZ24, extra]}))
        import os; os.utime(self.file, (time.time() + 5, time.time() + 5))
        self.assertIn("kexp:kexp", {s["key"] for s in self.stations()})

    def test_one_provider_down_still_lists_the_others(self):
        somafm._cache = (0.0, [])
        stations, down = run(self.radio.stations(None))  # no session: SomaFM can't be asked
        self.assertEqual(([s["key"] for s in stations], down), (["jazz24:jazz24"], ["SomaFM"]))


class FindStation(RadioRig):
    def check(self, asked, name):
        found, _ = radio.find_station(self.stations(), asked)
        self.assertEqual(found and found["name"], name, asked)

    def test_names_as_people_and_the_llm_say_them(self):
        self.check("groove salad", "SomaFM: Groove Salad")  # not Groove Salad Classic
        self.check("Groove Salad Classic", "SomaFM: Groove Salad Classic")
        self.check("SomaFM Groove Salad", "SomaFM: Groove Salad")
        self.check("secret agent on soma fm", "SomaFM: Secret Agent")
        self.check("beatblender", "SomaFM: Beat Blender")
        self.check("defcon", "SomaFM: DEF CON Radio")
        self.check("grove salad", "SomaFM: Groove Salad")  # close spelling
        self.check("deep space 1", "SomaFM: Deep Space One")
        self.check("Jazz24", "Jazz24")
        self.check("jazz 24", "Jazz24")
        self.check("jazz twenty four radio", "Jazz24")

    def test_nothing_close_gives_the_closest(self):
        found, closest = radio.find_station(self.stations(), "groove salat classics station")
        self.assertIsNotNone(found)
        found, closest = radio.find_station(self.stations(), "chill music")
        self.assertIsNone(found)
        for asked in ("radio", ""):
            self.assertEqual(radio.find_station(self.stations(), asked), (None, []), asked)


class StationForUrl(RadioRig):
    def check(self, url, key, how):
        s, h = run(self.radio.station_for_url(None, url))
        self.assertEqual((s and s["key"], h), (key, how), url)

    def test_urls(self):
        self.check("https://somafm.com/groovesalad/", "somafm:groovesalad", "page")
        self.check(GS, "somafm:groovesalad", "stream")
        self.check("https://ice6.somafm.com/gsclassic-128-aac", "somafm:gsclassic", "stream")
        self.check("https://api.somafm.com/secretagent256.pls", "somafm:secretagent", "page")
        self.check("https://jazz24.org", "jazz24:jazz24", "page")
        self.check(JAZZ24_STREAM + "?aw_0_1st.playerid=jazz24.org", "jazz24:jazz24", "stream")
        self.check("https://www.youtube.com/watch?v=x", None, None)
        self.check("https://somafm.com/", None, None)


class StreamCommand(RadioRig):
    """The real cmd_stream and Playlist, with stand-ins around them."""

    def rig(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.addCleanup(asyncio.set_event_loop, None)
        self.addCleanup(loop.close)
        bot = SimpleNamespace(
            loop=loop, radio=self.radio, session=None,
            config=SimpleNamespace(round_robin_queue=False),
            request_history=SimpleNamespace(record=lambda *a: None),
            extracted=[],
        )

        async def extract_info(url, **kw):
            bot.extracted.append(url)
            raise RuntimeError("not a station: went to the downloader")

        bot.downloader = SimpleNamespace(extract_info=extract_info)
        for name in ("_stream_station", "_stream_ahead_note"):
            setattr(bot, name, getattr(MusicBot, name).__get__(bot))
        bot._do_song_blocklist_check = lambda *_: None

        async def unpause(*_):
            return None

        bot._do_cmd_unpause_check = unpause
        playlist = Playlist(bot)
        player = SimpleNamespace(playlist=playlist, karaoke_mode=False, is_stopped=False,
                                 current_entry=None, is_playing=False, is_paused=False)

        class Typing:
            async def __aenter__(self): return None
            async def __aexit__(self, *a): return False

        channel = SimpleNamespace(typing=lambda: Typing())
        author = SimpleNamespace(id=7, display_name="smakus", name="smakus", bot=False)
        perms = SimpleNamespace(max_songs=0, bypass_karaoke_mode=False)

        def stream(url):
            return loop.run_until_complete(
                MusicBot.cmd_stream(bot, None, player, channel, author, perms, None, url))

        return bot, playlist, stream

    def test_a_station_page_plays_its_best_stream_with_its_name(self):
        bot, playlist, stream = self.rig()
        reply = stream("https://www.jazz24.org/")
        entry = playlist.entries[-1]
        self.assertEqual(entry.url, JAZZ24_STREAM)  # what ffmpeg is given
        self.assertEqual(entry.title, "Jazz24")
        self.assertIsNone(entry.duration)  # live: plays until skipped
        self.assertEqual(entry.info.get("radio_key"), "jazz24:jazz24")  # stats and the track watcher use it
        self.assertEqual(reply.content, "Now streaming `Jazz24` (jazz): Jazz around the clock.")
        self.assertEqual(bot.extracted, [], "no yt-dlp for a station")

    def test_somafm_is_the_same_path(self):
        bot, playlist, stream = self.rig()
        orig = somafm.stream_url
        async def best(session, ch):
            return f"https://ice4.somafm.com/{ch['id']}-256-mp3"
        somafm.stream_url = best
        self.addCleanup(setattr, somafm, "stream_url", orig)
        reply = stream("https://somafm.com/groovesalad/")
        entry = playlist.entries[-1]
        self.assertEqual((entry.url, entry.title, entry.info.get("radio_key")),
                         ("https://ice4.somafm.com/groovesalad-256-mp3", "SomaFM: Groove Salad", "somafm:groovesalad"))
        self.assertTrue(reply.content.startswith("Now streaming `SomaFM: Groove Salad` (ambient): "))

    def test_a_stream_url_of_a_station_plays_that_stream(self):
        _, playlist, stream = self.rig()
        stream(GS)
        self.assertEqual((playlist.entries[-1].url, playlist.entries[-1].title), (GS, "SomaFM: Groove Salad"))

    def test_any_other_url_goes_to_the_downloader_as_before(self):
        bot, playlist, stream = self.rig()
        with self.assertRaises(Exception):
            stream("https://radio.test/live.mp3")
        self.assertEqual(bot.extracted, ["https://radio.test/live.mp3"])
        self.assertEqual(len(playlist.entries), 0)


class SomaFMStreams(unittest.TestCase):
    def test_highest_bitrate_then_aac(self):
        rank = somafm.stream_rank
        self.assertGreater(rank("https://x/a-256-mp3"), rank("https://x/a-128-aac"))
        self.assertGreater(rank("https://x/a-128-aac"), rank("https://x/a-128-mp3"))
        self.assertGreater(rank("https://x/a-128-mp3"), rank("https://x/a-64-aacp"))
        self.assertEqual(rank("junk"), (0, 0))

    def test_pls_urls_in_file_order(self):
        pls = "[playlist]\nFile2=https://b/x\nTitle1=t\nFile1=https://a/x\nFile3=not-a-url\n"
        self.assertEqual(somafm.parse_pls(pls), ["https://a/x", "https://b/x"])


if __name__ == "__main__":
    unittest.main()
