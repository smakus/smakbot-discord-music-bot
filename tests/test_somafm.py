"""
Smakbot: tests for !somafm (musicbot/somafm.py), offline.

Run in the image:
  docker compose build && docker run --rm --entrypoint python smak/musicbot:latest -m unittest discover -s tests -v

The first test is the one that would have caught the December 2026 bug: the
queued stream entry had no URL (no __input_subject), so ffmpeg was given ""
and nothing played. It builds the entry exactly as cmd_somafm does.
"""

import unittest

from musicbot import somafm
from musicbot.downloader import YtdlpResponseDict
from musicbot.entry import StreamPlaylistEntry

URL = "https://ice2.somafm.com/groovesalad-256-mp3"


def channel(cid, title, *playlists):
    return {"id": cid, "title": title, "genre": "ambient", "playlists": list(playlists)}


CHANNELS = [
    channel("groovesalad", "Groove Salad"),
    channel("gsclassic", "Groove Salad Classic"),
    channel("secretagent", "Secret Agent"),
    channel("dronezone", "Drone Zone"),
    channel("defcon", "DEF CON Radio"),
    channel("beatblender", "Beat Blender"),
]


class StreamEntry(unittest.TestCase):
    def test_the_queued_entry_plays_the_stream_url(self):
        info = YtdlpResponseDict(somafm.stream_info(CHANNELS[0], URL))
        entry = StreamPlaylistEntry(object(), info)  # playlist isn't used to read url/title
        self.assertEqual(entry.url, URL)  # what ffmpeg is given
        self.assertEqual(entry.title, "SomaFM: Groove Salad")
        self.assertIsNone(entry.duration)  # live: plays until skipped
        self.assertEqual(info.get("somafm_id"), "groovesalad")  # the track watcher needs it


class FindChannel(unittest.TestCase):
    def check(self, asked, title):
        found = somafm.find_channel(CHANNELS, asked)
        self.assertEqual(found and found["title"], title, asked)

    def test_names_as_people_say_them(self):
        self.check("groove salad", "Groove Salad")  # not Groove Salad Classic
        self.check("Groove Salad Classic", "Groove Salad Classic")
        self.check("beatblender", "Beat Blender")
        self.check("secret agent on somafm", "Secret Agent")
        self.check("defcon", "DEF CON Radio")
        self.check("grove salad", "Groove Salad")  # close spelling

    def test_nothing_close(self):
        self.check("chill music", None)
        self.check("radio", None)
        self.check("", None)


class StreamChoice(unittest.TestCase):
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
