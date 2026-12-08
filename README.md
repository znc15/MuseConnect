<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="MuseConnect — 单容器直连 Meta muse.ai，桥接 QQ、Telegram、beUI 控制台与 ACP v1 IDE">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-17645b.svg?style=flat-square" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-17645b.svg?style=flat-square" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Docker-Single%20Container-0f4c45.svg?style=flat-square" alt="Docker Single Container">
  <a href="https://beui.dev/"><img src="https://img.shields.io/badge/WebUI-beUI-14534b.svg?style=flat-square" alt="WebUI: beUI"></a>
  <img src="https://img.shields.io/badge/Protocol-ACP%20v1%20%7C%20Noise--XX-244a42.svg?style=flat-square" alt="ACP v1 and Noise-XX">
</p>

<p align="center">
  <a href="#界面一览">界面一览</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#快速启动">快速启动</a> ·
  <a href="#进阶接入与命令">进阶接入</a> ·
  <a href="#致谢与开源协议">协议</a>
</p>

**MuseConnect** 是面向个人自托管的单容器网关：复用 `muse-cli` 加密 **Noise-XX WebSocket** 直连 Meta [`muse.ai`](https://muse.ai/)（无需无头浏览器），一站接入 **QQ（OneBot v11）**、**Telegram**、内置 **[beUI](https://beui.dev/) 控制台**与 **ACP v1 IDE**，并支持主动消息转发与严格仅走代理防泄漏。

---

## 界面一览

<p align="center">
  <img src="./assets/readme/console-overview.png" width="100%" alt="MuseConnect beUI 控制台总览：上游网关、QQ 与 Telegram 状态、语音多模态及代理概览">
</p>

| 主动推送与主动下发（`/push`） | ACP v1 IDE 接入与桥接（`/acp`） |
| :---: | :---: |
| <img src="./assets/readme/console-push.png" width="100%" alt="主动推送页面：IM 渠道开关、转发范围策略、群聊与话题订阅及主动下发"> | <img src="./assets/readme/console-acp.png" width="100%" alt="ACP 接入页面：一键生成 Zed 与 Codeg 本机或远程 Docker 桥接配置"> |

| Web 对话台（主/侧边会话与图文媒体） | 网络代理（仅走代理与分服务路由） |
| :---: | :---: |
| <img src="./assets/readme/console-chat.png" width="100%" alt="Web 对话台：主对话与侧边会话切换、流式进度与媒体预览下载"> | <img src="./assets/readme/console-proxy.png" width="100%" alt="网络代理页：严格仅走代理防泄漏、分服务路由与连通性探测"> |

---

## 核心能力

| 模块 | 机制与亮点 |
| :--- | :--- |
| **免浏览器直连** | `hatch_sess` Cookie + Noise-XX WSS，单容器仅含 Python 3.11 + FFmpeg；控制台在线校验热更新 Cookie，失效自动告警。 |
| **QQ & Telegram 原生** | 管理员私聊直通主对话，白名单与群聊自动隔离侧边对话；Telegram 支持 `/sync` 分作用域菜单、HTML 安全降级、表情反馈与表情审批、贴纸/视频、引用上下文与论坛话题隔离。 |
| **主动推送与信息查询** | 自动监听主对话与已绑定子对话，将 Muse 主动提醒、定时任务与延迟回复转发至已开启 IM（私聊/群/话题）；支持 `/push here` 订阅、主动下发与 `/info` 多维查询（账号、任务、目标、邮件、连接器、动态、搜索）。 |
| **ACP v1 IDE 接入** | 完整对齐 `museai-acp`：10 个本地沙箱工具、Unified Diff 审批、后台 Shell、MCP 客户端（stdio/HTTP/SSE）与 240k 自动压缩；支持本机直连及 `--remote` 远程桥接 Docker。 |
| **仅走代理 & 多模态** | `ProxyManager` 强制 `trust_env=False`，开启 `PROXY_ONLY` 后缺代理即拦截绝不直连；支持双向图文、OpenAI 兼容 STT 与内置免费 `edge-tts`（默认发语音才回语音）。 |

<p align="center">
  <img src="./assets/readme/architecture.svg" width="100%" alt="MuseConnect 系统架构图：四类接入端、单容器核心路由与 ProxyManager 边界、外部上游服务">
</p>

---

## 快速启动

### Docker 单容器（推荐）

```bash
git clone https://github.com/znc15/MuseConnect.git && cd MuseConnect
cp .env.example .env                     # 修改 ADMIN_TOKEN；体验可先设 MUSE_CONNECT_MOCK=true
mkdir -p data && docker compose up -d --build
```

> Linux 若遇卷权限问题，先执行 `sudo install -d -o 10001 -g 10001 -m 0700 data`。

打开 **`http://127.0.0.1:8080`** 登录控制台：在 **Cookie 凭证** 页粘贴 `muse.ai` 的 `hatch_sess` 验证保存（或执行 `docker compose exec -it muse-connect muse-connect login`）即可生效。

### 本地开发

```bash
uv sync && uv run muse-connect run --mock --host 127.0.0.1 --port 8080
# 前端热重载（可选）：cd web && npm ci && npm run dev
```

---

## 进阶接入与命令

<details>
<summary><b>QQ（OneBot v11）与 Telegram 接入</b></summary>

- **QQ（NapCatQQ / Lagrange）**：推荐使用反向 WS（指向 `ws://<地址>:8080/onebot/v11/ws`），正向 WS 设 `ONEBOT_MODE=forward` 与 `ONEBOT_FORWARD_WS_URL`。
  ```dotenv
  ONEBOT_ENABLED=true
  ONEBOT_MODE=reverse
  ONEBOT_ACCESS_TOKEN=随机OneBot令牌
  QQ_ADMIN_USERS=123456789
  ```
- **Telegram（Bot API 长轮询）**：从 [@BotFather](https://t.me/BotFather) 获取 Token 后填入 `.env`；启动自动同步命令菜单，支持 `TELEGRAM_REACTIONS_ENABLED` / `TELEGRAM_REACTION_APPROVALS` 与论坛话题隔离。
  ```dotenv
  TELEGRAM_ENABLED=true
  TELEGRAM_BOT_TOKEN=123456789:ABCDEF...
  TELEGRAM_ADMIN_USERS=你的数字UserID
  ```

</details>

<details>
<summary><b>主动推送与主动发送（/push）</b></summary>

- 在任意私聊、QQ 群、Telegram 群或论坛话题发送 **`/push here`** 即可一键订阅 Muse 主动消息；也可在控制台 **主动推送（`/push`）** 页面开关渠道、管理目标、切换 `all_unhandled`（含延迟与网页回复）/ `proactive_only`，或直接向已开启 IM 主动下发通知。
  ```dotenv
  PROACTIVE_PUSH_ENABLED=true
  PROACTIVE_PUSH_TARGETS=qq,telegram
  PROACTIVE_PUSH_ROUTES=qq:group:999888,telegram:group:-100123:topic:42
  PROACTIVE_FORWARD_MODE=all_unhandled
  PROACTIVE_WATCH_BOUND_SESSIONS=true
  ```

</details>

<details>
<summary><b>ACP v1 IDE 接入（Zed / Codeg / 远程 Docker 桥接）</b></summary>

```bash
uv run muse-connect print-zed-config --mock                     # 本机模拟测试（正式去掉 --mock）
uv run muse-connect print-zed-config --remote http://127.0.0.1:8080   # 远程桥接 Docker
uv run muse-connect print-codeg-config --remote http://127.0.0.1:8080 # Codeg 分发 JSON
```

在编辑器中粘贴生成的配置（桥接模式将 `ACP_REMOTE_TOKEN` 替换为 `ADMIN_TOKEN`），发 `/status` 验证。默认 `local_coding` 本地沙箱模式，可用 `/mode cloud_muse`、`/compact`、`/sessions` 管理会话，或在控制台 **ACP 接入（`/acp`）** 查看与清理远程线程。

</details>

<details>
<summary><b>出站代理（仅走代理）与语音（STT / TTS）</b></summary>

在控制台 **网络代理（`/proxy`）** 可先测后存并热更新（免重启），或在 `.env` 预置：

```dotenv
PROXY_ENABLED=true
PROXY_ONLY=true                                # 缺代理直接拦截，绝不回退直连
HTTPS_PROXY=http://host.docker.internal:7890
NO_PROXY=localhost,127.0.0.1,::1,host.docker.internal

# 语音输入（OpenAI 兼容）与免费 Edge TTS（auto=发语音才回语音）
STT_API_BASE_URL=https://api.openai.com/v1
STT_API_KEY=你的STT密钥
TTS_DEFAULT_MODE=auto
```

</details>

<details>
<summary><b>IM 斜杠命令速查</b></summary>

| 分类 | 命令 | 说明 |
| :--- | :--- | :--- |
| **会话** | `/help` · `/new [标题]` · `/voice [auto\|on\|off]` | 帮助、新建独立侧边对话、切换语音回复策略 |
| **切换（管理员私聊）** | `/main` · `/chats` · `/thread <序号或ID>` | 主对话与历史侧边对话切换（Telegram 带快捷按钮） |
| **信息查询** | `/info [session\|files\|muse\|tasks\|goals\|mail\|connectors\|activity\|search 词]` | 查询会话/文件（通用）与账号/任务/目标/邮件/动态（管理员私聊） |
| **主动推送（管理员）** | `/push [status\|on\|off\|here\|unbind\|mode all\|proactive\|test]` | 查看/启停转发、订阅当前聊天或话题、发送测试推送 |
| **运维与审批（管理员）** | `/status` · `/proxy [only on\|off]` · `/sync` · `/approve <ID> <yes\|no>` | 运行状态、远程代理切换、同步 Telegram 菜单、人工审批 |

</details>

---

## 安全提示

> [!WARNING]
> **非官方客户端**：MuseConnect 通过 [`muse-cli`](https://github.com/nikships/muse-cli) 访问 `muse.ai` 非官方协议，仅限**个人自托管**，勿用于批量抓取或转售。暴露公网时务必使用高强度 `ADMIN_TOKEN` 与 HTTPS/WSS，并关闭 `/api/events` 反代缓冲。

## 致谢与开源协议

- [nikships/muse-cli](https://github.com/nikships/muse-cli)（Noise-XX 协议层） · [ana52070/museai-acp](https://github.com/ana52070/museai-acp)（ACP 架构参考） · [beUI](https://beui.dev/) & [shadcn/ui](https://ui.shadcn.com/)（见 [THIRD_PARTY.md](./web/THIRD_PARTY.md)）
- [LinuxDO](https://linux.do) 感谢Linuxdo提供宣传平台

本项目基于 **[MIT License](./LICENSE)** 开源（`Copyright (c) 2026 znc15`）。
