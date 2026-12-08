<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="MuseConnect — 把 Meta muse.ai 个人智能体接入 QQ、Telegram 与 beUI 控制台的单容器网关">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-17645b.svg?style=flat-square" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-17645b.svg?style=flat-square" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Docker-Single%20Container-0f4c45.svg?style=flat-square" alt="Docker Single Container">
  <a href="https://beui.dev/"><img src="https://img.shields.io/badge/WebUI-beUI-14534b.svg?style=flat-square" alt="WebUI: beUI"></a>
  <a href="https://github.com/nikships/muse-cli"><img src="https://img.shields.io/badge/Upstream-muse--cli%20Noise--XX-244a42.svg?style=flat-square" alt="Upstream: muse-cli"></a>
</p>

<p align="center">
  <a href="#界面一览">界面一览</a> ·
  <a href="#核心机制">核心机制</a> ·
  <a href="#系统架构与代理边界">系统架构</a> ·
  <a href="#快速启动">快速启动</a> ·
  <a href="#接入指南">接入指南</a> ·
  <a href="#主动推送与发送">主动推送</a> ·
  <a href="#acp-v1-ide-接入">ACP v1</a> ·
  <a href="#出站代理与仅走代理">出站代理</a> ·
  <a href="#斜杠命令">斜杠命令</a> ·
  <a href="#开源协议">开源协议</a>
</p>

