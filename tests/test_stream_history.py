"""
Smakbot: streams are counted as "most streamed channels", not as song
requests or song plays. Offline; run in the image (see test_radio.py).

These run the real Playlist._record_request and MusicPlayer._count_play on a
station's stream entry, built as the stream command builds it, with stand-ins only for the
bot's stores.
"""

import pathlib
import tempfile
import unittest
from types import SimpleNamespace

from musicbot.logs import install_logger

install_logger()  # smakbot's log levels (log.noise …), before any musicbot logger exists, as run.py does

from musicbot import radio
from musicbot.downloader import YtdlpResponseDict
from musicbot.entry import StreamPlaylistEntry
from musicbot.player import MusicPlayer
from musicbot.playlist import Playlist
from musicbot.stream_history import StreamHistory

URL = "https://ice2.somafm.com/groovesalad-256-mp3"


def somafm_entry(author=None):
    info = YtdlpResponseDict(radio.stream_info(radio.make_station("SomaFM", "groovesalad", "Groove Salad", "https://somafm.com/groovesalad/"), URL))
    entry = StreamPlaylistEntry(object(), info)
    entry.author = author
    return entry


def member(uid=7, name="smakus"):
    return SimpleNamespace(id=uid, display_name=name, name=name, bot=False)


class Recorder:
    def __init__(self):
        self.calls = []

    def record(self, *args, **kwargs):
        self.calls.append(args)

    record_play = record


class StreamHistoryStore(unittest.TestCase):
    def test_counts_per_channel_with_time_and_listeners(self):
        with tempfile.TemporaryDirectory() as d:
            path = pathlib.Path(d) / "stream_history.json"
            h = StreamHistory(path)
            h.record("groovesalad", "Groove Salad", 1800, 7, "smakus", now=1.0)
            h.record("groovesalad", "Groove Salad", 600, 7, "smakus", now=2.0)
            h.record("secretagent", "Secret Agent", 3000, 9, "kenbeans", now=3.0)
            self.assertEqual(
                StreamHistory(path).top(5),  # survives a restart
                [
                    {"channel": "groovesalad", "title": "Groove Salad", "plays": 2, "minutes": 40, "top_listener": "smakus", "last": 2.0},
                    {"channel": "secretagent", "title": "Secret Agent", "plays": 1, "minutes": 50, "top_listener": "kenbeans", "last": 3.0},
                ],
            )


class NotASongRequest(unittest.TestCase):
    def test_a_stream_is_not_recorded_as_a_song_request(self):
        requests = Recorder()
        fake = SimpleNamespace(bot=SimpleNamespace(request_history=requests))
        Playlist._record_request(fake, somafm_entry(member()))
        self.assertEqual(requests.calls, [])

    def test_a_song_still_is(self):
        requests = Recorder()
        fake = SimpleNamespace(bot=SimpleNamespace(request_history=requests))
        song = SimpleNamespace(author=member(), from_auto_playlist=False, duration=212.0, title="Seal - Crazy", url="https://youtu.be/x")
        Playlist._record_request(fake, song)
        self.assertEqual(len(requests.calls), 1)


class CountedAsAStreamListen(unittest.TestCase):
    def player(self, entry, played):
        return SimpleNamespace(
            _current_entry=entry, _play_counted=False, _source=object(), session_progress=played,
            bot=SimpleNamespace(stream_history=Recorder(), filecache=Recorder()),
        )

    def test_listened_long_enough_counts_for_the_channel_not_as_a_play(self):
        p = self.player(somafm_entry(member()), 1234.5)
        MusicPlayer._count_play(p)
        self.assertEqual(p.bot.stream_history.calls, [("somafm:groovesalad", "SomaFM: Groove Salad", 1234.5, 7, "smakus")])
        self.assertEqual(p.bot.filecache.calls, [], "never a song play")
        MusicPlayer._count_play(p)
        self.assertEqual(len(p.bot.stream_history.calls), 1, "once per playback")

    def test_too_short_is_not_counted(self):
        p = self.player(somafm_entry(member()), 10)
        MusicPlayer._count_play(p)
        self.assertEqual(p.bot.stream_history.calls, [])


if __name__ == "__main__":
    unittest.main()
