# Changelog

本文件记录 **MuseConnect** 的重要版本变更，格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 并遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

---

## [0.4.0] - 2026-12-08

**MuseConnect 首个正式里程碑版本**：基于 `muse-cli`（Noise-XX WebSocket）单容器免无头浏览器直连 Meta `muse.ai`，一站打通 **QQ（OneBot v11）**、**Telegram 原生**、**beUI 控制台** 与 **ACP v1 IDE**，并内置主动推送转发、信息查询中心与严格仅走代理防泄漏能力。

### 新增功能（Added）

#### 核心桥接与多模态
- **单容器直连架构**：底层复用 `muse-cli` Noise-XX WSS，Docker 多阶段构建（Node 22 编译前端 + `python:3.11-slim` + `ffmpeg`），数据持久化至 `./data`。
- **多通道与会话隔离**：支持 QQ（OneBot v11 正/反向 WebSocket，适配 NapCatQQ / Lagrange）与 Telegram Bot API 长轮询；管理员私聊直通 Muse 主对话，其余白名单用户与群聊自动隔离至独立侧边对话。
- **全能多模态**：支持双向图片与文件传输、OpenAI 兼容语音转写（STT）、内置免费 `edge-tts` 人声合成（`auto` 模式下“发语音才回语音”，Telegram 自动转码为 Ogg/Opus 原生语音条）。
- **内置 beUI Web 控制台**：提供浅色 / 深色 / 跟随系统主题、Token 鉴权、SSE 实时日志、Cookie 在线校验热更新、在线 Web 对话台、人工审批中心及完整的 `--mock` 模拟调试模式。

#### 主动推送转发与主动发送
- **防漏发上游监听**：新增 `poll_session_events()`，引入流式草稿安全游标保护（绝不越过未写完草稿），默认采用 `all_unhandled` 模式转发主对话与已绑定子对话中的所有未处理 Muse 助手消息（含主动提醒、定时任务、延迟回复及网页/App 端回复），并对经 MuseConnect 交付的正常回复自动去重。
- **零阻力目标解析与热配置**：SQLite 持久化推送策略，支持自由开关 QQ / Telegram、订阅任意私聊 / 群聊 / Telegram 论坛话题、无管理员时自动回退白名单或近期活跃聊天；Cookie 更新后即时唤醒监听。
- **IM `/push` 命令与 `/push` 控制台页**：支持 `/push here` 在任意私聊、群聊或话题内一键订阅，支持 `/push on|off|mode|test` 与 `GET/PUT /api/push/config`、`POST /api/push/send`（主动下发通知并回报逐目标结果）、`POST /api/push/poll-now`。

#### ACP v1 IDE 接入（对齐 `museai-acp`）
- **本地编码沙箱与 MCP 桥接**：完整实现 `local_coding` 模式下的 10 个本地沙箱工具（`list_files` / `read_file` / `search_files` / `glob_files` / `write_file` 写前必读 / `edit_file` 原子多编辑与 Unified Diff 预览 / `run_shell` / `shell_output` / `kill_shell` / `web_fetch` SSRF 防护并兼容 `198.18.0.0/15` TUN）、3 级审批策略（全局包安装强制确认）、流式 `<muse_tool>` 状态机解析、后台 Shell 进程树终止，以及 `mcp`（stdio / Streamable HTTP / SSE）客户端桥接。
- **记忆、压缩与双通道传输**：支持 `AGENTS.md`/`CLAUDE.md`/`MUSE.md` 与 `@file` 上下文、240k 字符自动压缩交接、原子 JSON 会话持久化与预热池；同时支持本机直连（`muse-connect acp`）与远程 Docker 桥接（`--remote` + `/api/acp/*`），附 `print-zed-config` / `print-codeg-config` / `acp-cleanup` CLI 与控制台「ACP 接入」（`/acp`）页。

#### 完整 Telegram 原生能力
- **分作用域命令同步**：启动自动（及 `/sync` / 控制台按钮）同步默认用户、群聊与管理员私聊的差异化命令菜单并开启原生菜单按钮。
- **表情反馈与表情审批**：自动以 `👀` → `👍` / `😢` 标记处理状态；支持接收 `message_reaction` 更新，管理员在审批卡片上点 `👍` / `👎` 或点击内联按钮即可完成审批并自动刷新卡片防重复点击。
- **排版、富媒体与话题**：支持 Markdown → Telegram HTML 安全转换（实体解析异常自动降级纯文本）、贴纸/GIF/视频入站、引用回复上下文注入、Forum Topics 话题独立会话绑定、持续 4 秒 `typing` 心跳，以及 `/chats` / `/info` / `/voice` 交互按钮。

#### 信息查询中心（`/info`）与严格代理管控
- **多维信息查询**：新增 `/info` 系列命令（`session`、`files`、`muse`、`tasks`、`goals`、`mail`、`connectors`、`activity`、`search`）与严格 RBAC 权限分级，配套 `/api/info/*` 接口与控制台「信息查询」（`/info`）页。
- **统一 ProxyManager 与仅走代理模式**：强制 `trust_env=False`，支持分服务独立代理、`NO_PROXY` 本地豁免、先测后存连通性探测与密码脱敏；开启 `PROXY_ONLY` 后外网请求缺代理即拦截，绝不回退直连暴露本机 IP。

### 修复（Fixed）
- 修复纯文本流式回复偶发卡顿等待 15 秒才落地的延迟问题（引入 1.5s 纯文本静默收口与 0.8s 尾随防抖刷新，仅在包含媒体事件时等待媒体静默窗口）。
- 修复部分账号未开通 Sentinel 审批服务返回 401/403 时，审批页误报「Muse Cookie 已失效或未配置」的问题。
- 修复主动消息监听在流式草稿尚未完成时游标提前越过导致消息丢失的问题。

### 文档与开源许可（Docs & License）
- 新增 MIT 开源许可（[LICENSE](./LICENSE)），精简重构 [README.md](./README.md) 并配备项目原生 SVG 视觉图与实机控制台截图。

[0.4.0]: https://github.com/znc15/MuseConnect/releases/tag/v0.4.0
