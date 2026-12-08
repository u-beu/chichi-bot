import asyncio
import concurrent.futures
import logging

import pytest
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import discord

from bot.music import FFMPEG_OPTIONS, VideoTooLongError, _log_future_exception, after_playing, handle_api_playback, play_music


def _make_guild(guild_id, voice_user_ids):
    """voice_states에 voice_user_ids가 접속해 있는 음성 채널 하나를 가진 길드 목."""
    channel = MagicMock()
    channel.voice_states = {uid: MagicMock() for uid in voice_user_ids}
    guild = MagicMock(id=guild_id)
    guild.voice_channels = [channel]
    return guild


def _make_voice_client(voice_client_factory, member_bots=(False,)):
    """members(봇 여부 목록)를 가진 음성 채널과 그 채널에 연결된 voice_client 목."""
    channel = MagicMock()
    channel.members = [MagicMock(bot=b) for b in member_bots]
    channel.send = AsyncMock()
    return channel, voice_client_factory(is_connected=True, channel=channel)


class TestHandleApiPlayback:
    @pytest.mark.asyncio
    async def test_user_not_in_any_voice_returns_not_in_voice(self):
        """[목적] 사용자가 어느 길드의 음성 채널에도 없을 때 not_in_voice로 조기 종료되는지 검증

        [검증]
        1. "not_in_voice"를 반환함
        2. play_music이 호출되지 않음
        """
        bot = MagicMock()
        bot.guilds = [_make_guild(1, [3]), _make_guild(2, [])]

        with patch("bot.music.play_music", new_callable=AsyncMock) as mock_play_music:
            result = await handle_api_playback(bot, 2, "query")

        assert result == "not_in_voice"
        mock_play_music.assert_not_called()

    @pytest.mark.asyncio
    async def test_picks_guild_where_user_is_in_voice(self, mock_bot):
        """[목적] 여러 길드 중 사용자가 음성 채널에 접속한 길드로 재생하는지 검증

        [검증]
        1. None(성공)을 반환함
        2. 접속한 길드의 큐에만 song이 추가됨
        3. play_music이 접속한 길드와 discord_id로 호출됨
        """
        other_guild = _make_guild(1, [])
        target_guild = _make_guild(5, [2])
        mock_bot.guilds = [other_guild, target_guild]

        with patch("bot.music.guild_music_queues", {}) as mock_queues, \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}), \
                patch("discord.utils.get", return_value=None), \
                patch("bot.music.play_music", new_callable=AsyncMock, return_value=None) as mock_play_music:
            result = await handle_api_playback(mock_bot, 2, "query")

        assert result is None
        assert list(mock_queues) == [5]
        mock_play_music.assert_called_once_with(mock_bot, target_guild, 2, is_refresh=False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "query, video_id, expected_args, expected_kwargs",
        [
            ("query", "abc123", ("https://www.youtube.com/watch?v=abc123",), {"from_url": True}),
            ("query", None, ("query",), {"from_url": False}),
            ("", "abc123", ("https://www.youtube.com/watch?v=abc123",), {"from_url": True}),
        ],
        ids=["video_id_takes_priority_over_query", "no_video_id_searches_by_query", "video_id_only"],
    )
    async def test_get_song_info_call_depends_on_video_id(self, mock_bot, query, video_id, expected_args, expected_kwargs):
        """[목적] video_id 유무에 따라 get_song_info 호출 방식(URL/검색)이 달라지는지 검증

        [검증]
        1. video_id가 있으면 query와 무관하게 watch URL + from_url=True로 호출됨
        2. video_id가 없으면 query + from_url=False로 호출됨
        """
        mock_bot.guilds = [_make_guild(1, [2])]

        with patch("bot.music.guild_music_queues", {}), \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}) as mock_get_song_info, \
                patch("discord.utils.get", return_value=None), \
                patch("bot.music.play_music", new_callable=AsyncMock, return_value=None):
            result = await handle_api_playback(mock_bot, 2, query, video_id)

        assert result is None
        mock_get_song_info.assert_called_once_with(*expected_args, **expected_kwargs)

    @pytest.mark.asyncio
    async def test_member_cache_miss_does_not_fetch_member(self, mock_bot):
        """[목적] 멤버 캐시에 없어도 voice_states의 discord_id만으로 재생이 진행되는지 검증

        [검증]
        1. get_member가 None을 반환해도 guild.fetch_member가 호출되지 않음
        2. play_music이 discord_id로 호출됨
        """
        guild = _make_guild(1, [2])
        guild.get_member.return_value = None
        guild.fetch_member = AsyncMock()
        mock_bot.guilds = [guild]

        with patch("bot.music.guild_music_queues", {}), \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}), \
                patch("discord.utils.get", return_value=None), \
                patch("bot.music.play_music", new_callable=AsyncMock, return_value=None) as mock_play_music:
            await handle_api_playback(mock_bot, 2, "query")

        guild.fetch_member.assert_not_called()
        mock_play_music.assert_called_once_with(mock_bot, guild, 2, is_refresh=False)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "voice_client_state, expect_play_called, expect_stop_called",
        [("none", True, False), ("playing", False, True), ("paused", False, True), ("idle", True, False)],
        ids=[
            "no_voice_client_starts_playback",
            "playing_interrupts_with_stop",
            "paused_interrupts_with_stop",
            "idle_voice_client_starts_playback",
        ],
    )
    async def test_voice_client_state_controls_playback(
        self, mock_bot, voice_client_state, expect_play_called, expect_stop_called
    ):
        """[목적] 길드 voice_client 상태에 따라 즉시 재생 방식이 달라지는지 검증

        [검증]
        1. 어떤 경우든 조회한 song이 큐 맨 앞에 추가됨
        2. voice_client가 없거나 재생/일시정지 중이 아니면 play_music이 is_refresh=False로 호출됨
        3. 재생 중이거나 일시정지 중이면 voice_client.stop만 호출되고 play_music은 호출되지 않음
        """
        guild = _make_guild(1, [2])
        mock_bot.guilds = [guild]

        voice_client = None
        if voice_client_state != "none":
            voice_client = MagicMock()
            voice_client.is_playing.return_value = voice_client_state == "playing"
            voice_client.is_paused.return_value = voice_client_state == "paused"

        with patch("bot.music.guild_music_queues", {}) as mock_queues, \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.play_music", new_callable=AsyncMock, return_value=None) as mock_play_music:
            result = await handle_api_playback(mock_bot, 2, "query")

        assert result is None
        assert mock_queues[1][0]["title"] == "t"
        if expect_play_called:
            mock_play_music.assert_called_once_with(mock_bot, guild, 2, is_refresh=False)
        else:
            mock_play_music.assert_not_called()
        if expect_stop_called:
            voice_client.stop.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error, expected_status",
        [
            (VideoTooLongError(7500, 7200), "video_too_long"),
            (Exception("boom"), "search_failed"),
        ],
        ids=["video_too_long", "search_failed"],
    )
    async def test_song_info_failure_returns_status_without_queueing(self, mock_bot, error, expected_status):
        """[목적] 곡 정보 조회 실패 시 원인별 status를 반환하고 큐에 곡을 넣지 않는지 검증

        [검증]
        1. VideoTooLongError는 "video_too_long", 그 외 예외는 "search_failed"를 반환함
        2. 큐에 song이 추가되지 않음
        3. play_music이 호출되지 않음
        """
        mock_bot.guilds = [_make_guild(1, [2])]

        with patch("bot.music.guild_music_queues", {}) as mock_queues, \
                patch("bot.music.get_song_info", side_effect=error), \
                patch("bot.music.play_music", new_callable=AsyncMock) as mock_play_music:
            result = await handle_api_playback(mock_bot, 2, "query")

        assert result == expected_status
        assert mock_queues == {}
        mock_play_music.assert_not_called()

    @pytest.mark.asyncio
    async def test_user_left_during_search_returns_not_in_voice(self, mock_bot):
        """[목적] 검색 중 사용자가 음성 채널을 나가면 not_in_voice를 반환하고 큐에 곡을 넣지 않는지 검증

        [검증]
        1. "not_in_voice"를 반환함
        2. 큐에 song이 추가되지 않음
        3. play_music이 호출되지 않음
        """
        guild = _make_guild(1, [2])
        mock_bot.guilds = [guild]

        def search_then_user_leaves(query, *, from_url):
            guild.voice_channels[0].voice_states = {}
            return {"title": "t", "video_id": "v"}

        with patch("bot.music.guild_music_queues", {}) as mock_queues, \
                patch("bot.music.get_song_info", side_effect=search_then_user_leaves), \
                patch("bot.music.play_music", new_callable=AsyncMock) as mock_play_music:
            result = await handle_api_playback(mock_bot, 2, "query")

        assert result == "not_in_voice"
        assert mock_queues == {}
        mock_play_music.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "play_music_kwargs, expected_status",
        [
            ({"return_value": "no_permission"}, "no_permission"),
            ({"return_value": "connect_failed"}, "connect_failed"),
            ({"side_effect": Exception("boom")}, "playback_failed"),
        ],
        ids=["no_permission", "connect_failed", "play_music_exception"],
    )
    async def test_play_music_failure_status_is_returned(self, mock_bot, play_music_kwargs, expected_status):
        """[목적] play_music의 실패 status와 예외가 호출자에게 status로 전달되는지 검증

        [검증]
        1. play_music이 status를 반환하면 그대로 반환됨
        2. play_music이 예외를 던지면 "playback_failed"를 반환함
        """
        mock_bot.guilds = [_make_guild(1, [2])]

        with patch("bot.music.guild_music_queues", {}), \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}), \
                patch("discord.utils.get", return_value=None), \
                patch("bot.music.play_music", new_callable=AsyncMock, **play_music_kwargs):
            result = await handle_api_playback(mock_bot, 2, "query")

        assert result == expected_status

    @pytest.mark.asyncio
    async def test_song_stores_requester_discord_id(self, mock_bot):
        """[목적] 큐에 추가되는 곡 dict에 요청자 discord_id가 저장되는지 검증

        [검증]
        1. 큐 맨 앞 song["discord_id"]가 요청자 id(2)와 같음
        """
        mock_bot.guilds = [_make_guild(1, [2])]

        with patch("bot.music.guild_music_queues", {}) as mock_queues, \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}), \
                patch("discord.utils.get", return_value=None), \
                patch("bot.music.play_music", new_callable=AsyncMock, return_value=None):
            await handle_api_playback(mock_bot, 2, "query")

        assert mock_queues[1][0]["discord_id"] == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["play", "add"], ids=["play_mode", "add_mode"])
    async def test_song_is_marked_from_web(self, mock_bot, mode):
        """[목적] 웹 요청으로 큐에 추가되는 곡 dict에 from_web 플래그가 저장되는지 검증

        [검증]
        1. mode와 무관하게 큐 맨 앞 song["from_web"]이 True임
        """
        mock_bot.guilds = [_make_guild(1, [2])]

        with patch("bot.music.guild_music_queues", {}) as mock_queues, \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}), \
                patch("discord.utils.get", return_value=None), \
                patch("bot.music.play_music", new_callable=AsyncMock, return_value=None):
            await handle_api_playback(mock_bot, 2, "query", mode=mode)

        assert mock_queues[1][0]["from_web"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_paused", [False, True], ids=["playing", "paused"])
    async def test_add_mode_appends_to_queue_end_without_interrupt(self, mock_bot, voice_client_factory, is_paused):
        """[목적] 재생/일시정지 중 add 모드는 대기열 맨 뒤에 추가하고 현재 곡을 끊지 않는지 검증

        [검증]
        1. None을 반환함
        2. song이 큐 맨 뒤에 추가되고 기존 곡 순서가 유지됨
        3. voice_client.stop과 play_music이 호출되지 않음
        4. voice_client.channel.send로 웹 요청 대기열 추가 안내가 전송됨
        """
        mock_bot.guilds = [_make_guild(1, [2])]
        channel = MagicMock()
        channel.send = AsyncMock()
        voice_client = voice_client_factory(is_playing=not is_paused, is_paused=is_paused, channel=channel)
        existing = {"title": "existing", "video_id": "e"}

        with patch("bot.music.guild_music_queues", {1: [existing]}) as mock_queues, \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.play_music", new_callable=AsyncMock) as mock_play_music:
            result = await handle_api_playback(mock_bot, 2, "query", mode="add")

        assert result is None
        assert mock_queues[1][0] is existing
        assert mock_queues[1][-1]["title"] == "t"
        voice_client.stop.assert_not_called()
        mock_play_music.assert_not_called()
        channel.send.assert_called_once_with("🌐 웹에서 요청한 곡입니다.\n✅ 대기열 추가: **t**")

    @pytest.mark.asyncio
    async def test_add_mode_returns_none_when_notice_send_fails(self, mock_bot, voice_client_factory):
        """[목적] add 모드 대기열 추가 안내 전송이 실패해도 정상 처리로 간주하는지 검증

        [검증]
        1. channel.send가 예외를 던져도 None을 반환함
        2. song은 큐에 추가됨
        """
        mock_bot.guilds = [_make_guild(1, [2])]
        channel = MagicMock()
        channel.send = AsyncMock(side_effect=Exception("boom"))
        voice_client = voice_client_factory(is_playing=True, channel=channel)

        with patch("bot.music.guild_music_queues", {}) as mock_queues, \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}), \
                patch("discord.utils.get", return_value=voice_client):
            result = await handle_api_playback(mock_bot, 2, "query", mode="add")

        assert result is None
        assert [s["title"] for s in mock_queues[1]] == ["t"]

    @pytest.mark.asyncio
    async def test_play_mode_inserts_at_front_and_stops_current(self, mock_bot, voice_client_factory):
        """[목적] 재생 중 play 모드는 대기열 맨 앞에 넣고 현재 곡을 중단하는지 검증

        [검증]
        1. None을 반환함
        2. song이 큐 맨 앞에 추가됨
        3. voice_client.stop이 호출되고 안내 메시지는 전송되지 않음
        """
        mock_bot.guilds = [_make_guild(1, [2])]
        channel = MagicMock()
        channel.send = AsyncMock()
        voice_client = voice_client_factory(is_playing=True, channel=channel)
        existing = {"title": "existing", "video_id": "e"}

        with patch("bot.music.guild_music_queues", {1: [existing]}) as mock_queues, \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}), \
                patch("discord.utils.get", return_value=voice_client):
            result = await handle_api_playback(mock_bot, 2, "query", mode="play")

        assert result is None
        assert mock_queues[1][0]["title"] == "t"
        assert mock_queues[1][1] is existing
        voice_client.stop.assert_called_once()
        channel.send.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("has_voice_client", [False, True], ids=["no_voice_client", "idle_voice_client"])
    async def test_add_mode_plays_immediately_when_not_playing(self, mock_bot, voice_client_factory, has_voice_client):
        """[목적] 재생 중이 아니면 add 모드여도 맨 앞에 넣고 즉시 재생하는지 검증

        [검증]
        1. song이 큐 맨 앞에 추가됨
        2. play_music이 is_refresh=False로 호출됨
        3. voice_client.stop이 호출되지 않음
        """
        guild = _make_guild(1, [2])
        mock_bot.guilds = [guild]
        voice_client = voice_client_factory(is_playing=False) if has_voice_client else None

        with patch("bot.music.guild_music_queues", {}) as mock_queues, \
                patch("bot.music.get_song_info", return_value={"title": "t", "video_id": "v"}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.play_music", new_callable=AsyncMock, return_value=None) as mock_play_music:
            result = await handle_api_playback(mock_bot, 2, "query", mode="add")

        assert result is None
        assert mock_queues[1][0]["title"] == "t"
        mock_play_music.assert_called_once_with(mock_bot, guild, 2, is_refresh=False)
        if voice_client:
            voice_client.stop.assert_not_called()



class TestAfterPlaying:
    @pytest.mark.asyncio
    async def test_no_voice_client_does_nothing(self, mock_bot):
        """[목적] voice_client가 없을 때 아무 동작도 하지 않는지 검증

        [검증]
        1. play_music이 호출되지 않음
        """
        guild = MagicMock(id=1)

        with patch("discord.utils.get", return_value=None), \
                patch("bot.music.play_music", new_callable=AsyncMock) as mock_play_music:
            after_playing(mock_bot, guild, 1)
            await asyncio.sleep(0.01)

        mock_play_music.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "member_bots",
        [(), (True,), (True, True)],
        ids=["empty_channel", "only_bot", "only_bots"],
    )
    async def test_no_human_in_channel_clears_queue_and_disconnects(self, mock_bot, voice_client_factory, member_bots):
        """[목적] 음성 채널에 봇 외 사용자가 0명이면 대기열을 비우고 연결을 종료하는지 검증

        [검증]
        1. guild_music_queues에서 해당 길드 큐가 제거됨
        2. voice_client.disconnect가 호출됨
        3. play_music이 호출되지 않음
        """
        guild = MagicMock(id=1)
        _channel, voice_client = _make_voice_client(voice_client_factory, member_bots)

        with patch("bot.music.guild_music_queues", {1: [{"title": "t", "discord_id": 1}]}) as mock_queues, \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.play_music", new_callable=AsyncMock) as mock_play_music:
            after_playing(mock_bot, guild, 1)
            await asyncio.sleep(0.01)

        assert 1 not in mock_queues
        voice_client.disconnect.assert_called_once()
        mock_play_music.assert_not_called()

    @pytest.mark.asyncio
    async def test_requester_left_but_other_user_remains_keeps_playing(self, mock_bot, voice_client_factory):
        """[목적] 요청자가 나갔어도 다른 사용자가 남아 있으면 계속 재생하는지 검증

        [검증]
        1. 대기열이 유지됨
        2. disconnect가 호출되지 않음
        3. 다음 곡 요청자(B)로 play_music이 호출됨
        """
        guild = MagicMock(id=1)
        _channel, voice_client = _make_voice_client(voice_client_factory, (True, False))
        queue = [{"title": "t", "discord_id": 2}]

        with patch("bot.music.guild_music_queues", {1: queue}) as mock_queues, \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.send_playback_failure", new_callable=AsyncMock), \
                patch("bot.music.play_music", new_callable=AsyncMock, return_value=None) as mock_play_music:
            after_playing(mock_bot, guild, 1)
            await asyncio.sleep(0.01)

        assert mock_queues[1] == queue
        voice_client.disconnect.assert_not_called()
        mock_play_music.assert_called_once_with(mock_bot, guild, 2, ctx=None, is_refresh=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_ctx", [False, True], ids=["sends_to_voice_channel", "sends_to_ctx"])
    async def test_empty_queue_sends_message_and_disconnects(self, mock_bot, voice_client_factory, use_ctx):
        """[목적] 재생 후 대기열이 비어있으면 안내 메시지 전송 후 연결을 종료하는지 검증

        [검증]
        1. ctx가 있으면 ctx로, 없으면 voice_client.channel로 빈 대기열 안내가 전송됨
        2. voice_client.disconnect가 호출됨
        3. guild_music_queues에서 해당 길드 큐가 제거됨
        """
        guild = MagicMock(id=1)
        channel, voice_client = _make_voice_client(voice_client_factory)
        ctx = MagicMock()
        ctx.send = AsyncMock()

        with patch("bot.music.guild_music_queues", {1: []}) as mock_queues, \
                patch("discord.utils.get", return_value=voice_client):
            after_playing(mock_bot, guild, 1, ctx=ctx if use_ctx else None)
            await asyncio.sleep(0.01)

        target = ctx if use_ctx else channel
        target.send.assert_called_once_with("❌ 빈 대기열입니다. 재생을 종료합니다.")
        voice_client.disconnect.assert_called_once()
        assert 1 not in mock_queues

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [None, Exception("ffmpeg crashed")],
        ids=["no_error", "with_error_still_schedules_next"],
    )
    async def test_queue_has_songs_plays_next_regardless_of_error(self, mock_bot, voice_client_factory, error):
        """[목적] 재생 후 대기열에 곡이 남아있으면 error 발생 여부와 무관하게 다음 곡을 재생하는지 검증

        [검증]
        1. play_music이 다음 곡 요청자 id, ctx 유지, is_refresh=True로 호출됨
        2. error가 전달되어도 play_music 호출은 동일하게 발생함
        """
        guild = MagicMock(id=1)
        ctx = MagicMock()
        _channel, voice_client = _make_voice_client(voice_client_factory)

        with patch("bot.music.guild_music_queues", {1: [{"title": "t", "discord_id": 2}]}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.send_playback_failure", new_callable=AsyncMock), \
                patch("bot.music.play_music", new_callable=AsyncMock, return_value=None) as mock_play_music:
            after_playing(mock_bot, guild, 1, ctx=ctx, error=error)
            await asyncio.sleep(0.01)

        mock_play_music.assert_called_once_with(mock_bot, guild, 2, ctx=ctx, is_refresh=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error, expect_failure_sent",
        [(Exception("ffmpeg crashed"), True), (None, False)],
        ids=["with_error_sends_playback_failed", "no_error_sends_nothing"],
    )
    async def test_playback_error_publishes_playback_failed_to_song_requester(
        self, mock_bot, voice_client_factory, error, expect_failure_sent
    ):
        """[목적] 재생 중 error가 전달되면 그 곡 요청자(A)에게 playback_failed가 발행되는지 검증

        [검증]
        1. error가 있으면 after_playing의 discord_id(A)로만 send_playback_failure가 호출됨 (다음 곡 요청자 B 아님)
        2. error가 없으면 send_playback_failure가 호출되지 않음
        """
        guild = MagicMock(id=1)
        _channel, voice_client = _make_voice_client(voice_client_factory)

        with patch("bot.music.guild_music_queues", {1: [{"title": "t", "discord_id": 2}]}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.send_playback_failure", new_callable=AsyncMock) as mock_failure, \
                patch("bot.music.play_music", new_callable=AsyncMock, return_value=None):
            after_playing(mock_bot, guild, 1, error=error)
            await asyncio.sleep(0.01)

        if expect_failure_sent:
            mock_failure.assert_called_once_with(1, mock_bot.redis_client, "playback_failed")
        else:
            mock_failure.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "play_music_kwargs, expected_status",
        [
            ({"return_value": "no_permission"}, "no_permission"),
            ({"side_effect": Exception("boom")}, "playback_failed"),
        ],
        ids=["status_returned", "exception_raised"],
    )
    async def test_next_song_failure_publishes_status_to_next_requester(
        self, mock_bot, voice_client_factory, play_music_kwargs, expected_status
    ):
        """[목적] A 곡 종료 후 B 곡 시작이 실패하면 B에게 해당 status가 발행되는지 검증

        [검증]
        1. play_music이 B의 discord_id로 호출됨
        2. play_music이 status를 반환하면 그 status로, 예외를 던지면 "playback_failed"로 B에게 send_playback_failure가 호출됨
        """
        guild = MagicMock(id=1)
        _channel, voice_client = _make_voice_client(voice_client_factory)

        with patch("bot.music.guild_music_queues", {1: [{"title": "t", "discord_id": 2}]}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.send_playback_failure", new_callable=AsyncMock) as mock_failure, \
                patch("bot.music.play_music", new_callable=AsyncMock, **play_music_kwargs) as mock_play_music:
            after_playing(mock_bot, guild, 1)
            await asyncio.sleep(0.01)

        assert mock_play_music.call_args.args[2] == 2
        mock_failure.assert_called_once_with(2, mock_bot.redis_client, expected_status)

    @pytest.mark.asyncio
    async def test_no_human_logs_removed_song_count(self, mock_bot, voice_client_factory, caplog):
        """[목적] 사용자 부재로 대기열을 삭제할 때 삭제된 곡 수가 INFO 로그에 남는지 검증

        [검증]
        1. INFO 로그에 삭제된 곡 수(2)가 포함됨
        2. 대기열이 삭제됨
        3. voice_client.disconnect가 호출됨
        """
        guild = MagicMock(id=1)
        _channel, voice_client = _make_voice_client(voice_client_factory, (True,))

        with caplog.at_level(logging.INFO), \
                patch("bot.music.guild_music_queues", {1: [{"title": "a"}, {"title": "b"}]}) as mock_queues, \
                patch("discord.utils.get", return_value=voice_client):
            after_playing(mock_bot, guild, 1)
            await asyncio.sleep(0.01)

        records = [
            r for r in caplog.records
            if r.levelno == logging.INFO and "음성 채널에 사용자가 없어" in r.getMessage() and "삭제된 곡 수=2" in r.getMessage()
        ]
        assert len(records) == 1
        assert 1 not in mock_queues
        voice_client.disconnect.assert_called_once()

    @pytest.mark.asyncio
    async def test_empty_queue_send_failure_logs_error_and_disconnects(self, mock_bot, voice_client_factory, caplog):
        """[목적] 빈 대기열 안내 전송이 실패해도 에러를 로깅하고 연결 종료는 진행되는지 검증

        [검증]
        1. ERROR 로그("빈 대기열 안내 전송 실패")가 남음
        2. voice_client.disconnect가 호출됨
        """
        guild = MagicMock(id=1)
        channel, voice_client = _make_voice_client(voice_client_factory)
        channel.send = AsyncMock(side_effect=Exception("send fail"))

        with caplog.at_level(logging.ERROR), \
                patch("bot.music.guild_music_queues", {1: []}), \
                patch("discord.utils.get", return_value=voice_client):
            after_playing(mock_bot, guild, 1)
            await asyncio.sleep(0.01)

        assert any(r.levelno == logging.ERROR and "빈 대기열 안내 전송 실패" in r.getMessage() for r in caplog.records)
        voice_client.disconnect.assert_called_once()

    @pytest.mark.parametrize(
        "exc, expect_log",
        [
            (RuntimeError("boom"), True),
            (None, False),
        ],
        ids=["future_with_exception", "future_without_exception"],
    )
    def test_log_future_exception(self, caplog, exc, expect_log):
        """[목적] after_playing 후속 코루틴의 예외가 done 콜백으로 로깅되는지 검증

        [검증]
        1. 예외가 있는 future는 ERROR 로그("after_playing 후속 처리 실패")를 남김
        2. 예외가 없는 future는 로그를 남기지 않음
        """
        future = concurrent.futures.Future()
        if exc:
            future.set_exception(exc)
        else:
            future.set_result(None)

        with caplog.at_level(logging.ERROR):
            _log_future_exception(future)

        logged = any(r.levelno == logging.ERROR and "after_playing 후속 처리 실패" in r.getMessage() for r in caplog.records)
        assert logged is expect_log

    @pytest.mark.asyncio
    async def test_next_coroutine_exception_is_logged(self, mock_bot, voice_client_factory, caplog):
        """[목적] run_coroutine_threadsafe로 실행된 코루틴이 예외로 끝나면 콜백이 ERROR를 남기는지 검증

        [검증]
        1. next() 내부에서 처리되지 않은 예외가 발생하면 ERROR 로그("after_playing 후속 처리 실패")가 남음
        """
        guild = MagicMock(id=1)
        _channel, voice_client = _make_voice_client(voice_client_factory)
        voice_client.disconnect = AsyncMock(side_effect=RuntimeError("disconnect fail"))

        with caplog.at_level(logging.ERROR), \
                patch("bot.music.guild_music_queues", {1: []}), \
                patch("discord.utils.get", return_value=voice_client):
            after_playing(mock_bot, guild, 1)
            await asyncio.sleep(0.05)

        assert any("after_playing 후속 처리 실패" in r.getMessage() for r in caplog.records)


class TestPlayMusic:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "connect, speak, use_ctx",
        [
            (False, True, False),
            (True, False, True),
        ],
        ids=["no_connect_permission_sends_to_member_channel", "no_speak_permission_sends_to_ctx_channel"],
    )
    async def test_no_permission_sends_guidance_and_returns_early(
        self, mock_bot, member_in_voice_channel, connect, speak, use_ctx
    ):
        """[목적] 음성 채널 연결/발언 권한이 없으면 안내 메시지 전송 후 no_permission을 반환하며 조기 종료되는지 검증

        [검증]
        0. "no_permission"을 반환함
        1. connect 권한이 없고 ctx 미제공 시 멤버의 음성 채널로 권한 안내 메시지가 전송됨
        2. speak 권한이 없고 ctx 제공 시 ctx로 권한 안내 메시지가 전송됨
        3. 두 경우 모두 연결(connect)이 시도되지 않음
        """
        guild, member, channel = member_in_voice_channel(connect=connect, speak=speak)
        ctx = MagicMock()
        ctx.send = AsyncMock()

        with patch("discord.utils.get", return_value=None):
            result = await play_music(mock_bot, guild, member.id, ctx=ctx if use_ctx else None, is_refresh=False)

        assert result == "no_permission"
        target = ctx if use_ctx else channel
        target.send.assert_called_once_with("⛔ 해당 음성 채널에 연결 권한이 없습니다.")
        channel.connect.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_queue_connects_but_returns_early(self, mock_bot, member_in_voice_channel):
        """[목적] 음성 채널 연결은 하되 대기열이 비어있으면 재생 없이 종료되는지 검증

        [검증]
        1. member_voice_channel.connect가 호출됨
        2. send_play_history가 호출되지 않음
        """
        guild, member, channel = member_in_voice_channel()
        channel.connect = AsyncMock(return_value=MagicMock())

        with patch("bot.music.guild_music_queues", {}), \
                patch("discord.utils.get", return_value=None), \
                patch("bot.music.send_play_history", new_callable=AsyncMock) as mock_send_history:
            await play_music(mock_bot, guild, member.id, is_refresh=False)

        channel.connect.assert_called_once()
        mock_send_history.assert_not_called()

    @pytest.mark.asyncio
    async def test_connects_plays_and_sends_history(self, mock_bot, member_in_voice_channel):
        """[목적] 신규 연결 후 곡을 재생하고 재생 기록을 전송하는지 검증

        [검증]
        1. voice_channel.connect가 호출됨
        2. voice_client.play가 호출됨
        3. 재생중 안내 메시지가 전송됨
        4. send_play_history가 song/member.id/bot.redis_client로 호출됨
        """
        guild, member, channel = member_in_voice_channel(member_id=42)
        new_voice_client = MagicMock()
        channel.connect = AsyncMock(return_value=new_voice_client)

        song = {"title": "Song A", "source": "src", "video_id": "vid"}

        with patch("bot.music.guild_music_queues", {1: [song]}), \
                patch("discord.utils.get", return_value=None), \
                patch("discord.FFmpegPCMAudio", return_value=MagicMock()), \
                patch("discord.PCMVolumeTransformer", return_value=MagicMock()), \
                patch("bot.music.send_play_history", new_callable=AsyncMock) as mock_send_history:
            await play_music(mock_bot, guild, member.id, is_refresh=False)
            await asyncio.sleep(0)

        channel.connect.assert_called_once()
        new_voice_client.play.assert_called_once()
        channel.send.assert_called_once_with("🎶 재생중: **Song A**", view=ANY)
        mock_send_history.assert_called_once_with(song, 42, mock_bot.redis_client)

    @pytest.mark.asyncio
    async def test_connected_voice_client_channel_is_used_without_move(
        self, mock_bot, member_in_voice_channel, voice_client_factory
    ):
        """[목적] 이미 연결된 경우 voice_client 채널을 그대로 사용하고 이동/재연결하지 않는지 검증

        [검증]
        1. voice_client.move_to와 요청자 채널의 connect가 호출되지 않음
        2. voice_client.play가 호출됨
        3. 재생중 메시지가 voice_client.channel로 전송됨
        """
        guild, member, member_channel = member_in_voice_channel()
        bot_channel = MagicMock()
        bot_channel.send = AsyncMock()
        bot_channel.voice_states = {member.id: MagicMock()}
        voice_client = voice_client_factory(is_connected=True, channel=bot_channel)

        song = {"title": "t", "source": "s", "video_id": "v"}

        with patch("bot.music.guild_music_queues", {1: [song]}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("discord.FFmpegPCMAudio", return_value=MagicMock()), \
                patch("discord.PCMVolumeTransformer", return_value=MagicMock()), \
                patch("bot.music.send_play_history", new_callable=AsyncMock):
            await play_music(mock_bot, guild, member.id, is_refresh=False)
            await asyncio.sleep(0)

        voice_client.move_to.assert_not_called()
        member_channel.connect.assert_not_called()
        voice_client.play.assert_called_once()
        bot_channel.send.assert_called_once_with("🎶 재생중: **t**", view=ANY)

    @pytest.mark.asyncio
    async def test_connected_voice_client_works_without_requester_in_voice(self, mock_bot, voice_client_factory):
        """[목적] 연결돼 있으면 요청자가 어느 음성 채널에도 없어도 재생이 진행되는지 검증

        [검증]
        1. find_voice_channel 없이도 조기 종료되지 않고 voice_client.play가 호출됨
        """
        guild = _make_guild(1, [])
        channel = MagicMock()
        channel.send = AsyncMock()
        channel.voice_states = {}
        voice_client = voice_client_factory(is_connected=True, channel=channel)

        with patch("bot.music.guild_music_queues", {1: [{"title": "t", "source": "s", "video_id": "v"}]}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("discord.FFmpegPCMAudio", return_value=MagicMock()), \
                patch("discord.PCMVolumeTransformer", return_value=MagicMock()), \
                patch("bot.music.send_play_history", new_callable=AsyncMock):
            await play_music(mock_bot, guild, 1, is_refresh=False)

        voice_client.play.assert_called_once()

    @pytest.mark.asyncio
    async def test_requester_left_skips_history_but_plays_and_next_requester_gets_history(
        self, mock_bot, voice_client_factory, caplog
    ):
        """[목적] A 이탈 후 B만 남으면 A의 곡은 재생되되 기록이 미발행되고, B의 곡은 B에게 기록이 발행되는지 검증

        [검증]
        1. A(1)의 곡: voice_client.play 호출, send_play_history 미호출, INFO 로그("요청자 부재로 재생 기록 미발행")
        2. B(2)의 곡: send_play_history가 (song_b, 2, redis_client)로 호출됨
        """
        guild = MagicMock(id=1)
        channel = MagicMock()
        channel.send = AsyncMock()
        channel.voice_states = {2: MagicMock()}
        voice_client = voice_client_factory(is_connected=True, channel=channel)
        song_a = {"title": "A", "source": "sa", "video_id": "va", "discord_id": 1}
        song_b = {"title": "B", "source": "sb", "video_id": "vb", "discord_id": 2}

        with caplog.at_level(logging.INFO), \
                patch("bot.music.guild_music_queues", {1: [song_a, song_b]}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("discord.FFmpegPCMAudio", return_value=MagicMock()), \
                patch("discord.PCMVolumeTransformer", return_value=MagicMock()), \
                patch("bot.music.send_play_history", new_callable=AsyncMock) as mock_send_history:
            await play_music(mock_bot, guild, 1, is_refresh=False)

            voice_client.play.assert_called_once()
            mock_send_history.assert_not_called()
            assert any(
                r.levelno == logging.INFO and "요청자 부재로 재생 기록 미발행" in r.getMessage() for r in caplog.records
            )

            await play_music(mock_bot, guild, 2, is_refresh=False)

        assert voice_client.play.call_count == 2
        mock_send_history.assert_called_once_with(song_b, 2, mock_bot.redis_client)

    @pytest.mark.asyncio
    async def test_is_refresh_requeries_song_info(self, mock_bot, member_in_voice_channel, voice_client_factory):
        """[목적] is_refresh=True일 때 video_id 기반 URL로 song 정보를 재조회하는지 검증

        [검증]
        1. get_song_info가 watch URL과 from_url=True로 호출됨
        2. 재생중 메시지가 갱신된 title로 전송됨
        3. send_play_history가 갱신된 song으로 호출됨
        """
        guild, member, channel = member_in_voice_channel()
        voice_client = voice_client_factory(is_connected=True, channel=channel)

        old_song = {"title": "old", "source": "old-src", "video_id": "vid123"}
        refreshed_song = {"title": "fresh", "source": "fresh-src", "video_id": "vid123"}

        with patch("bot.music.guild_music_queues", {1: [old_song]}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.get_song_info", return_value=refreshed_song) as mock_get_song_info, \
                patch("discord.FFmpegPCMAudio", return_value=MagicMock()), \
                patch("discord.PCMVolumeTransformer", return_value=MagicMock()), \
                patch("bot.music.send_play_history", new_callable=AsyncMock) as mock_send_history:
            await play_music(mock_bot, guild, member.id, is_refresh=True)
            await asyncio.sleep(0)

        mock_get_song_info.assert_called_once_with(
            "https://www.youtube.com/watch?v=vid123", from_url=True
        )
        channel.send.assert_called_once_with("🎶 재생중: **fresh**", view=ANY)
        mock_send_history.assert_called_once_with(refreshed_song, 1, mock_bot.redis_client)

    @pytest.mark.asyncio
    async def test_is_refresh_failure_keeps_old_song(self, mock_bot, member_in_voice_channel, voice_client_factory):
        """[목적] is_refresh 재조회가 실패하면 기존 song 정보를 그대로 사용하는지 검증

        [검증]
        1. 재생중 메시지가 기존 title로 전송됨
        2. send_play_history가 기존 song으로 호출됨
        """
        guild, member, channel = member_in_voice_channel()
        voice_client = voice_client_factory(is_connected=True, channel=channel)

        old_song = {"title": "old", "source": "old-src", "video_id": "vid123"}

        with patch("bot.music.guild_music_queues", {1: [old_song]}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.get_song_info", side_effect=Exception("boom")), \
                patch("discord.FFmpegPCMAudio", return_value=MagicMock()), \
                patch("discord.PCMVolumeTransformer", return_value=MagicMock()), \
                patch("bot.music.send_play_history", new_callable=AsyncMock) as mock_send_history:
            await play_music(mock_bot, guild, member.id, is_refresh=True)
            await asyncio.sleep(0)

        channel.send.assert_called_once_with("🎶 재생중: **old**", view=ANY)
        mock_send_history.assert_called_once_with(old_song, 1, mock_bot.redis_client)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "from_web, expected_message",
        [
            (True, "🌐 웹에서 요청한 곡입니다.\n🎶 재생중: **Song A**"),
            (None, "🎶 재생중: **Song A**"),
        ],
        ids=["from_web_adds_notice", "no_flag_keeps_default_message"],
    )
    async def test_playing_message_depends_on_from_web(
        self, mock_bot, member_in_voice_channel, voice_client_factory, from_web, expected_message
    ):
        """[목적] 곡의 from_web 플래그에 따라 재생중 메시지 형식이 달라지는지 검증

        [검증]
        1. from_web=True면 웹 요청 안내가 포함된 메시지가 전송됨
        2. 플래그가 없으면 기존 "🎶 재생중" 메시지가 전송됨
        """
        guild, member, channel = member_in_voice_channel()
        voice_client = voice_client_factory(is_connected=True, channel=channel)
        song = {"title": "Song A", "source": "src", "video_id": "vid"}
        if from_web:
            song["from_web"] = True

        with patch("bot.music.guild_music_queues", {1: [song]}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("discord.FFmpegPCMAudio", return_value=MagicMock()), \
                patch("discord.PCMVolumeTransformer", return_value=MagicMock()), \
                patch("bot.music.send_play_history", new_callable=AsyncMock):
            await play_music(mock_bot, guild, member.id, is_refresh=False)
            await asyncio.sleep(0)

        channel.send.assert_called_once_with(expected_message, view=ANY)

    @pytest.mark.asyncio
    async def test_is_refresh_preserves_from_web_flag(self, mock_bot, member_in_voice_channel, voice_client_factory):
        """[목적] is_refresh로 곡 정보가 교체되어도 from_web 플래그가 유지되는지 검증

        [검증]
        1. 재생중 메시지에 웹 요청 안내가 포함됨
        2. send_play_history에 전달된 song["from_web"]이 True임
        """
        guild, member, channel = member_in_voice_channel()
        voice_client = voice_client_factory(is_connected=True, channel=channel)
        old_song = {"title": "old", "source": "old-src", "video_id": "vid123", "from_web": True}
        refreshed_song = {"title": "fresh", "source": "fresh-src", "video_id": "vid123"}

        with patch("bot.music.guild_music_queues", {1: [old_song]}), \
                patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.get_song_info", return_value=refreshed_song), \
                patch("discord.FFmpegPCMAudio", return_value=MagicMock()), \
                patch("discord.PCMVolumeTransformer", return_value=MagicMock()), \
                patch("bot.music.send_play_history", new_callable=AsyncMock) as mock_send_history:
            await play_music(mock_bot, guild, member.id, is_refresh=True)
            await asyncio.sleep(0)

        channel.send.assert_called_once_with("🌐 웹에서 요청한 곡입니다.\n🎶 재생중: **fresh**", view=ANY)
        assert mock_send_history.call_args.args[0]["from_web"] is True

    @pytest.mark.asyncio
    async def test_user_not_in_voice_returns_without_action(self, mock_bot):
        """[목적] 연결도 없고 요청자도 음성 채널에 없으면 아무 동작 없이 종료되는지 검증

        [검증]
        1. None을 반환함
        """
        guild = _make_guild(1, [])

        with patch("discord.utils.get", return_value=None):
            result = await play_music(mock_bot, guild, 1, is_refresh=False)

        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "use_ctx",
        [False, True],
        ids=["sends_to_member_channel", "sends_to_ctx_channel"],
    )
    async def test_connect_failure_sends_guidance_and_returns_connect_failed(
        self, mock_bot, member_in_voice_channel, use_ctx
    ):
        """[목적] 음성 채널 연결에 실패하면 안내 메시지 전송 후 connect_failed를 반환하는지 검증

        [검증]
        1. "connect_failed"를 반환함
        2. 안내 메시지가 전송됨
        3. 재생 기록이 전송되지 않음
        """
        guild, member, channel = member_in_voice_channel()
        channel.connect = AsyncMock(side_effect=Exception("timeout"))
        ctx = MagicMock()
        ctx.send = AsyncMock()

        with patch("bot.music.guild_music_queues", {1: [{"title": "t", "source": "s", "video_id": "v"}]}), \
                patch("discord.utils.get", return_value=None), \
                patch("bot.music.send_play_history", new_callable=AsyncMock) as mock_send_history:
            result = await play_music(mock_bot, guild, member.id, ctx=ctx if use_ctx else None, is_refresh=False)

        assert result == "connect_failed"
        target = ctx if use_ctx else channel
        target.send.assert_called_once_with("⚠️ 음성 채널 연결에 실패했습니다.")
        mock_send_history.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_permission_logs_warning(self, mock_bot, member_in_voice_channel, caplog):
        """[목적] 봇 권한이 없을 때 WARNING 로그가 남는지 검증

        [검증]
        1. "no_permission"을 반환함
        2. WARNING 로그("권한 없음")가 남음
        """
        guild, member, _channel = member_in_voice_channel(connect=False, speak=False)

        with caplog.at_level(logging.WARNING):
            result = await play_music(mock_bot, guild, member.id, is_refresh=False)

        assert result == "no_permission"
        assert any(r.levelno == logging.WARNING and "권한 없음" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_member_not_in_voice_logs_warning(self, mock_bot, caplog):
        """[목적] 요청자가 음성 채널에 없을 때 WARNING 로그가 남는지 검증

        [검증]
        1. WARNING 로그("음성 채널 없음")가 남음
        """
        guild = _make_guild(1, [])

        with caplog.at_level(logging.WARNING):
            await play_music(mock_bot, guild, 1, is_refresh=False)

        assert any(r.levelno == logging.WARNING and "음성 채널 없음" in r.getMessage() for r in caplog.records)

    @pytest.mark.asyncio
    async def test_send_play_history_awaited_before_play(self, mock_bot, member_in_voice_channel):
        """[목적] send_play_history가 create_task가 아닌 await로 voice_client.play 이전에 완료되는지 검증

        [검증]
        1. send_play_history가 song/member.id/bot.redis_client로 호출됨
        2. 코루틴이 끝까지 실행(await 완료)된 뒤에 voice_client.play가 호출됨
        """
        guild, member, channel = member_in_voice_channel(member_id=42)
        voice_client = MagicMock()
        channel.connect = AsyncMock(return_value=voice_client)
        song = {"title": "Song A", "source": "src", "video_id": "vid"}
        events = []

        async def fake_history(*args):
            await asyncio.sleep(0)
            events.append("history_done")

        voice_client.play.side_effect = lambda *a, **k: events.append("play")

        with patch("bot.music.guild_music_queues", {1: [song]}), \
                patch("discord.utils.get", return_value=None), \
                patch("discord.FFmpegPCMAudio", return_value=MagicMock()), \
                patch("discord.PCMVolumeTransformer", return_value=MagicMock()), \
                patch("bot.music.send_play_history", side_effect=fake_history) as mock_send_history:
            await play_music(mock_bot, guild, member.id, is_refresh=False)

        mock_send_history.assert_called_once_with(song, 42, mock_bot.redis_client)
        assert events == ["history_done", "play"]


class TestFfmpegOptions:
    def test_options_have_no_pcm_conflicting_flags(self):
        """[목적] FFmpegPCMAudio가 부여하는 옵션과 충돌하는 플래그가 제거되었는지 회귀 검증 (#58)

        [검증]
        1. libopus 코덱 지정이 없음 (-f s16le 충돌, ffmpeg 종료 코드 234)
        2. -ar, -ac, -b:a 옵션이 없음
        """
        options = FFMPEG_OPTIONS['options']

        for forbidden in ("libopus", "-ar", "-ac", "-b:a"):
            assert forbidden not in options
