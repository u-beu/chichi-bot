import asyncio

import discord
import pytest
from unittest.mock import ANY, AsyncMock, MagicMock, patch

from bot.music import HISTORY_URL, PlayerView, after_playing, delete_player_message, play_music


@pytest.fixture(autouse=True)
def isolated_state():
    """전역 상태(재생 메시지/대기열/일시정지 태스크)를 테스트마다 격리."""
    with patch.dict("bot.music.guild_player_messages", {}, clear=True), \
            patch.dict("bot.music.guild_music_queues", {}, clear=True), \
            patch.dict("bot.music.guild_pause_tasks", {}, clear=True):
        yield


def _make_interaction(guild_id=1, user_channel=None):
    interaction = MagicMock()
    interaction.guild.id = guild_id
    interaction.user.voice.channel = user_channel
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.channel = MagicMock()
    return interaction


def _button(view, label):
    return next(c for c in view.children if c.label == label)


@pytest.fixture
def bot_channel():
    return MagicMock()


@pytest.fixture
def view_with_vc(mock_bot, voice_client_factory, bot_channel):
    """voice_client가 mock_bot.voice_clients에 등록된 PlayerView와 voice_client를 반환하는 팩토리."""
    def _make(**vc_kwargs):
        voice_client = voice_client_factory(channel=bot_channel, **vc_kwargs)
        mock_bot.voice_clients = [voice_client]
        view = PlayerView(mock_bot)
        return view, voice_client
    return _make


@pytest.fixture
def patch_get_vc():
    """discord.utils.get이 지정한 voice_client를 반환하도록 패치."""
    def _patch(voice_client):
        return patch("discord.utils.get", return_value=voice_client)
    return _patch


class TestInteractionCheck:
    @pytest.mark.asyncio
    async def test_same_channel_returns_true(self, mock_bot, voice_client_factory, bot_channel, patch_get_vc):
        """[목적] 사용자가 봇과 같은 음성 채널에 있으면 버튼 사용을 허용하는지 검증

        [검증]
        1. True를 반환함
        2. 안내 메시지가 전송되지 않음
        """
        view = PlayerView(mock_bot)
        interaction = _make_interaction(user_channel=bot_channel)

        with patch_get_vc(voice_client_factory(channel=bot_channel)):
            result = await view.interaction_check(interaction)

        assert result is True
        interaction.response.send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_different_channel_returns_false_with_ephemeral(self, mock_bot, voice_client_factory, bot_channel, patch_get_vc):
        """[목적] 사용자가 다른 음성 채널에 있으면 차단하는지 검증

        [검증]
        1. False를 반환함
        2. ephemeral 안내 메시지가 전송됨
        """
        view = PlayerView(mock_bot)
        interaction = _make_interaction(user_channel=MagicMock())

        with patch_get_vc(voice_client_factory(channel=bot_channel)):
            result = await view.interaction_check(interaction)

        assert result is False
        interaction.response.send_message.assert_called_once_with(ANY, ephemeral=True)

    @pytest.mark.asyncio
    async def test_user_not_in_voice_returns_false(self, mock_bot, voice_client_factory, bot_channel, patch_get_vc):
        """[목적] 사용자가 음성 채널에 없으면 차단하는지 검증

        [검증]
        1. False를 반환함
        2. ephemeral 안내 메시지가 전송됨
        """
        view = PlayerView(mock_bot)
        interaction = _make_interaction()
        interaction.user.voice = None

        with patch_get_vc(voice_client_factory(channel=bot_channel)):
            result = await view.interaction_check(interaction)

        assert result is False
        interaction.response.send_message.assert_called_once_with(ANY, ephemeral=True)

    @pytest.mark.asyncio
    async def test_no_bot_voice_client_returns_false(self, mock_bot, bot_channel, patch_get_vc):
        """[목적] 봇이 음성 채널에 연결되어 있지 않으면 차단하는지 검증

        [검증]
        1. False를 반환함
        2. ephemeral 안내 메시지가 전송됨
        """
        view = PlayerView(mock_bot)
        interaction = _make_interaction(user_channel=bot_channel)

        with patch_get_vc(None):
            result = await view.interaction_check(interaction)

        assert result is False
        interaction.response.send_message.assert_called_once_with(ANY, ephemeral=True)


