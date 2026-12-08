<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="MuseConnect — 单容器直连 Meta muse.ai，一站接入 6 大 IM 平台、beUI 控制台与 ACP v1 IDE">
</p>

<p align="center">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-17645b.svg?style=flat-square" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-17645b.svg?style=flat-square" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Docker-Single%20Container-0f4c45.svg?style=flat-square" alt="Docker Single Container">
  <a href="https://beui.dev/"><img src="https://img.shields.io/badge/WebUI-beUI-14534b.svg?style=flat-square" alt="WebUI: beUI"></a>
  <img src="https://img.shields.io/badge/IM-6%20Platforms%20%7C%20ACP%20v1-244a42.svg?style=flat-square" alt="6 IM Platforms and ACP v1">
</p>

<p align="center">
  <a href="#界面一览">界面一览</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#快速启动">快速启动</a> ·
  <a href="#进阶接入与命令">进阶接入</a> ·
  <a href="#致谢与开源协议">协议</a>
</p>

**MuseConnect** 是面向个人自托管的单容器网关：复用 `muse-cli` 加密 **Noise-XX WebSocket** 直连 Meta [`muse.ai`](https://muse.ai/)（无需无头浏览器），一站接入 **QQ（OneBot v11）**、**官方 QQ Bot**、**Telegram**、**飞书 / Lark**、**钉钉**、**Discord**、内置 **[beUI](https://beui.dev/) 热更新控制台**与 **ACP v1 IDE**，支持主动消息转发与严格仅走代理防泄漏。

---

## 界面一览

<p align="center">
  <img src="./assets/readme/console-overview.png" width="100%" alt="MuseConnect beUI 控制台总览：Muse 上游网关、6 大 IM 接入渠道、语音多模态及代理状态">
</p>

| 热更新系统设置（`/settings`） | 关于与检查更新（`/about`） |
| :---: | :---: |
| <img src="./assets/readme/console-settings.png" width="100%" alt="系统设置页：可视化管理 6 大 IM 平台、语音与 ACP 参数，保存即热生效"> | <img src="./assets/readme/console-about.png" width="100%" alt="关于与更新页：运行环境、GitHub Release 一键检查更新与开源致谢"> |

| 主动推送与主动下发（`/push`） | ACP v1 IDE 接入与桥接（`/acp`） |
| :---: | :---: |
| <img src="./assets/readme/console-push.png" width="100%" alt="主动推送页面：6 平台开关、转发范围策略、群聊与话题订阅及主动下发"> | <img src="./assets/readme/console-acp.png" width="100%" alt="ACP 接入页面：一键生成 Zed 与 Codeg 本机或远程 Docker 桥接配置"> |

---

## 核心能力

| 模块 | 机制与亮点 |
| :--- | :--- |
| **免浏览器直连** | `hatch_sess` Cookie + Noise-XX WSS，单容器仅含 Python 3.11 + FFmpeg；控制台在线校验热更新 Cookie，失效自动告警。 |
| **6 大 IM 平台** | **QQ OneBot v11**（NapCat/Lagrange）、**官方 QQ Bot**（OpenAPI v2 WS + Ed25519 Webhook）、**Telegram**（`/sync` 菜单、HTML 安全降级、表情审批、论坛话题）、**飞书 / Lark**（免公网域名长连接 + AES Webhook）、**钉钉**（Stream 长连接）、**Discord**（Gateway v10 + SOCKS5/HTTP 代理）。 |
| **热更新设置与检查更新** | 控制台「系统设置」（`/settings`）持久化到 SQLite，支持 6 平台动态热启停、密钥掩码保护与按区段重置，**无需重启容器**；「关于与更新」（`/about`）内置 GitHub Release 语义版本检查与一键复制升级命令。 |
| **主动推送与信息查询** | 自动监听主对话与已绑定子对话，流式草稿游标保护不漏发；`/push here` 一键订阅任意私聊/群/话题，支持主动下发与 `/info` 多维查询（账号、任务、目标、邮件、连接器、动态、搜索）。 |
| **ACP v1 与仅走代理** | 完整对齐 `museai-acp`（10 个本地沙箱工具、Diff 审批、后台 Shell、MCP 桥接、240k 压缩），支持本机与 `--remote` 远程桥接 Docker；统一 `ProxyManager` 强制 `trust_env=False`，开启 `PROXY_ONLY` 缺代理即拦截绝不直连。 |

<p align="center">
  <img src="./assets/readme/architecture.svg" width="100%" alt="MuseConnect 系统架构图：6 大 IM 与 ACP 入口、单容器动态热配置路由与 ProxyManager 边界、外部上游服务">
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

打开 **`http://127.0.0.1:8080`** 登录控制台：在 **Cookie 凭证** 页粘贴 `muse.ai` 的 `hatch_sess` 验证保存，在 **系统设置**（`/settings`）中直接启用并配置任意 IM 平台（保存后立即热生效，无需重启容器）。

### 本地开发

```bash
uv sync && uv run muse-connect run --mock --host 127.0.0.1 --port 8080
# 前端热重载（可选）：cd web && npm ci && npm run dev
```

---

## 进阶接入与命令

<details>
<summary><b>6 大 IM 平台接入要点（亦可在 Web 控制台 /settings 直接热配置）</b></summary>

- **QQ（OneBot v11）**：NapCatQQ / Lagrange 推荐反向 WS 指向 `ws://<地址>:8080/onebot/v11/ws`（`ONEBOT_ENABLED=true`、`ONEBOT_ACCESS_TOKEN`）。
- **官方 QQ Bot**：填入 `QQ_BOT_APP_ID` 与 `QQ_BOT_CLIENT_SECRET`，支持 `websocket` 或 `webhook`（回调路径 `/webhooks/qq-bot`，自动完成 Ed25519 验签与 `op=13` 校验）。
- **Telegram**：填入 `TELEGRAM_BOT_TOKEN`（长轮询），自动同步分作用域命令菜单，支持表情审批与论坛话题隔离。
- **飞书 / Lark**：填入 `FEISHU_APP_ID` 与 `FEISHU_APP_SECRET`，默认 `long_connection` 免公网域名直连；也支持 `webhook`（`/webhooks/feishu`，支持 AES-256-CBC 解密）与 `FEISHU_DOMAIN=lark`。
- **钉钉**：填入 `DINGTALK_CLIENT_ID` 与 `DINGTALK_CLIENT_SECRET`（及可选 `DINGTALK_ROBOT_CODE`），使用官方 Stream 长连接免公网域名。
- **Discord**：填入 `DISCORD_BOT_TOKEN`，支持 DM/频道 `@`、附件与代理（开启 SOCKS5/HTTP 代理即可稳定直连）。

</details>

<details>
<summary><b>主动推送与主动发送（/push）</b></summary>

在任意已接入 IM 的私聊、群聊或 Telegram/飞书话题发送 **`/push here`** 即可一键订阅 Muse 主动消息；也可在控制台 **主动推送（`/push`）** 页面开关 6 平台渠道、切换 `all_unhandled` / `proactive_only` 或直接主动下发通知。

```dotenv
PROACTIVE_PUSH_ENABLED=true
PROACTIVE_PUSH_TARGETS=qq,telegram,feishu
PROACTIVE_PUSH_ROUTES=qq:group:999888,telegram:group:-100123:topic:42
PROACTIVE_FORWARD_MODE=all_unhandled
```

</details>

<details>
<summary><b>ACP v1 IDE 接入（Zed / Codeg / 远程 Docker 桥接）</b></summary>

```bash
uv run muse-connect print-zed-config --mock                           # 本机模拟测试（正式去掉 --mock）
uv run muse-connect print-zed-config --remote http://127.0.0.1:8080   # 远程桥接 Docker
uv run muse-connect print-codeg-config --remote http://127.0.0.1:8080 # Codeg 分发 JSON
```

在编辑器中粘贴配置（桥接模式将 `ACP_REMOTE_TOKEN` 替换为 `ADMIN_TOKEN`），发 `/status` 验证；控制台 **ACP 接入（`/acp`）** 可在线生成配置并清理远程线程。

</details>

<details>
<summary><b>出站代理（仅走代理）与语音（STT / TTS）</b></summary>

在控制台 **网络代理（`/proxy`）** 与 **系统设置 → 语音与多模态** 可在线配置并热生效：

```dotenv
PROXY_ENABLED=true
PROXY_ONLY=true                                # 缺代理直接拦截，绝不回退直连
HTTPS_PROXY=http://host.docker.internal:7890
NO_PROXY=localhost,127.0.0.1,::1,host.docker.internal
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
| **信息查询** | `/info [session\|files\|muse\|tasks\|goals\|mail\|connectors\|activity\|search 词]` | 会话/文件（通用）与账号/任务/目标/邮件/动态（管理员私聊） |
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

本项目基于 **[MIT License](./LICENSE)** 开源（`Copyright (c) 2026 znc15`）。完整版本历史见 [CHANGELOG.md](./CHANGELOG.md)。
