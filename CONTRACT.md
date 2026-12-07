# MuseConnect Multi-Agent Contract (FROZEN)

All 4 parallel Codex agents MUST adhere strictly to this contract and ONLY create/modify files in their assigned ownership scope. Do NOT edit `models.py`, `config.py`, `store.py`, `channels/base.py`, `muse/base.py`, or `pyproject.toml`.

---

## 1. File Ownership Matrix

| Agent | Exclusive Files |
| :--- | :--- |
| **Agent 1 (`muse_agent`)** | `src/muse_connect/muse/gateway.py`, `src/muse_connect/muse/media.py`, `src/muse_connect/muse/watcher.py`, `src/muse_connect/muse/mock.py`, `tests/test_muse.py` |
| **Agent 2 (`channels_media_agent`)** | `src/muse_connect/media/audio.py`, `src/muse_connect/media/stt.py`, `src/muse_connect/media/tts.py`, `src/muse_connect/channels/onebot_v11.py`, `src/muse_connect/channels/telegram.py`, `tests/test_channels.py`, `tests/test_media.py` |
| **Agent 3 (`core_backend_agent`)** | `src/muse_connect/core/formatter.py`, `src/muse_connect/core/router.py`, `src/muse_connect/web/auth.py`, `src/muse_connect/web/app.py`, `src/muse_connect/main.py`, `Dockerfile`, `docker-compose.yml`, `README.md`, `tests/test_router.py`, `tests/test_formatter.py`, `tests/test_web.py` |
| **Agent 4 (`webui_agent`)** | Everything under `web/` (and running `npm run build` outputs to `src/muse_connect/web/static/`) |

---

## 2. Python Cross-Module Signatures

### Agent 1 (`muse/*`)
- `src/muse_connect/muse/gateway.py`:
  - `parse_cookie_input(raw: str) -> dict[str, str]` (supports bare `hatch_sess` value, `a=b; c=d`, JSON `{"cookies": ...}` or `{"hatch_sess": ...}`, and Netscape `cookies.txt` lines; raises `MuseAuthError` if `hatch_sess` missing).
  - `class MuseGateway(MuseClient)`:
    - `__init__(self, settings: Settings)`
    - Implements every method on `MuseClient`.
    - Uses `muse_cli` (`muse_cli.gateway`, `muse_cli.cli`, `muse_cli.routes.json`) under `asyncio.to_thread` with an `asyncio.Lock` and proxy support (`settings.effective_proxy`).
    - Saves cookies to `settings.cookies_file` (mode `0600`) ONLY after validating auth. Never logs raw cookie values.
- `src/muse_connect/muse/media.py`:
  - `async def extract_attachments_from_event(gw: Any, event: dict[str, Any], media_dir: Path) -> list[Attachment]`
  - `async def prepare_outbound_items(gw: Any, text: str, attachments: list[Attachment] | None) -> list[dict[str, Any]]`
- `src/muse_connect/muse/watcher.py`:
  - `class MuseWatcher`:
    - `__init__(self, muse: MuseClient, store: StateStore, *, on_proactive_message: Callable[[MuseMessage], Awaitable[None]], on_approval: Callable[[ApprovalRequest], Awaitable[None]], on_auth_error: Callable[[str], Awaitable[None]], poll_interval: float = 2.5)`
    - `async def start(self) -> None`
    - `async def stop(self) -> None`
    - `async def poll_once(self) -> None`
- `src/muse_connect/muse/mock.py`:
  - `class MockMuseGateway(MuseClient)`:
    - `__init__(self, settings: Settings)`
    - Implements every method on `MuseClient` fully in-memory (pre-seeded Main Chat + 1 side chat, generates a real tiny PNG file in `settings.media_dir` when prompt mentions "画" / "image" / "draw", creates a pending approval when prompt mentions "审批" / "approve" / "email").
    - Helper methods: `enqueue_proactive_message(text: str) -> MuseMessage`, `enqueue_approval(title: str, description: str) -> ApprovalRequest`.

### Agent 2 (`media/*` & `channels/*`)
- `src/muse_connect/media/audio.py`:
  - `def ffmpeg_available() -> bool`
  - `async def convert_audio(src: Path, dst_ext: str, *, output_dir: Path | None = None) -> Path`
