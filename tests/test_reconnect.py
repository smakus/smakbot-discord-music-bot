"""
Smakbot: a player whose voice connection died gets a new one. Offline; run in
the image (see test_radio.py).

31 December 2026: an outage ended in a new Discord session. discord.py forgets
its voice clients then, without an event, so the player stayed behind with a dead
one. !summon only moved the bot into the channel ("Connected to Talk Soup") and
every !play failed with "Not connected to voice", losing the song.

These run the real cmd_summon, get_player, get_voice_client, MusicPlayer and
Playlist. The dead connection is a real discord.py VoiceClient that isn't
connected; only Discord itself (channel.connect, the guild) is a stand-in.
"""

import asyncio
import unittest
from collections import defaultdict
from types import SimpleNamespace
from unittest import mock

import discord

from musicbot.logs import install_logger

install_logger()  # smakbot's log levels (log.noise …), before any musicbot logger exists, as run.py does

import builtins  # noqa: E402

for _name in ("_L", "_Ln", "_D", "_Dn"):
    builtins.__dict__.setdefault(_name, None)

from musicbot import bot as bot_module
from musicbot import exceptions
from musicbot.bot import MusicBot
from musicbot.player import MusicPlayer
from musicbot.playlist import Playlist


class Song:
    """A queued song that is ready to play."""

    filename = "/dev/null"
    start_time = 0
    playback_speed = 1.0
    duration = 200
    title = "Stayin' Alive"

    def get_ready_future(self):
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(self)
        return fut