class TestPauseResumeButton:
    @pytest.mark.asyncio
    async def test_playing_pauses_and_registers_timeout(self, view_with_vc, patch_get_vc):
        """[목적] 재생 중 버튼 클릭 시 일시정지 및 타임아웃 태스크 등록을 검증

        [검증]
        1. voice_client.pause가 호출됨
        2. guild_pause_tasks에 태스크가 등록됨
        3. 버튼 라벨이 "재개"로 바뀌고 edit_message가 호출됨
        """
        from bot.music import guild_pause_tasks
        view, voice_client = view_with_vc(is_playing=True)
        interaction = _make_interaction()
        button = _button(view, "일시정지")

        with patch_get_vc(voice_client), \
                patch("bot.music._pause_timeout", new_callable=AsyncMock):
            await button.callback(interaction)

        voice_client.pause.assert_called_once()
        assert 1 in guild_pause_tasks
        assert button.label == "재개"
        interaction.response.edit_message.assert_called_once_with(view=view)

    @pytest.mark.asyncio
    async def test_paused_resumes_and_cancels_timeout(self, view_with_vc, patch_get_vc):
        """[목적] 일시정지 중 버튼 클릭 시 재개 및 타임아웃 취소를 검증

        [검증]
        1. voice_client.resume이 호출됨
        2. 타임아웃 태스크가 취소되고 딕셔너리에서 제거됨
        3. 버튼 라벨이 "일시정지"로 바뀌고 edit_message가 호출됨
        """
        from bot.music import guild_pause_tasks
        view, voice_client = view_with_vc(is_paused=True)
        task = MagicMock()
        guild_pause_tasks[1] = task
        interaction = _make_interaction()
        button = _button(view, "일시정지")
        button.label = "재개"

        with patch_get_vc(voice_client):
            await button.callback(interaction)

        voice_client.resume.assert_called_once()
        task.cancel.assert_called_once()
        assert 1 not in guild_pause_tasks
        assert button.label == "일시정지"
        interaction.response.edit_message.assert_called_once_with(view=view)

    @pytest.mark.asyncio
    async def test_nothing_playing_sends_ephemeral(self, view_with_vc, patch_get_vc):
        """[목적] 재생도 일시정지도 아닐 때 안내 메시지를 보내는지 검증

        [검증]
        1. ephemeral 안내 메시지가 전송됨
        2. pause/resume이 호출되지 않고 edit_message도 호출되지 않음
        """
        view, voice_client = view_with_vc()
        interaction = _make_interaction()

        with patch_get_vc(voice_client):
            await _button(view, "일시정지").callback(interaction)

        interaction.response.send_message.assert_called_once_with(ANY, ephemeral=True)
        voice_client.pause.assert_not_called()
        voice_client.resume.assert_not_called()
        interaction.response.edit_message.assert_not_called()


class TestSkipButton:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [{"is_playing": True}, {"is_paused": True}], ids=["playing", "paused"])
    async def test_skip_sends_notice_and_stops(self, view_with_vc, patch_get_vc, state):
        """[목적] 재생/일시정지 중 스킵 시 안내 후 재생을 중단하는지 검증

        [검증]
        1. 공개 안내 메시지가 전송됨(ephemeral 아님)
        2. voice_client.stop이 호출됨
        """
        view, voice_client = view_with_vc(**state)
        interaction = _make_interaction()

        with patch_get_vc(voice_client):
            await _button(view, "스킵").callback(interaction)

        interaction.response.send_message.assert_called_once_with("⏭️ 다음 곡을 재생합니다.")
        voice_client.stop.assert_called_once()

    @pytest.mark.asyncio
    async def test_nothing_playing_sends_ephemeral(self, view_with_vc, patch_get_vc):
        """[목적] 재생 중인 곡이 없을 때 스킵 버튼이 안내만 하는지 검증

        [검증]
        1. ephemeral 안내 메시지가 전송됨
        2. voice_client.stop이 호출되지 않음
        """
        view, voice_client = view_with_vc()
        interaction = _make_interaction()

        with patch_get_vc(voice_client):
            await _button(view, "스킵").callback(interaction)

        interaction.response.send_message.assert_called_once_with(ANY, ephemeral=True)
        voice_client.stop.assert_not_called()


class TestShutdownButton:
    @pytest.mark.asyncio
    async def test_clears_queue_and_disconnects(self, view_with_vc, patch_get_vc):
        """[목적] 봇 종료 버튼이 대기열을 비우고 연결을 종료하는지 검증

        [검증]
        1. guild_music_queues에서 해당 길드 큐가 제거됨
        2. 안내 메시지가 전송됨
        3. voice_client.disconnect가 호출됨
        """
        from bot.music import guild_music_queues
        view, voice_client = view_with_vc(is_playing=True)
        guild_music_queues[1] = [{"title": "t"}]
        interaction = _make_interaction()

        with patch_get_vc(voice_client):
            await _button(view, "봇 종료").callback(interaction)

        assert 1 not in guild_music_queues
        interaction.response.send_message.assert_called_once_with("🛑 봇을 종료합니다.")
        voice_client.disconnect.assert_called_once()


