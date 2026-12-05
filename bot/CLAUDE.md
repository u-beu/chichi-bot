# chichi-bot/bot Guidelines

## Tech Stack
- Python 3.10+, discord.py, redis-py (asyncio), ffmpeg, yt-dlp

## Common Commands
- Run Bot: `python main.py`

## Development Rules
- **Modular Structure:** `discord.ext.commands.Cog` 기반 명령어 및 이벤트 리스너 모듈화
- **Redis Subscriber:**
  - 독립 비동기(`asyncio`) 백그라운드 태스크로 Redis List (`bot:commands` 키, `BLMOVE` 방식) 메시지 소비
  - 봇 재시작 시에도 중단 기간 내 발행 메시지가 손실 없이 처리되도록 구조 유지
  - 별도 Redis client를 만들지 않고 `bot.redis_client`를 공유. 종료 시(`ChichiBot.close()`) `stop_subscriber()`로 구독 태스크를 취소한 뒤 Redis client 종료
  - `BLMOVE`로 요청을 processing 리스트(`bot:commands:processing`)로 옮겨 처리하고, 처리 후 `LREM`으로 제거. 구독 시작 시 processing에 남은 요청을 원래 큐로 복구 (Redis 서버 6.2+ 필요)
  - 처리 중 예외는 로그 후 `LREM`(재시작마다 재처리 방지), 종료(취소)·크래시는 `LREM`하지 않아 다음 기동 때 재처리됨
  - at-least-once: `LREM` 직전 크래시 시 같은 요청이 한 번 더 처리되어 같은 곡이 중복 재생될 수 있음 (알려진 한계)
- **Queue Schema (Redis List):**
  - 소비: `bot:commands` <- `{"action": "playback", "discordId", "query", "videoId", "mode"}` (`mode`는 `play`|`add`, 없거나 알 수 없는 값은 `play`로 처리)
  - 발행: `spring:play-history` -> `{"title", "uploader", "image", "videoId", "discordId"}`
  - 발행: `spring:playback-failure` -> `{"discordId", "status"}` (API 재생 요청 실패 시 발행, `status`는 아래 6종)
    - `not_in_voice`: 요청 시점 또는 검색 직후 사용자가 어느 길드의 음성 채널에도 없음
    - `video_too_long`: 영상 길이가 `MAX_DURATION`(2시간) 초과
    - `search_failed`: 그 외 곡 정보 조회 실패(검색 결과 없음, yt-dlp 오류, 라이브 영상 등)
    - `no_permission`: 봇의 음성 채널 connect/speak 권한 없음
    - `connect_failed`: 음성 채널 `connect()` 실패
    - `playback_failed`: 재생 시작 중 예외, 재생 중 ffmpeg 오류 또는 대기열 다음 곡 시작 실패
  - JSON 형식 오류, 미등록 `action`, `discordId` 누락·부적합 요청은 경고 로그 후 폐기
- **Environment Variables:**
  - `DISCORD_TOKEN`: Discord bot 토큰
  - `BOT_QUEUE_KEY`: 요청 큐 키 (기본값 `bot:commands`)
  - `SPRING_PLAY_HISTORY_QUEUE_KEY`: 재생 기록 발행 큐 키 (기본값 `spring:play-history`)
  - `SPRING_PLAYBACK_FAILURE_QUEUE_KEY`: API 재생(playback) 요청 실패 결과 발행 큐 키 (기본값 `spring:playback-failure`)
  - `main.py`가 `load_dotenv()`를 먼저 호출한 뒤 `bot` 모듈을 import (모듈 레벨 `os.getenv`가 `.env`를 읽도록)
- **Metadata Sync:** `chichi` (Spring Boot) 백엔드로의 재생 상태/메타데이터 전달 시 Redis 메시지 버스 활용
- **Audio Streaming:**
  - 음성 채널 오디오 처리 시 적절한 재연결 옵션이 포함된 `FFmpeg` 활용
  - 채널 연결 해제, 권한 확인 작업의 안전한 처리
  - 대기열이 비었거나 봇이 있는 음성 채널에 봇을 제외한 사용자가 없으면 대기열 삭제 및 음성 연결 종료
  - 곡마다 요청자 `discordId`를 저장. 재생 기록·재생 실패 알림은 해당 곡 요청자 기준으로 발행하고, 요청자가 나간 곡도 채널에 사용자가 있으면 재생하되 요청자가 봇 채널에 없으면 재생 기록은 발행하지 않음 (곡 시작 시점에만 판정)
  - 웹 UI(API) 재생 요청은 `!play`와 동일하게 재생 중이면 현재 곡을 중단하고 즉시 재생
  - 웹 UI(API) 재생 요청 중 `mode=add`는 재생/일시정지 중일 때 `!play --add`처럼 현재 곡을 유지하고 대기열 맨 뒤에 추가 (재생 중이 아니면 즉시 재생)
  - 웹 UI(API) 요청 곡은 대기열 추가·재생중 채팅 메시지 앞에 "🌐 웹에서 요청한 곡입니다." 안내를 붙임 (대기열을 거쳐 시작되는 곡도 유지)
  - 웹 UI(API) 재생 요청에 `videoId`가 있으면 검색 없이 해당 영상을 바로 resolve하고, 없을 때만 `query`로 검색
  - `!stop`은 대기열을 삭제하고 음성 채널에서 퇴장(완전 종료). 이어 듣기는 `!pause`/`!resume`으로 처리하며, 일시정지 중인 곡도 재생 중으로 취급
  - `!pause` 후 `PAUSE_TIMEOUT_SEC`(20분) 안에 `!resume`하지 않으면 대기열 삭제 및 음성 연결 종료 (스트림 URL 만료 및 연결 점유 방지)
  - `!skip`/`!stop`/`!pause`/`!resume`/`!clear`는 호출자가 음성 채널에 있어야 하며, 모든 명령은 서버(길드)에서만 사용 가능(DM은 `cog_check`에서 차단)
- **Error Handling:** Discord API 및 네트워크 에러 예외 처리 및 로깅 (봇 이벤트 루프 중단 금지)