class Rig(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for p in (mock.patch.object(bot_module, "VOICE_CLIENT_RECONNECT_GRACE", 1.2),
                  mock.patch("musicbot.player.FFmpegPCMAudio"),
                  mock.patch("musicbot.player.PCMVolumeTransformer"),
                  mock.patch("musicbot.player.Thread")):
            p.start()
            self.addCleanup(p.stop)

        self.tasks = []
        b = self.bot = MusicBot.__new__(MusicBot)
        b.loop = asyncio.get_running_loop()
        b.players = {}
        b.aiolocks = defaultdict(asyncio.Lock)
        b.server_data = defaultdict(SimpleNamespace)
        b.config = SimpleNamespace(
            persistent_queue=False, self_deafen=True, debug_mode=False, default_volume=0.25,
            use_opus_audio=False, use_opus_probe=False, pre_download_next_song=False)
        b.create_task = lambda coro, name=None: self.tasks.append(asyncio.ensure_future(coro))

        self.guild = SimpleNamespace(
            id=1, name="The Freak Den", voice_client=None, me=object(),
            change_voice_state=mock.AsyncMock())
        self.connects = 0
        self.talk_soup = self.channel(10, "Talk Soup")
        self.lounge = self.channel(11, "Lounge")
        self.author = SimpleNamespace(voice=SimpleNamespace(channel=self.talk_soup))

    def channel(self, cid, name):
        ch = mock.MagicMock(spec=discord.VoiceChannel)
        ch.id, ch.name, ch.guild = cid, name, self.guild

        async def connect(**_kwargs):
            self.connects += 1
            self.guild.voice_client = self.live(ch)
            return self.guild.voice_client

        ch.connect = mock.AsyncMock(side_effect=connect)
        return ch

    @staticmethod
    def live(channel):
        vc = mock.MagicMock(spec=discord.VoiceClient)
        vc.is_connected.return_value = True
        vc.channel = channel
        return vc

    def dead(self, channel):
        client = mock.MagicMock()
        client.loop = self.bot.loop
        return discord.VoiceClient(client, channel)

    def player(self, vc, *songs):
        player = MusicPlayer(self.bot, vc, Playlist(self.bot))
        player.playlist.entries.extend(songs)
        self.bot.players[1] = player
        return player

    async def summon(self):
        return await self.bot.cmd_summon(None, self.guild, self.author, object())

    async def settle(self):
        while self.tasks:
            await self.tasks.pop(0)


class Summon(Rig):
    async def test_a_dead_connection_is_replaced_and_the_queue_plays(self):
        song, later = Song(), Song()
        player = self.player(self.dead(self.talk_soup), song, later)
        player.volume, player.loopqueue = 0.6, True
        await self.summon()
        await self.settle()
        vc = self.guild.voice_client
        self.assertEqual(self.connects, 1)
        self.assertIs(self.bot.players[1], player)
        self.assertIs(player.voice_client, vc)
        vc.play.assert_called_once()
        self.assertIs(player.current_entry, song)
        self.assertEqual(list(player.playlist), [later])
        self.assertEqual((player.volume, player.loopqueue), (0.6, True))

    async def test_a_live_connection_is_only_moved(self):
        vc = self.guild.voice_client = self.live(self.lounge)
        player = self.player(vc)
        await self.summon()
        self.assertEqual(self.connects, 0)
        self.assertIs(player.voice_client, vc)
        self.guild.change_voice_state.assert_awaited_once_with(channel=self.talk_soup, self_deaf=True)

    async def test_one_that_came_back_in_another_channel_is_moved(self):
        vc = self.guild.voice_client = self.live(self.lounge)
        vc.is_connected.side_effect = [False, False, True, True, True]
        vc._connection = SimpleNamespace(state=SimpleNamespace(name="connecting"))
        self.player(vc)
        await self.summon()
        self.assertEqual(self.connects, 0)
        self.guild.change_voice_state.assert_awaited_once_with(channel=self.talk_soup, self_deaf=True)

    async def test_failing_to_connect_is_an_error_not_connected_to(self):
        self.player(self.dead(self.talk_soup))
        self.talk_soup.connect.side_effect = asyncio.TimeoutError
        with self.assertRaises(exceptions.CommandError) as e:
            await self.summon()
        self.assertIn("could not connect", str(e.exception.message))


class Play(Rig):
    """!play and the other player commands get their player from get_player."""

    async def test_a_dead_connection_is_replaced(self):
        player = self.player(self.dead(self.lounge))
        got = await self.bot.get_player(self.talk_soup, create=True)
        self.assertIs(got, player)
        got.playlist.entries.append(Song())
        got.play()
        await self.settle()
        self.guild.voice_client.play.assert_called_once()

    async def test_two_commands_at_once_connect_once(self):
        self.player(self.dead(self.talk_soup))
        await asyncio.gather(*(self.bot.get_player(self.talk_soup, create=True) for _ in range(2)))
        self.assertEqual(self.connects, 1)

    async def test_discord_py_gets_to_finish_its_own_reconnect(self):
        vc = self.guild.voice_client = self.live(self.talk_soup)
        vc.is_connected.side_effect = [False, False, True]
        vc._connection = SimpleNamespace(state=SimpleNamespace(name="connecting"))
        player = self.player(vc)
        self.assertIs(await self.bot.get_player(self.talk_soup, create=True), player)
        self.assertEqual(self.connects, 0)
        self.assertIs(player.voice_client, vc)

    async def test_a_reconnect_that_never_finishes_is_stopped_first(self):
        vc = self.guild.voice_client = self.live(self.talk_soup)
        vc.is_connected.return_value = False
        vc._connection = SimpleNamespace(state=SimpleNamespace(name="connecting"))

        async def disconnect(force=False):
            self.guild.voice_client = None

        vc.disconnect.side_effect = disconnect
        player = self.player(vc)
        await self.bot.get_player(self.talk_soup, create=True)
        vc.disconnect.assert_awaited_once_with(force=True)
        self.assertEqual(self.connects, 1)
        self.assertIs(player.voice_client, self.guild.voice_client)

    async def test_without_summon_permission_it_does_not_connect(self):
        self.player(self.dead(self.talk_soup))
        with self.assertRaises(exceptions.CommandError):
            await self.bot.get_player(self.talk_soup, create=False)
        self.assertEqual(self.connects, 0)

    async def test_playing_while_disconnected_keeps_the_song(self):
        song = Song()
        player = self.player(self.dead(self.talk_soup), song)
        player.play()
        await self.settle()
        self.assertEqual(list(player.playlist), [song])
        self.assertTrue(player.is_stopped)


if __name__ == "__main__":
    unittest.main()