class TestQueueButton:
    @pytest.mark.asyncio
    async def test_empty_queue_sends_ephemeral(self, mock_bot):
        """[목적] 대기열이 비었을 때 안내하는지 검증

        [검증]
        1. "빈 대기열"이 ephemeral로 전송됨
        """
        view = PlayerView(mock_bot)
        interaction = _make_interaction()

        await _button(view, "대기열").callback(interaction)

        interaction.response.send_message.assert_called_once_with("빈 대기열", ephemeral=True)

    @pytest.mark.asyncio
    async def test_lists_songs(self, mock_bot):
        """[목적] 10곡 이하일 때 전체 목록이 표시되는지 검증

        [검증]
        1. 모든 곡 제목이 번호와 함께 포함됨
        2. "더 있음" 문구가 없음
        3. ephemeral로 전송됨
        """
        from bot.music import guild_music_queues
        guild_music_queues[1] = [{"title": f"s{i}"} for i in range(1, 4)]
        view = PlayerView(mock_bot)
        interaction = _make_interaction()

        await _button(view, "대기열").callback(interaction)

        message = interaction.response.send_message.call_args.args[0]
        assert "1. s1" in message and "3. s3" in message
        assert "더 있음" not in message
        assert interaction.response.send_message.call_args.kwargs == {"ephemeral": True}

    @pytest.mark.asyncio
    async def test_over_ten_songs_truncated(self, mock_bot):
        """[목적] 10곡 초과 시 10곡까지만 표시하고 나머지 개수를 안내하는지 검증

        [검증]
        1. 10번째 곡까지 포함되고 11번째 곡은 제외됨
        2. "...외 2곡 더 있음"이 포함됨
        """
        from bot.music import guild_music_queues
        guild_music_queues[1] = [{"title": f"s{i}"} for i in range(1, 13)]
        view = PlayerView(mock_bot)
        interaction = _make_interaction()

        await _button(view, "대기열").callback(interaction)

        message = interaction.response.send_message.call_args.args[0]
        assert "10. s10" in message
        assert "s11" not in message
        assert "...외 2곡 더 있음" in message


class TestPlayerViewLayout:
    @pytest.mark.asyncio
    async def test_button_rows_and_link(self, mock_bot):
        """[목적] 버튼 배치와 재생 기록 링크 버튼을 검증

        [검증]
        1. link 스타일 버튼의 url이 HISTORY_URL이고 row=1
        2. 일시정지/스킵/봇 종료는 row0, 대기열은 row1
        3. 콜백 버튼은 4개
        """
        view = PlayerView(mock_bot)

        links = [c for c in view.children if c.style == discord.ButtonStyle.link]
        callbacks = [c for c in view.children if c.style != discord.ButtonStyle.link]

        assert len(links) == 1
        assert links[0].url == HISTORY_URL
        assert links[0].row == 1
        assert len(callbacks) == 4
        assert {c.label: c.row for c in callbacks} == {"일시정지": 0, "스킵": 0, "봇 종료": 0, "대기열": 1}


class TestDeletePlayerMessage:
    @pytest.mark.asyncio
    async def test_deletes_message_stops_view_and_removes(self):
        """[목적] 저장된 재생중 메시지를 삭제하고 정리하는지 검증

        [검증]
        1. message.delete가 호출됨
        2. view.stop이 호출됨
        3. guild_player_messages에서 제거됨
        """
        from bot.music import guild_player_messages
        view = MagicMock()
        view.message.delete = AsyncMock()
        guild_player_messages[1] = view

        await delete_player_message(1)

        view.message.delete.assert_called_once()
        view.stop.assert_called_once()
        assert 1 not in guild_player_messages

    @pytest.mark.asyncio
    async def test_no_stored_view_does_nothing(self):
        """[목적] 저장된 메시지가 없을 때 아무 일도 하지 않는지 검증

        [검증]
        1. 예외 없이 종료되고 딕셔너리가 비어 있음
        """
        from bot.music import guild_player_messages

        await delete_player_message(1)

        assert guild_player_messages == {}

    @pytest.mark.asyncio
    async def test_http_exception_is_logged_and_removed(self, caplog):
        """[목적] 삭제 중 HTTPException이 발생해도 예외가 전파되지 않는지 검증

        [검증]
        1. 예외가 전파되지 않음
        2. 에러 로그가 남음
        3. 딕셔너리에서 제거됨
        """
        from bot.music import guild_player_messages
        view = MagicMock()
        view.message.delete = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "fail"))
        guild_player_messages[1] = view

        with caplog.at_level("ERROR"):
            await delete_player_message(1)

        assert "재생중 메시지 삭제 실패" in caplog.text
        assert 1 not in guild_player_messages