**MuseConnect** 是一个面向个人自托管的单容器消息网关：底层复用 `muse-cli` 的加密 **Noise-XX WebSocket** 直连 Meta [`muse.ai`](https://muse.ai/) 个人网关，无需在容器里运行重型无头浏览器，即可把你的个人 Muse 无缝接入 **QQ（OneBot v11）**、**Telegram** 与内置 **[beUI](https://beui.dev/) Web 控制台**。

---

## 界面一览

内置控制台基于 **[beUI](https://beui.dev/)** 构建，编译为静态产物直接由同一个单容器托管，支持浅色 / 深色 / 跟随系统主题、Token 鉴权与 SSE 实时事件流。「信息查询」页汇集运行概览、Muse 账号、任务、目标、邮件、连接器与云端动态，也可查询会话文件和搜索消息。

<p align="center">
  <img src="./assets/readme/console-overview.png" width="100%" alt="MuseConnect beUI 控制台总览页：展示 Muse 上游网关、QQ/Telegram 渠道、语音多模态与仅走代理状态">
</p>

| 内置 Web 对话台（主/侧边会话与图文媒体） | 网络代理策略（仅走代理防泄漏与分服务路由） |
| :---: | :---: |
| <img src="./assets/readme/console-chat.png" width="100%" alt="MuseConnect Web 对话台：支持主对话与侧边对话切换、过程提示与生成图片预览下载"> | <img src="./assets/readme/console-proxy.png" width="100%" alt="MuseConnect 网络代理页：支持全局开关、仅走代理禁止直连、分服务独立路由与连通性探测"> |

---

## 核心机制

| 能力模块 | 实际工作方式 |
| :--- | :--- |
| **轻量协议直连** | 基于 `muse-cli`（`hatch_sess` Cookie + Noise-XX WSS），容器无需 Chromium / VNC；Cookie 可在 Web 控制台在线校验并热更新，失效时主动向管理员告警。 |
| **主 / 侧边会话与隔离** | 管理员私聊默认直通 Muse **主对话**（与 `muse.ai` 网页端上下文统一），随时可用 `/new`、`/chats`、`/thread`、`/main` 切换侧边对话；其他白名单用户和群聊自动隔离到独立侧边对话，群内需 `@机器人` 或命令触发。 |
| **流式进度与全能多模态** | 回复过程实时刷新进度（含尾随防抖刷新），纯文本回复完成后快速落地不空等；支持双向图片/文件、OpenAI 兼容语音转写（STT）与内置免费 `edge-tts` 语音回复（`auto` 模式下“发语音才回语音”）。 |
| **主动推送与人工审批** | Muse 主对话的新消息可转发到订阅的 QQ、Telegram 私聊、群聊或论坛话题；已绑定子对话发回原聊天，普通回复去重。人工审批通过 Telegram 内联按钮、QQ `/approve` 或 Web 审批中心处理。 |
| **严格「仅走代理」防泄漏** | 统一 `ProxyManager` 强制 `trust_env=False` 并支持分服务独立代理；开启**仅走代理（`PROXY_ONLY`）**后，除 `NO_PROXY` 本地/内网地址外所有外网请求缺代理即拦截，绝不回退直连暴露本机 IP。 |

---

## 系统架构与代理边界

<p align="center">
  <img src="./assets/readme/architecture.svg" width="100%" alt="MuseConnect 系统架构图：客户端入口（QQ、Telegram、beUI 控制台）、MuseConnect 单容器核心与代理防泄漏边界、外部上游服务">
</p>

- **单容器自包含**：多阶段 `Dockerfile` 在构建阶段用 Node 22 编译 `web/` 静态资源，运行阶段仅保留 `python:3.11-slim` + `ffmpeg`，数据全部落在挂载卷 `./data`（SQLite 状态、加密 Cookie 与媒体缓存）。
- **本地与外网解耦**：外部 NapCatQQ / Lagrange 等本地协议端走 `NO_PROXY` 直连不受代理影响；所有外网出站（`muse.ai`、Telegram API、STT、Edge TTS、外网 QQ 媒体）统一经由 `ProxyManager` 管控并支持 Web 热切换。

---

## 快速启动

### 方式一：Docker 单容器部署（推荐）

```bash
git clone https://github.com/znc15/MuseConnect.git
cd MuseConnect
cp .env.example .env   # PowerShell: Copy-Item .env.example .env
```

编辑 `.env`，至少将 `ADMIN_TOKEN` 改为强随机令牌（例如 `openssl rand -hex 32`）。首次体验可以先设 `MUSE_CONNECT_MOCK=true` 跑通全流程：

```bash
# Linux 首次部署建议提前建立数据目录（容器内非 root 用户 UID/GID 为 10001）
test -d data || sudo install -d -o 10001 -g 10001 -m 0700 data

docker compose up -d --build
docker compose ps
```

Windows 宿主机直接执行 `New-Item -ItemType Directory -Force data` 后运行 `docker compose up -d --build`。

启动后打开 **`http://127.0.0.1:8080`**，输入 `ADMIN_TOKEN` 登录控制台：
- **模拟模式体验**：在「对话台」发一句「画一张山景图」测试图片回传，或在「总览」底部点击「触发模拟主动推送 / 模拟人工审批」；正式使用时将 `.env` 中的 `MUSE_CONNECT_MOCK` 改为 `false` 并执行 `docker compose up -d`。
- **健康检查与自检**：

```bash
curl http://127.0.0.1:8080/healthz
docker compose exec muse-connect muse-connect doctor
docker compose logs --tail=80 muse-connect
```

### 方式二：本地 Python + Vite 开发运行

```bash
# 后端（模拟模式，无需真实账号）
uv sync
uv run muse-connect run --mock --host 127.0.0.1 --port 8080

# 前端（另开终端，Vite 自动将 /api、/healthz、/onebot 代理到 127.0.0.1:8080）
cd web && npm ci && npm run dev
```

需要由 FastAPI 直接托管前端静态包时，在 `web/` 目录执行 `npm run build` 即可输出到 `src/muse_connect/web/static/`。

---

## 接入指南

### 1. 登录 `muse.ai` 与更新 Cookie

1. 在浏览器登录 [muse.ai](https://muse.ai/)，按 `F12` 打开开发者工具 → **Application → Cookies → `https://muse.ai`**。
2. 复制 **`hatch_sess`** 的值（也支持整段 `Cookie` 字符串、`{"cookies": {...}}` JSON 或 Netscape `cookies.txt`）。
3. 打开 Web 控制台的 **Cookie 凭证** 页粘贴并点击「验证并保存」。校验通过后，Cookie 热生效、写入 `data/muse-cli/cookies.txt`（权限 `0600`），消息监听立即恢复轮询。

也可以在服务器终端交互输入（不回显，避免写入命令历史）：

```bash
docker compose exec -it muse-connect muse-connect login
docker compose exec muse-connect muse-connect status
```

<details>
<summary><b>2. 接入 QQ（外部 NapCatQQ / Lagrange.OneBot）</b></summary>

先在外部 [NapCatQQ](https://napneko.pages.dev/use/integration) 或 [Lagrange.OneBot](https://lagrangedev.github.io/Lagrange.Doc/v1/Lagrange.OneBot/Config/) 登录机器人 QQ，然后二选一配置连接方向：

**反向 WebSocket（推荐）**——MuseConnect 在 `/onebot/v11/ws` 监听，由 NapCat / Lagrange 主动连入：

```dotenv
ONEBOT_ENABLED=true
ONEBOT_MODE=reverse
ONEBOT_ACCESS_TOKEN=替换成独立的随机OneBot令牌
QQ_ADMIN_USERS=123456789
QQ_ALLOWED_USERS=
QQ_ALLOWED_GROUPS=
```

在 NapCat **网络配置 → WebSocket 客户端** 填入 `ws://<MuseConnect 地址>:8080/onebot/v11/ws` 与相同 Token；Lagrange 在 `ReverseWebSocket` 中填写对应 `Host`、`Port`、`Suffix: /onebot/v11/ws` 和 `AccessToken`。

**正向 WebSocket**——MuseConnect 主动连向外部协议端：

```dotenv
ONEBOT_ENABLED=true
ONEBOT_MODE=forward
ONEBOT_FORWARD_WS_URL=ws://host.docker.internal:3001
ONEBOT_ACCESS_TOKEN=替换成协议端配置的令牌
```

修改 `.env` 后执行 `docker compose up -d`。如需通过 OneBot 接口发送文件，请让协议端可访问同一媒体目录（默认 `/app/data/media`）。

</details>

<details>
<summary><b>3. 接入 Telegram（官方 Bot API 长轮询）</b></summary>

1. 在 Telegram 找 [@BotFather](https://t.me/BotFather) 发送 `/newbot` 创建机器人，获取 Bot Token。
2. 在 `.env` 中配置并启动：

```dotenv
TELEGRAM_ENABLED=true
TELEGRAM_BOT_TOKEN=123456789:ABCDEF...
TELEGRAM_ADMIN_USERS=你的数字UserID
TELEGRAM_ALLOWED_USERS=
TELEGRAM_ALLOWED_GROUPS=
```

3. 执行 `docker compose up -d`，私聊机器人发送 `/help` 验证（群聊请确保群 Chat ID 保留负号并填进 `TELEGRAM_ALLOWED_GROUPS`，触发时 `@机器人` 或用 `/help@机器人名`）。若该 Bot 曾配置过 Webhook，切换长轮询前请先取消旧 Webhook。

**Telegram 原生交互**

- **命令菜单**：启动时为默认用户、群聊和管理员私聊同步相应的菜单。管理员可用 `/sync` 立即更新；`TELEGRAM_SYNC_COMMANDS=false` 可关闭启动时同步。
- **表情与审批**：机器人用表情标记收到和处理结果。管理员可在审批消息上用 👍 同意、👎 拒绝，也可点击内联按钮。表情相关开关为 `TELEGRAM_REACTIONS_ENABLED` 与 `TELEGRAM_REACTION_APPROVALS`。
- **论坛话题与按钮**：同一群里的不同话题分别绑定 Muse 会话，回复回到发起话题。消息默认使用 Telegram HTML 排版；`/chats` 的会话切换、语音模式和审批可通过内联按钮操作。

</details>

<details>
<summary><b>4. 语音转写（STT）与语音回复（Edge TTS）</b></summary>

- **语音输入（STT）**：兼容任意 OpenAI `/audio/transcriptions` 接口（如 Groq、硅基流动、OpenAI Whisper）：
  ```dotenv
  STT_API_BASE_URL=https://api.openai.com/v1
  STT_API_KEY=你的STT密钥
  STT_MODEL=whisper-1
  STT_LANGUAGE=zh
  ```
- **语音回复（TTS）**：内置免费 `edge-tts`，无需额外 API Key。`TTS_DEFAULT_MODE` 支持 `auto`（默认：你发语音才回语音）、`on`（每次附带语音）与 `off`（纯文字）。Docker 镜像已内置 `ffmpeg`，Telegram 自动转码为原生 Ogg/Opus 语音条，QQ 发送 MP3。

</details>

---

## 主动推送与发送

想把 Muse 提醒发到某个群或 Telegram 论坛话题？机器人接入后，由管理员在目标聊天发送 `/push here [标签]`，再发 `/push status` 查看订阅及可达目标数。发送 `/push test [内容]` 会向当前可达的推送目标发送一条测试消息。

在 Web 控制台打开 **主动推送**（`/push`），可以管理订阅、查看频道诊断、立即检查 Muse 消息，也可向已配置的目标或临时指定的聊天发送文字。保存后设置写入 SQLite 并即时生效，覆盖下方的启动默认值；手动发送在自动转发关闭时仍可使用。

- **主对话**：先匹配启用的订阅，再合并管理员私聊；同一聊天或话题只发送一次。某个频道没有订阅或管理员目标时，默认先用该频道的允许用户，再使用已有的聊天绑定。可以在控制台关闭管理员或回退目标。
- **子对话**：开启监听后，已绑定子对话的新消息发送到原聊天或话题。经 MuseConnect 已交付的回复会去重。
- **转发模式**：`all_unhandled` 转发尚未处理的助手消息，包含引用回复；`proactive_only` 仅转发无引用的主动消息。

初次部署可在 `.env` 预置推送：

```dotenv
PROACTIVE_PUSH_ENABLED=true
PROACTIVE_PUSH_TARGETS=qq,telegram
PROACTIVE_PUSH_ROUTES=qq:group:999888,telegram:group:-100123:topic:42
PROACTIVE_FORWARD_MODE=all_unhandled
PROACTIVE_WATCH_BOUND_SESSIONS=true
PROACTIVE_INCLUDE_SOURCE_PREFIX=false
```

路由以逗号分隔，形如 `频道:private:用户ID` 或 `频道:group:群ID`。Telegram 群 ID 保留负号，论坛话题追加 `:topic:话题ID`。打开 `PROACTIVE_INCLUDE_SOURCE_PREFIX` 可在自动转发的文字前显示 Muse 来源。

---

## ACP v1 IDE 接入

从项目仓库运行 `uv sync` 后，先用模拟网关接通编辑器。在 [Zed 的自定义智能体配置](https://zed.dev/docs/ai/external-agents#custom-agents) 中合并 `agent_servers`；在 [Codeg 的自定义智能体](https://docs.codeg.app/guide/custom-agents#add-one-by-hand) 中粘贴分发 JSON，使用当前仓库的本地路径安装。

```bash
uv run muse-connect print-zed-config --mock
uv run muse-connect print-codeg-config --mock
```

在编辑器打开工作区，选择 **MuseConnect ACP**（配置 ID 为 `muse-connect`）并发送 `/status`。从 `uv run` 生成的 Zed 配置会指向当前环境的可执行文件。其他 ACP v1 客户端可配置命令 `muse-connect acp`，由编辑器通过 stdio 启动。

- **本机直连**：执行 `uv run muse-connect login` 保存 Cookie，再生成不带 `--mock` 的配置。
- **连接 Docker**：在 IDE 所在机器运行 `uv run muse-connect print-zed-config --remote http://127.0.0.1:8080`（Codeg 用 `print-codeg-config`），把 `ACP_REMOTE_TOKEN` 占位符换为服务端 `ADMIN_TOKEN`。手动启动可用 `muse-connect acp --remote URL` 并设置 `ACP_REMOTE_TOKEN`；跨主机连接请使用 HTTPS。工作区、shell 和编辑器提供的 MCP 服务仍由 IDE 侧进程访问，Docker 转发 Muse 消息。
- **会话模式**：默认 `local_coding`，本地读写、计划和审批显示在编辑器中。用 `/mode cloud_muse` 切换到 Muse 云端对话。默认 `ask` 审批；可用 `--approval read_only` 或 `--approval auto` 调整。会话默认保存，可用 `/sessions` 查看，或用 `/compact` 带着摘要换到新线程。
- **查看和清理**：控制台 **ACP**（`/acp`）显示桥接状态和远程线程；本地用 `muse-connect acp-cleanup --dry-run` 先查看清理范围。默认清理空闲至少 10 分钟、且未被已保存会话引用的线程；`--all` 包括已保存会话关联的线程。

---

## 出站代理与仅走代理

在 Web 控制台进入 **网络代理**（`/proxy`）即可在线管理全部出站策略，保存后持久化至 SQLite 并热重载 Muse 网关与 Telegram 客户端，**无需重启容器**：

- **仅走代理（严格禁止直连）**：开启后，所有外部请求（Muse、Telegram、STT、TTS、外网 QQ 媒体）均强制经由代理发出，单服务的「直连」规则也会被接管为全局代理；代理缺失、关闭或不可达时直接报错拦截，绝不回退直连。
- **本地豁免（`NO_PROXY`）**：默认豁免 `localhost,127.0.0.1,::1,host.docker.internal`，保障本地 NapCat 协议端和容器内部通讯不受影响（若用 Docker 服务名提供媒体，可将服务名如 `napcat` 加入 `NO_PROXY`）。
- **分服务路由与先测后存**：非严格模式下可自由组合（例如 Muse/Telegram 走代理，国内 STT 直连）；点击「测试当前配置连通性」可在保存前实时探测 `muse.ai`、`api.telegram.org` 与出口 IP 及延迟。
- **鉴权脱敏**：支持 `http://`、`https://`、`socks5://`、`socks5h://` 及带账密代理；界面、日志与命令回复均自动遮盖密码为 `***`，提交未改动的掩码地址会自动保留原密码。

<details>
<summary><b>环境变量方式预置代理（首次启动即生效）</b></summary>

```dotenv
PROXY_ENABLED=true
PROXY_ONLY=true
HTTPS_PROXY=http://host.docker.internal:7890
NO_PROXY=localhost,127.0.0.1,::1,host.docker.internal

# 可选：为单个服务设置独立代理（Edge TTS 与外部 OneBot 正向 WS 需 HTTP/HTTPS 代理）
MUSE_PROXY=
TELEGRAM_PROXY=
STT_PROXY=
TTS_PROXY=
ONEBOT_MEDIA_PROXY=
```

</details>

---

## 斜杠命令

| 命令 | 作用 | 权限范围 |
| :--- | :--- | :--- |
| `/help` | 查看命令帮助、当前绑定会话与语音模式 | 白名单私聊 / 群聊 |
| `/new [标题]` | 新建并切换到一个独立侧边对话 | 白名单私聊 / 群聊 |
| `/voice [auto\|on\|off]` | 查看或切换当前聊天的语音回复策略 | 白名单私聊 / 群聊 |
| `/status` | 查看 Muse 网关认证、在线渠道、语音与代理模式 | 管理员 |
| `/info` | 查看当前会话与语音模式；管理员私聊另显示运行与账号概览 | 白名单私聊 / 群聊 |
| `/info session`（`会话`）、`/info files`（`文件`） | 查看当前绑定详情或该会话的最近文件 | 白名单私聊 / 群聊 |
| `/info muse`（`账号`） | 查看 Muse 身份、VM、会话数、未读、待审批与音色 | 管理员私聊 |
| `/info tasks`（`任务`）、`/info goals`（`目标`） | 查看计划任务与目标 | 管理员私聊 |
| `/info mail`（`邮件`）、`/info activity`（`动态`） | 查看 Muse Mail 或云端动态 | 管理员私聊 |
| `/info connectors [all]`（`连接器`） | 查看已连接的集成；加 `all` 查看全部 | 管理员私聊 |
| `/info search <关键词>`（`搜索`） | 搜索 Muse 消息 | 管理员私聊 |
| `/proxy` / `/proxy only on\|off` | 查看各服务代理路由，或远程切换「仅走代理」模式 | 管理员 |
| `/push [status]` | 查看推送开关、模式、可达目标数和当前订阅 | 管理员私聊 / 群聊 / 话题 |
| `/push on` / `/push off` | 开启或关闭自动转发 | 管理员私聊 / 群聊 / 话题 |
| `/push here [标签]` / `/push unbind` | 添加或移除当前聊天或话题的订阅 | 管理员私聊 / 群聊 / 话题 |
| `/push mode all\|proactive` | 切换为全部未处理消息或仅主动消息 | 管理员私聊 / 群聊 / 话题 |
| `/push test [内容]` | 向当前可达目标发送测试消息并返回发送计数 | 管理员私聊 / 群聊 / 话题 |
| `/main` | 切回 Muse 主对话 | 管理员私聊 |
| `/chats` | 列出最近的 Muse 会话及序号 | 管理员私聊 |
| `/thread <序号或ID>`（别名 `/open`） | 切换到指定侧边对话 | 管理员私聊 |
| `/approve <审批ID> <yes\|no\|选项ID>` | 提交 Muse 人工审批决定（亦支持 `同意` / `拒绝`） | 管理员 |

---

## 安全与边界说明

> [!WARNING]
> **非官方客户端声明**：MuseConnect 经由 [`muse-cli`](https://github.com/nikships/muse-cli) 访问 `muse.ai` 的非官方网关协议，与 Meta / `muse.ai` 无任何官方关联，上游协议变更可能导致功能失效。请仅用于**个人交互式自托管**，勿用于批量抓取、多人共享转售或生产级关键业务。

- **令牌与凭据保护**：`ADMIN_TOKEN` 与 `ONEBOT_ACCESS_TOKEN` 请分别使用高强度随机字符串；如仅本机访问，可将 `docker-compose.yml` 端口改为 `127.0.0.1:8080:8080`。经过反向代理公网暴露时务必启用 HTTPS/WSS，关闭 `/api/events` 的响应缓冲，并在代理访问日志中剔除查询字符串（SSE 与媒体路由使用 `?token=`）。
- **最小白名单原则**：谨慎配置 `QQ_ADMIN_USERS`、`TELEGRAM_ADMIN_USERS` 与群白名单；敏感审批与账户操作建议只在管理员私聊或受保护的 Web 控制台执行，并定期备份 `./data`。

---

## 致谢与开源协议

### 致谢与第三方声明

- [nikships/muse-cli](https://github.com/nikships/muse-cli) — 提供 `muse.ai` Noise-XX WebSocket 协议传输层。
- [ana52070/museai-acp](https://github.com/ana52070/museai-acp) — 协议直连免无头浏览器的架构参考。
- [beUI (`beui.dev`)](https://beui.dev/)、[shadcn/ui](https://ui.shadcn.com/) 与 Manrope 字体 — 控制台组件与排版基础；具体引入清单与第三方许可文本见 [web/THIRD_PARTY.md](./web/THIRD_PARTY.md) 与 [web/public/licenses/](./web/public/licenses/)。
- [LinuxDO](https://linux.do) 感谢Linuxdo提供宣传平台

### 开源协议

本项目基于 **[MIT License](./LICENSE)** 开源（`Copyright (c) 2026 znc15`）。`muse.ai`、Meta、QQ、Telegram 等名称及商标归各自所有者所有。