- `src/muse_connect/media/stt.py`:
  - `class STTClient`:
    - `__init__(self, settings: Settings)`
    - `def is_configured(self) -> bool`
    - `async def transcribe(self, audio_path: Path) -> str`
- `src/muse_connect/media/tts.py`:
  - `class TTSClient`:
    - `__init__(self, settings: Settings)`
    - `async def synthesize(self, text: str, output_dir: Path, *, voice: str | None = None, fmt: str = "mp3") -> Path`
- `src/muse_connect/channels/onebot_v11.py`:
  - `class OneBotV11Adapter(ChannelAdapter)`:
    - `channel_type = ChannelType.QQ`
    - `__init__(self, settings: Settings)`
    - Supports `settings.onebot_mode == "reverse"` (via `async def handle_reverse_ws(self, websocket: Any) -> None` for FastAPI `WebSocket`) AND `settings.onebot_mode == "forward"` (background `websockets` client).
    - Validates `settings.onebot_access_token` if configured (`Authorization: Bearer <token>` or `?access_token=`).
    - Parses OneBot v11 array/CQ segments (`text`, `at`, `image`, `record`, `file`) and sends text/image/record/file segments.
- `src/muse_connect/channels/telegram.py`:
  - `class TelegramAdapter(ChannelAdapter)`:
    - `channel_type = ChannelType.TELEGRAM`
    - `__init__(self, settings: Settings)`
    - Uses `httpx.AsyncClient` with `proxy=settings.effective_proxy` against Telegram Bot API (`getUpdates` long polling, `sendChatAction`, `sendMessage`, `editMessageText`, `deleteMessage`, `sendPhoto`, `sendDocument`, `sendVoice`, `getFile` download).
    - Handles private chats, group `@bot_username` mentions, photos, documents, voice/audio downloads, and inline progress editing.

### Agent 3 (`core/*`, `web/*`, `main.py`)
- `src/muse_connect/core/formatter.py`:
  - `def split_message(text: str, max_len: int) -> list[str]`
  - `def format_for_channel(text: str, channel: ChannelType) -> list[str]`
- `src/muse_connect/core/router.py`:
  - `class MessageRouter`:
    - `__init__(self, settings: Settings, muse: MuseClient, store: StateStore, channels: ChannelRegistry, *, stt: STTClient | None = None, tts: TTSClient | None = None)`
    - `async def handle_inbound(self, message: InboundMessage) -> None`
    - `async def handle_proactive_message(self, message: MuseMessage) -> None`
    - `async def handle_approval_event(self, approval: ApprovalRequest) -> None`
    - `async def handle_auth_error(self, error_detail: str) -> None`
    - `async def send_from_web(self, text: str, *, session_id: str | None = None, attachments: list[Attachment] | None = None) -> MuseReply`
- `src/muse_connect/web/app.py`:
  - `def create_app(context: AppContext) -> FastAPI` (where `AppContext` holds `settings`, `store`, `muse`, `channels`, `router`, `watcher`, `stt`, `tts`).

---

## 3. REST & SSE API Contract (Backend Agent 3 <-> Frontend Agent 4)

### Authentication
- Header: `Authorization: Bearer <ADMIN_TOKEN>` (also accept `?token=<ADMIN_TOKEN>` ONLY for `GET /api/events` SSE and `GET /api/media/{filename}` because browser `EventSource` / `<img>` cannot easily set custom headers).
- If `ADMIN_TOKEN` is empty, backend allows only localhost (`127.0.0.1` / `::1` / `testclient`) and reports `auth_required: false`.
- `GET /healthz` (unauthenticated):
  ```json
  { "ok": true, "version": "0.1.0", "mock_mode": false, "auth_required": true }
  ```
- `POST /api/auth/verify` (body: `{ "token": "..." }`):
  - Returns `200 { "ok": true, "auth_required": true }` or `401 { "detail": "Invalid admin token" }`.