class TestPlayMusicStoresView:
    @pytest.mark.asyncio
    async def test_sent_view_is_stored(self, mock_bot, member_in_voice_channel, voice_client_factory):
        """[목적] play_music이 보낸 재생중 메시지의 view가 저장되는지 검증

        [검증]
        1. guild_player_messages[guild.id]가 send에 전달된 view와 동일함
        2. view.message가 send가 반환한 메시지임
        """
        from bot.music import guild_music_queues, guild_player_messages
        guild, member, channel = member_in_voice_channel(guild_id=1, member_id=1)
        sent = MagicMock()
        channel.send = AsyncMock(return_value=sent)
        new_vc = voice_client_factory(is_connected=True, channel=channel)
        channel.connect = AsyncMock(return_value=new_vc)
        guild_music_queues[1] = [{"title": "Song A", "source": "src", "video_id": "vid"}]

        with patch("discord.utils.get", return_value=None), \
                patch("discord.FFmpegPCMAudio", return_value=MagicMock()), \
                patch("discord.PCMVolumeTransformer", return_value=MagicMock()), \
                patch("bot.music.send_play_history", new_callable=AsyncMock):
            await play_music(mock_bot, guild, member.id, is_refresh=False)
            await asyncio.sleep(0)

        view = channel.send.call_args.kwargs["view"]
        assert isinstance(view, PlayerView)
        assert guild_player_messages[1] is view
        assert view.message is sent


class TestAfterPlayingDeletesMessage:
    @pytest.mark.asyncio
    async def test_empty_queue_deletes_before_disconnect(self, mock_bot, voice_client_factory):
        """[목적] 대기열 소진으로 퇴장할 때 disconnect 전에 마지막 메시지를 삭제하는지 검증

        [검증]
        1. delete_player_message가 guild.id로 호출됨
        2. 삭제가 disconnect보다 먼저 일어남
        """
        guild = MagicMock(id=1)
        channel = MagicMock(members=[MagicMock(bot=False)])
        channel.send = AsyncMock()
        voice_client = voice_client_factory(is_connected=True, channel=channel)
        disconnect_called_at_delete = []

        async def fake_delete(guild_id):
            disconnect_called_at_delete.append((guild_id, voice_client.disconnect.called))

        with patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.delete_player_message", side_effect=fake_delete):
            after_playing(mock_bot, guild, 1)
            await asyncio.sleep(0.01)

        assert disconnect_called_at_delete == [(1, False)]
        voice_client.disconnect.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_user_in_channel_deletes_before_disconnect(self, mock_bot, voice_client_factory):
        """[목적] 음성 채널에 사용자가 없어 퇴장할 때 disconnect 전에 메시지를 삭제하는지 검증

        [검증]
        1. delete_player_message가 호출된 시점에 disconnect는 아직 호출되지 않음
        2. 이후 disconnect가 호출됨
        """
        guild = MagicMock(id=1)
        channel = MagicMock(members=[MagicMock(bot=True)])
        voice_client = voice_client_factory(is_connected=True, channel=channel)
        disconnect_called_at_delete = []

        async def fake_delete(guild_id):
            disconnect_called_at_delete.append(voice_client.disconnect.called)

        with patch("discord.utils.get", return_value=voice_client), \
                patch("bot.music.delete_player_message", side_effect=fake_delete):
            after_playing(mock_bot, guild, 1)
            await asyncio.sleep(0.01)

        assert disconnect_called_at_delete == [False]
        voice_client.disconnect.assert_called_once()

    @pytest.mark.asyncio
    async def test_next_always_calls_delete_first(self, mock_bot):
        """[목적] next() 맨 앞에서 항상 delete_player_message가 호출되는지 검증

        [검증]
        1. voice_client가 없어 조기 종료되는 경로에서도 delete_player_message(guild.id)가 호출됨

        [한계] 봇 종료 버튼/일시정지 타임아웃 경로는 disconnect가 after 콜백을 일으키는 동작을
        단위 테스트로 재현할 수 없어, next() 진입 시 항상 삭제가 호출됨을 검증하는 것으로 대체함.
        """
        guild = MagicMock(id=7)

        with patch("discord.utils.get", return_value=None), \
                patch("bot.music.delete_player_message", new_callable=AsyncMock) as mock_delete:
            after_playing(mock_bot, guild, 1)
            await asyncio.sleep(0.01)

        mock_delete.assert_called_once_with(7)
