# MuseConnect

把 [Muse](https://muse.ai/) 接到 QQ、Telegram 和 beUI Web 控制台。一个容器运行消息路由、Web 服务和 Muse 网关，SQLite 保存频道绑定及活动记录。QQ 登录由外部 OneBot v11 实现负责；Telegram 通过 Bot API 长轮询收取消息。

- **日常对话**：管理员私聊默认进入主对话；白名单用户和群组各有独立的侧边对话。群里 `@` 机器人或发送斜杠命令即可触发。
- **多媒体**：在聊天里收发图片和文件，待回复时显示进度；可将语音转成文字，并按会话设置附上语音回复。
- **提醒与审批**：Muse 的主动消息可推送到指定频道的管理员；可在 Web 或机器人中处理人工审批。

## 用 Docker 启动

从项目根目录复制 `.env.example` 为 `.env`（PowerShell 可用 `Copy-Item .env.example .env`）。把 `ADMIN_TOKEN` 改为独立的随机令牌，例如用 `openssl rand -hex 32` 生成。第一次体验可先设 `MUSE_CONNECT_MOCK=true`，保留 QQ 和 Telegram 关闭。

```sh
# Linux 首次部署时创建数据目录（容器使用 UID/GID 10001）。已有目录请先保留数据并检查写权限。
test -d data || sudo install -d -o 10001 -g 10001 -m 0700 data
docker compose up -d --build
docker compose ps
```

Windows 首次部署可用 `New-Item -ItemType Directory data` 创建目录，再运行两条 `docker compose` 命令。镜像用 Node 22 构建前端，用 Python 3.11 运行服务；构建需要支持 Dockerfile 1.19 的 [BuildKit](https://docs.docker.com/reference/dockerfile/#copy---exclude)。

打开 [Web 控制台](http://127.0.0.1:8080/)，输入 `ADMIN_TOKEN`。容器内固定监听 `8080`；宿主机有端口冲突时修改 Compose 的左侧端口，例如 `8081:8080`。Cookie、SQLite 与媒体保存在 `./data`，重建容器后继续使用。

```sh
docker compose logs --tail=80 muse-connect
docker compose exec muse-connect muse-connect doctor
curl http://127.0.0.1:8080/healthz
```

`/healthz` 用来检查 HTTP 服务。Muse Cookie、账户连接和频道在线状态在 Web 控制台的状态面板查看。

## 模拟模式：试一遍完整流程

在模拟模式下，用主对话发送「画一张山景图」查看附件，再新建一个对话检验会话切换。用控制台里的模拟触发功能试主动消息和审批，或发送「创建一个审批」。模拟会话、频道绑定和活动记录随进程重启重置，正式模式的 SQLite 数据独立保留。正式接入时把 `MUSE_CONNECT_MOCK` 改回 `false`，再执行 `docker compose up -d` 载入新配置。

本地开发可用 `uv` 启动后端，前端由 Vite 转发到 `127.0.0.1:8080`：

```sh
uv run muse-connect run --mock --host 127.0.0.1 --port 8080
```

另开终端执行 `cd web`、`npm ci`、`npm run dev`，打开 Vite 打印的地址。若希望 FastAPI 直接提供前端，运行 `npm run build`，再打开 [本地控制台](http://127.0.0.1:8080/)。

## 登录 Muse 与更新 Cookie

1. 在自己的浏览器中登录 [muse.ai](https://muse.ai/)。
2. 在开发者工具中打开 **Application → Storage → Cookies → `https://muse.ai`**，复制 `hatch_sess` 的值。也可粘贴包含该项的整段 Cookie（`hatch_sess=…; other=…`）或 JSON。见 [muse-cli 的登录指南](https://pypi.org/project/muse-cli/#description)。
3. 在 Web 控制台的 Cookie 设置粘贴并保存。网关验证通过后热更新，文件保存到 `data/muse-cli/cookies.txt`。连接状态应显示已认证。

也可在终端交互输入；优先使用无参数形式，避免把 Cookie 写进命令历史：

```sh
docker compose exec muse-connect muse-connect login
docker compose restart muse-connect
docker compose exec muse-connect muse-connect status
```

直接启动 Python 服务时，对应命令为 `uv run muse-connect login`、`uv run muse-connect status`。用 Web 或 CLI 管理 Cookie 时可将 `.env` 的 `MUSE_COOKIE` 留空。Cookie 失效时，重新登录浏览器并在 Web 更新。

## 接入 QQ：NapCatQQ / Lagrange.OneBot

先在外部 [NapCatQQ](https://napneko.pages.dev/use/integration) 或 [Lagrange.OneBot](https://lagrangedev.github.io/Lagrange.Doc/v1/Lagrange.OneBot/Config/) 登录机器人 QQ，再按连接方向配置。

### 反向 WebSocket（推荐）

```dotenv
ONEBOT_ENABLED=true
ONEBOT_MODE=reverse
ONEBOT_ACCESS_TOKEN=替换成独立的随机OneBot令牌
QQ_ADMIN_USERS=123456789
QQ_ALLOWED_USERS=
QQ_ALLOWED_GROUPS=
```

在 NapCat 的 **网络配置 → WebSocket 客户端** 填入 `ws://<MuseConnect 宿主机地址>:8080/onebot/v11/ws` 和相同令牌。Lagrange 使用 `ReverseWebSocket`，设置 `Host`、`Port`、`Suffix: /onebot/v11/ws` 与 `AccessToken`。若网关和协议端运行在不同容器里，用协议端实际可访问的宿主机地址或容器网络地址。

### 正向 WebSocket

在 NapCat 开启 **WebSocket 服务端**，或在 Lagrange 配置 `ForwardWebSocket`。MuseConnect 主动连接该地址：

```dotenv
ONEBOT_ENABLED=true
ONEBOT_MODE=forward
ONEBOT_FORWARD_WS_URL=ws://host.docker.internal:3001
ONEBOT_ACCESS_TOKEN=替换成协议端配置的令牌
```

示例中的 OneBot 服务运行在 Docker 宿主机上，其监听地址须允许容器访问；远程机器或共享容器网络请填对应地址。改完 `.env` 执行 `docker compose up -d`。先确认 Web 状态显示 QQ 在线，再用管理员 QQ 私聊发送 `/help`；群聊还需将群号填入 `QQ_ALLOWED_GROUPS`。如需 QQ 文件上传，请在协议端以相同路径共享媒体目录（默认 `/app/data/media`），供 OneBot 文件接口读取。

## 接入 Telegram

1. 在 Telegram 与 [@BotFather](https://t.me/BotFather) 对话，发送 `/newbot` 创建机器人，将令牌设为 `TELEGRAM_BOT_TOKEN`。参阅 [Telegram 创建机器人指南](https://core.telegram.org/bots/features#creating-a-new-bot)。
2. 设置 `TELEGRAM_ENABLED=true`，将操作者的数字 User ID 填入 `TELEGRAM_ADMIN_USERS`。其他私聊用户加入 `TELEGRAM_ALLOWED_USERS`，群组加入 `TELEGRAM_ALLOWED_GROUPS`，均支持逗号分隔。可从自己的机器人更新中读取 `message.from.id` 和 `message.chat.id`；群组 Chat ID 保留负号。
3. 执行 `docker compose up -d`，打开与机器人的私聊，发送 `/help`。群内优先试 `/help@你的机器人用户名`。长轮询与已有 webhook 需二选一；如果机器人曾接入 webhook，在切换时先按 [Bot API 文档](https://core.telegram.org/bots/api#getting-updates)解除旧 webhook。

Telegram 访问受限时，在[出站代理](#出站代理)中为 Telegram 设置独立代理或使用全局代理。主动消息推送用 `PROACTIVE_PUSH_TARGETS=qq,telegram` 选择频道，接收人为对应频道内的管理员；Web 控制台可查看活动记录。

## 出站代理

如果 Muse 和 Telegram 需要代理、国内 STT 可以直连，在 Web 控制台打开 **网络代理**，填入全局代理，将 Muse 和 Telegram 设为 **跟随全局**、STT 设为 **直连**，保持 **仅走代理** 关闭。也可以为任一服务选择 **独立代理**。OneBot 媒体默认直连。

**仅走代理（严格禁止外部直连）**开启后，外部请求按独立代理或全局代理发送，服务的直连规则会改为使用全局代理。地址缺失、无效或总开关关闭时，请求会在连接前被拦截；代理连不上时，连接失败会直接返回。Loopback 和 `NO_PROXY` 中明确列出的内网地址仍可直连，外网域名和通配符无法放行外部直连。NapCat 本地正向 WebSocket 保持直连；外部正向 WebSocket 采用 OneBot 媒体的代理策略。使用 Docker 服务名提供媒体时，把该名称（如 `napcat`）加入 `NO_PROXY`。

在控制台先做 **连通性探测**，检查 Muse、Telegram 和出口 IP，再保存配置。探测可使用未保存的地址；当前启用仅走代理时，探测也会拦截直连。保存后运行时配置写入 SQLite，Muse 网关和 Telegram 客户端热更新，语音与媒体的新请求立即读取新策略。**恢复环境变量配置**可撤销运行时覆盖；模拟模式的配置随进程重启重置。

首次部署可在 `.env` 中设置 `HTTPS_PROXY=http://host.docker.internal:7890`（容器访问宿主机代理的示例）。全局地址优先使用 `HTTPS_PROXY`，其次 `HTTP_PROXY`；仅填写 `MUSE_PROXY` 时沿用旧版的全局代理行为。`PROXY_ENABLED` 留空会按代理配置自动判断，也可显式设为 `true` 或 `false`；`PROXY_ONLY=true` 从启动起启用严格模式。独立地址分别用 `MUSE_PROXY`、`TELEGRAM_PROXY`、`STT_PROXY`、`TTS_PROXY`、`ONEBOT_MEDIA_PROXY`。全局地址支持 HTTP(S) 和 SOCKS5(H)；Edge TTS 和外部 OneBot 正向 WebSocket 使用 HTTP(S) 代理。全局使用 SOCKS 时，可为这两项配置独立的 HTTP(S) 代理，并选择 `socks5h://` 让 Muse 的域名解析也经由代理。

管理员可在 QQ 或 Telegram 发送 `/proxy` 查看来源和各服务路由，或用 `/proxy only on` / `/proxy only off` 切换严格模式。用命令开启前先配置全局代理。如果 Telegram 本身被拦截，请从 Web 控制台或仍在线的 QQ 调整。`muse-connect doctor` 可检查生效策略和自定义地址格式。界面、命令回复和活动记录均遮盖代理密码；请保管好包含实际配置的 `.env` 和 SQLite 文件。

## 语音转写与语音回复

语音输入使用 OpenAI 兼容的 `/audio/transcriptions` 接口。`STT_API_BASE_URL` 填 API 根地址（通常含 `/v1`），同时设置 `STT_API_KEY`、供应商支持的 `STT_MODEL` 与 `STT_LANGUAGE`（默认 `zh`）。转写结果和文字说明一起发送给 Muse。

TTS 使用 Edge TTS，`TTS_VOICE` 和 `TTS_RATE` 控制音色及语速。会话默认遵循 `TTS_DEFAULT_MODE`：`auto` 发语音回语音，`on` 每次附语音，`off` 仅文字。Telegram 优先使用 Ogg，QQ 使用 MP3；Docker 镜像包含 FFmpeg。语音合成失败时，文字回复照常发送。

## beUI Web 控制台与命令

在控制台中选主对话或侧边对话，发送文字、拖入附件、查看媒体和审批。活动流通过 SSE 在线更新；代理应允许长连接并关闭 `/api/events` 的响应缓冲。

| 命令 | 用途 | 谁可用 |
| --- | --- | --- |
| `/help` | 查看命令、当前会话和语音模式 | 白名单私聊或群聊 |
| `/new [标题]` | 新建侧边对话并绑定当前聊天 | 白名单私聊或群聊 |
| `/voice [auto\|on\|off]` | 查看或更改当前聊天的语音模式 | 白名单私聊或群聊 |
| `/status` | 查看 Muse 网关、在线频道、语音和代理模式 | 管理员 |
| `/proxy`、`/proxy only on`、`/proxy only off` | 查看代理路由或切换仅走代理 | 管理员 |
| `/main` | 回到主对话 | 管理员私聊 |
| `/chats` | 按序号列出会话 | 管理员私聊 |
| `/thread <序号或ID>`、`/open <序号或ID>` | 切换会话，如 `/chats` 后发送 `/thread 2` | 管理员私聊 |
| `/approve <审批ID> <yes\|no\|选项ID>` | 提交审批决定，也接受「同意」「拒绝」 | 管理员 |

## 安全与运维

- 分别设置 `ADMIN_TOKEN`、`ONEBOT_ACCESS_TOKEN`；将账号 Cookie、Bot Token 和 STT 密钥当作密码保管。远程访问建议通过 HTTPS、WSS 或内网；仅本机使用时可把 Compose 端口绑定改为 `127.0.0.1:8080:8080`。
- `ADMIN_TOKEN` 留空时，API 仅允许服务端识别的回环客户端访问。经过 Docker 端口转发或反向代理时，建议显式设置管理令牌。
- 通用 API 使用 Bearer 请求头；SSE 和媒体地址也接受查询参数令牌。代理日志应省略这些请求的查询字符串。保护并定期备份 `./data`，尤其是 Cookie 文件、SQLite 与已保存的附件。
- 使用最小的管理员与群白名单。在群内提及机器人时，回复会发到该群；涉及账户状态或敏感审批时优先使用私聊或受保护的 Web 控制台。