### Endpoints (all require auth unless noted)
1. `GET /api/status`
   ```json
   {
     "version": "0.1.0",
     "mock_mode": true,
     "gateway": {
       "connected": true,
       "authenticated": true,
       "mock_mode": true,
       "vm_id": "vm-mock-01",
       "identity": "demo@muse.ai",
       "last_error": null,
       "cookie_present": true,
       "last_checked_at": "2026-12-08T00:00:00Z"
     },
     "channels": [
       { "channel": "qq", "enabled": true, "connected": false, "detail": "Reverse WS listening on /onebot/v11/ws", "extra": {} },
       { "channel": "telegram", "enabled": false, "connected": false, "detail": "Disabled", "extra": {} }
     ],
     "media": {
       "stt_configured": false,
       "stt_model": "whisper-1",
       "tts_voice": "zh-CN-XiaoxiaoNeural",
       "tts_default_mode": "auto",
       "ffmpeg_available": false
     },
     "push_targets": ["qq", "telegram"],
     "proxy_configured": false,
     "pending_approvals_count": 0,
     "active_bindings_count": 0
   }
   ```
2. `POST /api/cookie`
   - Request: `{ "cookie": "<hatch_sess or cookie header or json>" }`
   - Response `200`: `{ "ok": true, "gateway": { ...GatewayStatus } }`
   - Response `400`/`401`: `{ "detail": "错误信息" }`
3. `GET /api/chats`
   - Response `200`:
     ```json
     {
       "sessions": [
         { "session_id": null, "title": "Main Chat", "is_main": true, "updated_at_ms": 0, "pinned": true, "archived": false }
       ],
       "bindings": [ ...SessionBinding[] ]
     }
     ```
4. `POST /api/chats`
   - Request: `{ "title": "新侧边对话" }`
   - Response `200`: `{ "session": { ...MuseSession } }`
5. `GET /api/chats/messages?session_id=&limit=40` (`session_id` omitted or empty => Main Chat)
   - Response `200`:
     ```json
     {
       "session_id": null,
       "messages": [
         {
           "seq": 1,
           "message_id": "msg-1",
           "session_id": null,
           "role": "assistant",
           "text": "Hello!",
           "attachments": [
             { "kind": "image", "filename": "demo.png", "mime_type": "image/png", "url": "/api/media/demo.png" }
           ],
           "is_commentary": false,
           "created_at": "2026-12-08T00:00:00Z"
         }
       ]
     }
     ```
6. `POST /api/chat/send`
   - Supports JSON `{ "text": "...", "session_id": null }` OR `multipart/form-data` (`text`, `session_id`, `files` upload)!
   - Response `200`:
     ```json
     {
       "reply": {
         "session_id": null,
         "text": "...",
         "messages": [ ...MuseMessage[] ],
         "attachments": [ ...Attachment[] ],
         "commentaries": [],
         "last_seq": 2,
         "timed_out": false
       }
     }
     ```
7. `GET /api/approvals`
   - Response `200`: `{ "approvals": [ ...ApprovalRequest[] ] }`
8. `POST /api/approvals/{approval_id}/decide`
   - Request: `{ "decision": "approve" }` (or `"deny"` or choice ID)
   - Response `200`: `{ "approval": { ...ApprovalRequest } }`
9. `GET /api/activities?limit=100`
   - Response `200`: `{ "activities": [ ...ActivityEvent[] ] }`
10. `GET /api/events?token=<ADMIN_TOKEN>` (Server-Sent Events `text/event-stream`)
    - Emits `event: activity` with JSON `ActivityEvent` payload, plus periodic `event: ping` heartbeats every 15s.
11. `GET /api/media/{filename}` (serves downloaded/generated media files safely inside `settings.media_dir` with path traversal protection).
12. `POST /api/mock/trigger` (only enabled when `mock_mode=true`, convenient for testing WebUI!)
    - Request: `{ "kind": "proactive" | "approval", "title": "...", "text": "..." }`
    - Response `200`: `{ "ok": true }`
13. `WS /onebot/v11/ws` (OneBot v11 Reverse WebSocket endpoint, auth via `ONEBOT_ACCESS_TOKEN`, NOT `ADMIN_TOKEN`).
14. Catch-all SPA serving: serves static files from `src/muse_connect/web/static/` and falls back to `index.html` for frontend client-side routes.
