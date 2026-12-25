# MuseConnect 项目接续

## 2026-12-25 v0.11.8 修复 Issue #10 根本诱因：流式草稿永久阻塞读取游标与无界历史回溯

- **根因定位**：根据 Issue #10 上报者实测反馈，`muse:main_last_seq` 曾停在 `46822`（而最新事件已到 `53388`），导致主动推送持续 6 天无法读取新消息。核心缺陷有两处：
  1. `MuseGateway._poll_session_events` 遇到 `status=None` 的流式草稿时直接 `break` 停住 `safe_cursor`，若该草稿因对话中断或压缩永远不再落盘完成态，游标会永久卡死（重启容器后仍加载同一旧游标继续卡死）。
  2. `_poll_session_events` 向上回溯 `chat.history` 无页数上限；一旦游标落后数千条事件，每 2.5 秒轮询都会连续翻页上百次后全部丢弃，持续冲击网关并放大上游 502。
- **后端修复（`models.py`、`muse/gateway.py`、`muse/watcher.py`、`web/app.py`、`web/diagnostics.py`）**：
  - `PollEventsResult` 新增 `skipped_stale_drafts` 与 `truncated_history` 字段（带默认值兼容旧契约）。
  - `MuseGateway._poll_session_events` 为流式草稿增加双重超时跳过机制：观察静默超时（`_DRAFT_STALE_TIMEOUT_SEC = 180s`，文本/更新时间/附件变化即重置计时，不误杀正常流式输出）与同会话服务端时间戳差跳过（`_DRAFT_GAP_TIMEOUT_MS = 300_000ms`，重启后遇到比最新事件早 5 分钟以上的遗留草稿立即跳过，无时钟偏移风险）；同时对向后翻页设置上限（`_MAX_POLL_PAGES = 20`，约 1,000 条），超限时自动将游标快进至最新位置（若最新事件恰为活跃草稿则停在前一位），避免重启或长期离线后积压刷屏或死循环翻页。
  - `MuseWatcher._poll_session` 累计 `skipped_drafts_count`、追踪 `_in_flight_since`，在跳过超时草稿或自动快进游标时写入告警活动日志（`WATCH_DRAFT_SKIPPED`、`WATCH_CURSOR_FAST_FORWARDED`）；`GET /api/status` 与 `web/diagnostics.py` 新增 `main_cursor` / `main_last_seq`、`has_in_flight`、`skipped_drafts_count` 及对应标题/事件码白名单。
- **前端展示（`web/src/lib/contracts.ts`、`web/src/pages/overview.tsx`）**：总览页网关卡片页脚新增「主对话游标 `#N`」显示。
- **验证与发布**：`uv run ruff check src tests` 0 错误；全量 pytest **1,412 通过 / 1 跳过**（`tests/test_watcher_proactive.py` 新增 3 项专项回归覆盖流式增长重置计时、3 分钟超时跳过、5 分钟时间戳差重启即跳与 20 页快进含尾部活跃草稿，`tests/test_web.py` 同步校验 `/api/status`）；前端 `tsc --noEmit`、`npm run test` **32 项通过**与 Vite 构建全绿；隔离 Mock 实例（127.0.0.1:18768）验证 `/api/status` 返回 `main_cursor: 1` 等新字段（Chrome 远程调试未授权，未做可视化截图复核）。已升级至 `v0.11.8`，推送 `main` 并打标签 `v0.11.8`（[v0.11.8 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.11.8)），回复并关闭 Issue #10。

## 2026-12-23 v0.11.7 合入 PR #9（飞书交互卡片）并修复 Issue #10（502 自愈、连接状态与手动重连）

- **PR #9 审查合入与补齐（`channels/feishu.py`、`channels/base.py`、`core/router.py`、`muse/approvals.py`、`muse/gateway.py`、`tests/test_feishu_cards.py`）**：
  - 核对飞书官方 `lark-oapi` 长连接 PBBP2 协议与代码逻辑：PR #9 将飞书审批与 Muse 选项组件升级为 JSON 2.0 交互卡片，长连接与 Webhook 均接入 `card.action.trigger` 回调、toast 应答与失败降级，并将 `/pick` 批次号改为随机值、按原 Muse 会话回投选项，修复 `egress.approval` 缺失范围字段导致「始终允许此站点」提交失败的问题。
  - 本地 `--no-ff` 合入 `main`（保留作者 5 笔提交并清理其中的 AI `Co-Authored-By` trailer），补充两处细节：待处理飞书审批卡底部增加 `notation` 提示（展示 `/approve <id> allow_once` 或 `deny` 命令，兼容尚未订阅 `card.action.trigger` 的升级用户，结单后自动移除）；`decide_approval` 补查列表的 `approvals` 键。
- **Issue #10 502 自愈与手动重连（`muse/gateway.py`、`muse/base.py`、`muse/mock.py`、`models.py`、`web/app.py`、`web/accounts.py`、`web/src/pages/overview.tsx`、`web/src/pages/push.tsx`、`web/src/lib/contracts.ts`、`web/src/lib/api.ts`、`web/src/styles/console.css`）**：
  - 核查上游 `muse-cli`（0.3.33 至 0.3.35）源码差异，确认 `gateway.py` 与 `routes.json` 无协议变更；改进 `_on_gateway`：瞬态 502 重连恢复后以 `INFO` 记录「已自动重连并恢复」并累计 `reconnect_count` 与 `last_reconnect_at`，仅在重连失败时记 `WARNING`，并对真实 SDK 隧道内持续 502/503/504 触发尽力而为的 `wake_vm`；新增 `MuseClient.reconnect()` 与多账号隔离的 `POST /api/gateway/reconnect`；控制台总览与主动推送页新增「重新连接 / 重连网关」按钮。
- **作者规范化与发布**：清理本地与远端旧分支仅保留 `main`，全仓占位作者统一归属 `LittleSheepQwQ <64775575+znc15@users.noreply.github.com>`（保留 `XiaoYi-Hi` 5 笔贡献）并更新本地 `.git/config`；发布 `v0.11.7`（[v0.11.7 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.11.7)），CI 与 Release 均绿。

## 2026-12-21 v0.11.6 Muse 安全凭据卡片支持（对话内联输入与审批凭据选择）

- **上游协议与后端实现（`muse/credentials.py`、`models.py`、`muse/gateway.py`、`muse/base.py`、`muse/mock.py`、`web/app.py`、`web/diagnostics.py`、`core/router.py`）**：
  - 提取 `delta.presentation`（`kind="internal_link_action_card"`）、内嵌 `widgets[]` 以及助手文本中直链里的安全凭据卡片，覆盖 4 类场景：浏览器登录/注册（`credentials_vault` 的 `sign_in` 与 `create_password` 含密码规则）、一次性验证码（`verification_code`）、API Key 连接（标准内置、`v2` 自定义连接器 `spec`、`v1` 动态凭据 `spec`）和账号密码连接器（`/connect/password` / `password://`）。
  - 经现有 Noise-XX 加密 WebSocket 通道精确对接上游 RPC：`credentials.capture`、`credentials.capture.update`、`widgets.state.set`（回写 `credential_capture_completed`）、`api_key_auth.callback`、`custom_connectors.register`、`credentials.register`、`username_password_auth.callback`，以及审批凭据选择（`browser_credential_selection`、`egress.approval.decide` 附带 `credential_id`、`widgets.credential_capture_completed`）。
  - 新增 `POST /api/credentials/submit`（管理员鉴权、多账号隔离、`Cache-Control: no-store`）；所有敏感字段在 Pydantic 模型中设为 `repr=False`，严禁写入 SQLite 日志详情、诊断导出或聊天记录，仅记录脱敏目标域名/服务名（事件码 `CREDENTIAL_SUBMITTED`）。
  - IM 渠道收到待填写安全凭据卡片时，在回复、后续消息与主动推送中附加安全提示与控制台直达路径（`/chat?session=<id>`），不输出 `capture_authorization` 且避免在群聊或聊天记录中明文发送密码。
- **前端对话内联卡片与审批联动（`web/src/components/console/credential-card.tsx`、`pages/chat.tsx`、`pages/approvals.tsx`、`styles/chat.css`、`styles/console.css`、`lib/contracts.ts`、`lib/api.ts`、`hooks/use-live-activity.ts`、`App.tsx`）**：
  - 在网页控制台 `/chat` 对话气泡内直接渲染可填写的安全凭据卡片，支持账号密码显示切换、注册强密码一键生成（遵循 `password_rules`）、保存至 Muse 凭据库开关（`persist` / `on_read`）、一次性验证码和 API Key 内联提交；提交后立即清空前端状态并折叠为「已安全提交」，自动刷新拉取 Muse 后续回复。支持 `/chat?session=<id>` 定位跳转。
  - 审批页支持展示 `browser_credential_selection` 候选账号及内联「输入其他账号」提交后直接批准。
- **验证与发布**：`ruff check src tests` 0 错误；全量 pytest 1,393 项通过（1 项跳过，含新增 `tests/test_credential_cards.py` 8 项覆盖解析、RPC 构造、审批联动、零密文泄漏与 IM 提醒）；前端 `tsc --noEmit`、`npm run test` 32 项与 Vite 构建全绿；隔离 Mock 实机（127.0.0.1:18765）在内置浏览器完成深色、亮色及 390px 移动端验证（对话内登录提交、折叠态、后续回复与注册强密码生成），控制台 0 报错。已升级至 `v0.11.6`，推送 `main` 并打标签 `v0.11.6` 触发发布流（[v0.11.6 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.11.6)）。待实机联调：真实 Muse 账号在云端浏览器触发登录/注册/2FA 卡片与真实审批选号流程。

## 2026-12-18 修复 GitHub Issue #8 官方 QQ Bot 语音条与 TTS 声线 / 语速选择

- **QQ 语音条（`channels/qq_bot.py`、`media/audio.py`）**：`send()` 识别 `VOICE` / `AUDIO`、`audio/*` MIME 与常见音频后缀附件，经 `convert_audio(src, "silk")` 转为 24 kHz 单声道腾讯 SILK（`\x02#!SILK_V3`），以 `file_type=3` base64 直传（≤ 5 MB，源文件 ≤ 20 MB）后发 `msg_type=7` 媒体消息，私聊 `/v2/users/{openid}/files` 与群聊 `/v2/groups/{group_openid}/files` 共用 `send()` 的路径与被动回复窗口；已有 `.silk` / `.slk` 直接透传。依赖新增 `silk-python>=0.2.9`、`miniaudio>=1.73`（均有 Windows / Linux / macOS 预编译 wheel，Docker 无需额外系统包），miniaudio 解码失败且存在 FFmpeg 时回退 FFmpeg 管道解码。
- **失败降级**：语音转换、上传或媒体消息发送失败时先尝试将原音频按 `file_type=4` 文件发送；仍失败则发送 `[语音发送失败：文件名] 具体原因；文件降级失败：...` 文本，QQBotAPIError 提取 HTTP / code / 中文 hint，不泄露上游正文。
- **控制台 TTS（`web/src/lib/settings-fields.ts`、`web/src/pages/settings.tsx`）**：Edge TTS 音色改为 14 项中文声线下拉（晓晓 / 晓伊 / 云希 / 云健 / 云扬 / 云夏 / 晓北 / 晓妮 / 粤语 3 项 / 台湾 3 项），语速改为 0.5 / 0.75 / 1 / 1.25 / 1.5 / 2 倍下拉（值 `-50%` 至 `+100%`，兼容 edge / openai / custom）；`Field` 对不在选项中的已保存或环境变量取值自动补充显示，避免空白。
- **验证与发布**：`uv run ruff check src tests` 0 问题；全量 pytest **1,385 通过 / 1 跳过**（新增 `tests/test_media.py` SILK 转码 3 项与 `tests/test_qqbot_feishu.py` 私聊 / 群聊语音和降级 2 项）；前端 `npm run typecheck`、`npm run test` **32 项通过**、`npm run build` 成功；隔离 Mock 实例（临时端口 18769）浏览器实测 Edge 声线选「云希（男声）」、语速选「1.25 倍」保存后 `/api/settings` 为 `zh-CN-YunxiNeural` / `+25%`，试听生成 19.3 KB 音频并经 `convert_audio` 转出 7.8 KB SILK，桌面与 390px 窄屏布局正常、应用控制台 0 报错。分 2 笔功能 commit（`1e51b41` 后端语音条、`82a89a0` 控制台选择器）+ 版本与记忆 commit 推送 `main` 并打标签 `v0.11.5`（[v0.11.5 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.11.5)），回复关闭 Issue #8。


## 2026-12-17 v0.11.4 系统设置重排与配置补齐

- **后端**：`core/settings_manager.py` 新增「媒体与存储」（`media_retention_hours`、`upload_max_file_bytes`、`upload_max_files`）、「运行日志」（`muse_connect_log_level`、`muse_log_format`）与 ACP `remote_url` / `remote_token`（密钥掩码、HTTP(S) 校验）区段，新增只读 `runtime` 视图（host、port、data_dir、mock_mode、has_admin_token），日志级别兼容小写入参并统一大写输出；`main.py` 将日志配置抽为 `apply_logging_settings()` 供热生效复用，`web/app.py` 在 `logging` 区段变更时重新应用级别与 formatter 并保留非本项目 handler。
- **前端**：`web/src/lib/contracts.ts`、`settings-fields.ts`、`pages/settings.tsx` 将系统设置由平铺长页重构为左侧分类目录（接入与语音 / 核心与接口 / 运维与存储 / 独立配置页）+ 右侧卡片两栏布局；IM 平台改为胶囊选择器（连接状态点、未保存点），开关统一整行、输入两列网格、子分组（群聊触发、访问权限、API 文件 / 工具 / 会话、ACP 远程桥接、更新 Webhook），底部粘性保存栏提供修改计数、逐项 diff、单条 / 全部撤销，恢复默认按分类或平台执行，校验错误自动定位字段与分类。
- **动效**：`lib/ease.ts` 及各 motion 组件将弹跳 spring、按压缩放、模糊与 clip-path 变形统一改为 250ms 内 ease-out 淡入淡出；菜单高亮取消 layout 滑动与 `glide` 状态，徽标取消 pulse 与布局投影，Toast 取消圆点展开与模糊，Tabs 指示器改用快速 spring。
- **验证与发布**：`uv run ruff check src tests` 0 错误；全量 pytest **1,380 项通过，1 项跳过**；前端 `npm run typecheck`、`npm run test`（31 项）与 Vite 构建全绿（静态产物已同步）；隔离 Mock 实例实测桌面与 390px 窄屏：新增媒体 / 日志 / ACP 远程字段可保存（MB→字节 60 MB = 62914560），日志级别热更新提示「已热更新：运行日志」，`not-a-url` 触发服务端校验并定位字段，恢复「日志与更新」默认后回到 INFO / env，切换分类滚动归零，控制台 0 报错。分 3 笔功能 commit + 1 笔版本 commit 推送 `main` 并打标签 `v0.11.4`（[v0.11.4 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.11.4) / [与 v0.11.3 对比](https://github.com/znc15/MuseConnect/compare/v0.11.3...v0.11.4)）。

## 2026-12-17 v0.11.3 修复 GitHub Issue #7 并拉齐 OneBot v11 群聊能力

- **全量群消息与上下文触发（官方 QQ Bot + OneBot v11）**：`channels/qq_bot.py` 支持派发 `GROUP_MESSAGE_CREATE`（兼容 `GROUP_AT_MESSAGE_CREATE`），从 Gateway `READY.d.user` 记录机器人 ID/名称并精准识别 `@bot`（`is_you` / 机器人 ID / `app_id`），仅剥离对机器人的 `@` 并保留其他成员提及，解析 `message_scene.ext` 的 `msg_idx`/`ref_msg_idx` 还原引用上下文；`channels/onebot_v11.py` 新增 `[CQ:reply]` 引用解析（优先命中本地群历史，未命中按 3 秒超时调用 `get_msg` 回查并单独缓存以免污染近期顺序）与 `extract_at_targets()`；`config.py`、`.env.example`、`core/settings_manager.py`、`web/src/lib/contracts.ts`、`web/src/lib/settings-fields.ts` 同步新增 `QQ_BOT_GROUP_*` 与 `QQ_GROUP_*`（触发模式、关键词、上下文条数 0 到 50）；`core/router.py` 统一对 `ChannelType.QQ` 与 `ChannelType.QQ_BOT` 提供未触发日常群消息缓冲（未识别的 `/` 路径按日常消息处理，不刷屏忽略日志），触发时注入 `[群聊近期上下文]` 并清空缓冲。
- **群消息撤回与移出群成员（双 QQ 渠道）**：`channels/base.py`、`channels/qq_bot.py` 与 `channels/onebot_v11.py` 实现 `recall_message`（QQ Bot `DELETE /v2/groups/{id}/messages/{mid}`；OneBot `delete_msg`）、`remove_group_members`（QQ Bot `batch_remove_members` 按 20 人分批；OneBot `set_group_kick` 支持 `reject_add_request`）及群近期消息查询（含机器人自身发出的群消息）；`core/router.py` 新增管理员专属命令 `/recall <消息ID|last|recent>`（支持引用撤回）与 `/kick <成员ID|@成员>`（支持 QQ Bot `mentions`、OneBot `at` 段与引用移出，禁止移出操作者与管理员）；`web/app.py` 新增管理员鉴权端点 `/api/channels/qq-bot/groups/{group_openid}/{recall|remove-members}` 与 `/api/channels/qq/groups/{group_id}/{recall|remove-members}`；全部成功、失败及非管理员拒绝均写入 `kind="moderation"` 审计日志。
- **群主动发言与错误诊断**：`channels/qq_bot.py` 新增 `QQBotAPIError`（提取数字 `code`/`err_code`、`trace_id` 与静态中文提示，覆盖 `11253`/`40103011`/`22009`/`40054002` 等，严格不回显上游敏感响应正文），将 `304023`/`304024` 异步审核码视为发送成功，监听 `GROUP_ADD_ROBOT`/`GROUP_DEL_ROBOT`/`GROUP_MSG_RECEIVE`/`GROUP_MSG_REJECT` 与近期群消息维护 60 分钟被动窗口并在纯主动群发被拒绝时自动回退（`40054002` 与 `304022` 直接返回）；`channels/onebot_v11.py` 导出 `OneBotActionError` 附带截断后的 `wording`；`core/router.py` 的 `/push test` 与 `core/group_chat.py` 投递失败时透出双 QQ 渠道具体失败原因。
- **验证与发布**：`uv run ruff check src tests` 0 错误；全量 pytest **1,372 项通过，1 项跳过**；前端 `npm run typecheck`、`npm run test`（29 项）与 Vite 构建全绿；Kettu 浏览器实测 `/settings`「官方 QQ Bot」与「QQ OneBot v11」均 0 控制台报错；分 4 笔 commit 推送至 `main` 并打标签 `v0.11.3`（[v0.11.3 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.11.3) / [与 v0.11.2 对比](https://github.com/znc15/MuseConnect/compare/v0.11.2...v0.11.3)）。待实机联调：真实 QQ 开放平台全量群消息与 `11253` 白名单接口权限、真实 NapCat/Lagrange 群管动作。

## 2026-12-16 v0.11.2 远程网页登录（A+B 方案）与 CI 修复

- **可配置远程 Selenium 与 VNC（方案 A）**：`config.py`、`.env.example` 新增 `MUSE_BROWSER_LOGIN`、`MUSE_BROWSER_ALLOW_REMOTE_HTTP`、`MUSE_BROWSER_DRIVER_URL`、`MUSE_BROWSER_VNC_ADDR`、`MUSE_BROWSER_VNC_PASSWORD`；`core/settings_manager.py` 新增 `browser` 区段、密钥掩码与 `clear_vnc_password`、地址校验与 `is_overridden()`；`web/login_display.py` 提供 `parse_vnc_address()` 与 `resolve_remote_targets()`，`LoginDisplay(host, port)` 连接解析后的 VNC 目标；`web/login_window.py` 改用 `self.driver_url`，保留 `LoginWindow(mode, proxy)` 两参数构造。
- **内置 CDP 无头登录画面（方案 B）**：新增 `web/cdp_display.py`，经 loopback CDP 推送 1024×768 screencast、ack 背压限流、转发鼠标/键盘/文本/前进后退、跟随第三方登录弹窗并在关闭后回退主标签页；`web/browser_login.py` 改为按请求动态解析模式，`chrome`/`edge` 跨电脑访问或无图形桌面时自动切到 `cdp:*`，`_Attempt` 记录本次启动快照（launch/transport/driver/vnc/display）。
- **控制台**：`web/src/lib/contracts.ts`、`api.ts`、`settings-fields.ts`、`pages/settings.tsx` 新增「网页登录」区段（Muse 行为页并排、resetScope 含 browser）；新增 `lib/cdp-screen.ts`、`components/console/cdp-screen.tsx`，`login-screen.tsx` 按 `transport` 分流 CDP 与 VNC，VNC 密码走 RFB credentials，校验失败提示检查网页登录设置。
- **审查返工与 CI 修复**：完成 Gemini 独立审查 4 项返工（Edge 探测、CDP `Target.detachedFromTarget` 读 `params.sessionId`、`/screen` WS 升级复核、前端粘贴/双击/15s 超时/IME）；排查并修复导致 `v0.11.1` CI/Release 失败的 `test_phase2.py` 低开机时长 `monotonic()` 假定、无头 Linux CI 下 `test_browser_login.py` 夹具缺失 `has_gui_display` 桩，以及将 `ci.yml`/`release.yml` 的 `astral-sh/setup-uv` 升至 `v10.4.2`。
- **验证**：`uv run ruff check src tests` 0 错误；全量 pytest **1,362 项通过，1 项跳过**（并模拟无头 Linux 与 90s 低开机时长通过）；`npm run typecheck`、`npm run test`（28 项）与 Vite 构建全绿；Kettu 浏览器深色/亮色实测系统设置「网页登录」与真实无头 Chrome CDP 推流 `muse.ai` 正常。

## 2026-12-16 v0.11.1 安全加固、基建性能治理与核心功能扩展（三阶段合一发布）

- 本版本汇总发布三阶段全部改动（均由 OMP 开发并经 Gemini 独立审查与返工闭环），按模块分 6 笔 commit 推送至 `main` 并打标签 `v0.11.1`：[v0.11.1 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.11.1) / [与 v0.11.0 对比](https://github.com/znc15/MuseConnect/compare/v0.11.0...v0.11.1)。

### 第三阶段：核心功能扩展（OMP 开发并经 Gemini 独立验收）

- **账号故障转移与配额调度**：`web/routing.py` 新增持久化 `FailoverPolicy`（开关、priority/least_used/round_robin、账号池、额度阈值），`web/accounts.py` 在首选账号不可用或周用量达到阈值时按策略切换并写入 `kind="system"` 活动日志；账号删除与路由 prune 同步清理失效池成员；控制台「账号分配」增加故障转移设置与 revision 保存。
- **完整备份与一键恢复**：备份补齐 `acp_threads.json`、`acp_sessions/`、`compat_files/`，新增凭证脱敏选项与 `include_secrets` 标记；`restore_backup` 校验 ZIP 路径、符号链接、体积、文件数与 manifest，支持恢复前热备快照、SQLite backup API 写回主/子账号库、清理 WAL/SHM、POSIX 敏感文件权限，并提供 admin 恢复接口和 About 页二次确认恢复。
- **Compat 增强**：支持 OpenAI `response_format` 与 Responses `text.format` 的文本、JSON 对象、JSON Schema 输出，提示词注入约束，无工具调用时解析并校验 JSON，失败使用修复预算后返回 `invalid_structured_output`；Token 估算区分 ASCII 与 CJK；ACP 解析器跳过 Markdown 围栏内的示例工具调用；新增 `/v1/audio/transcriptions` 与 `/v1/audio/speech`，复用 `/v1` 鉴权并接入 STT/TTS。
- **可观测性**：新增免鉴权 `/readyz`（SQLite 探活）与 admin 保护的 Prometheus `/metrics`，覆盖网关、渠道、账号额度、Watcher、Compat 和审批/绑定指标；日志新增 `muse_log_format`，text 模式使用 ISO UTC 时间戳，json 模式输出单行结构化日志，uvicorn 日志沿用同一根配置。
- **MCP Hub 与短效票据**：MCP Server 并发启动、HTTP/SSE 可选代理、工具调用传输异常自动重连一次；`StreamTicketStore` 提供 60 秒有界票据与 scope/一次性校验，新增 `POST /api/auth/stream-ticket`，`require_stream_admin` 兼容 `ticket`、`token` 与 Bearer；About 页下载备份改为先申请 `backup_download` 一次性票据，避免长效令牌进入下载历史和反代日志。
- **独立审查返工**：`restore_backup` 先完成归档、路径、符号链接、体积与 manifest 校验，再创建 pre-restore 快照；脱敏备份恢复保留现有 `muse-cli/cookies.txt` 与 `profiles.key`；`profiles/` 改为增量覆盖非数据库文件，跳过 `media/` 与 `*.db`，数据库统一走 SQLite Online Backup API；`round_robin` 仅在实际切到非首选账号时推进游标；Markdown 围栏按实际反引号数量闭合并支持流式扩展；TTS 音频文件读取移至线程；前端故障转移关闭时不再因草稿阈值非法阻止保存。
- **验证**：`uv run ruff check src tests` 0 错误；全量 pytest **1,320 项通过，1 项跳过**（新增 `tests/test_phase3.py` 22 项）；前端 `npm run typecheck`、`npm run test`（18 项，新增 3 项）与 Vite 构建全绿，产物已同步到 `src/muse_connect/web/static/`。未执行 git commit / push。

## 2026-12-15 第二阶段 v0.12.0 工程基建、性能治理、渠道拉齐与前端瘦身（OMP 开发并经 Gemini 独立验收）

- **CI/CD 与镜像**：新增 `.github/workflows/ci.yml`（backend/frontend/scripts）；`release.yml` 增加 `verify` 门禁（ruff、pytest、tsc）并让 `build-web`/`docker` 依赖它，Docker 构建启用 GHA 缓存；`Dockerfile` 前端固定构建平台、后端改用 `uv sync --frozen` 分层缓存与 `--chown=muse:muse`；`docker-compose.yml` 为 `muse-browser` 增加 `/status` 健康检查与可配置 `mem_limit`。
- **并发、存储与内存边界**：`muse/watcher.py` 修复启动/停止竞态、投递失败不标记重试、损坏游标回退快照、按活跃度分层轮询绑定会话；`store.py` 引入 `PRAGMA user_version` 迁移（v1 新增成员/绑定索引）与活动日志批量裁剪（读取前保证 1000 条语义）；`group_chat.py` 仅加载未归档群关联数据并并发投递输出绑定；`web/app.py` 将 ACP 文件锁放入线程、SPA 排除 `webhooks` 并统一静态缓存与安全头；`core/router.py` 改为弱引用会话锁、受限会话列表缓存、并发推送；`compat/files.py` 限制过期文件索引；`web/accounts.py` 为引擎访问增加租约、子账号代理热更新监听随关闭注销。
- **渠道、代理与媒体**：渠道适配器新增反应/打字心跳能力声明并接入路由；5 个新渠道磁盘读写改线程池；Matrix 持久化同步游标并支持安全 HTML Markdown 渲染；Slack 格式化输出 `mrkdwn`；修复 `proxy.py` 连通性检测误用旧 `proxy_only`；`doctor` 覆盖全部 11 个 IM 渠道；STT 允许自定义/本地地址免 Key（官方 OpenAI 仍需 Key）；OpenAI TTS 在 `ogg` 请求直接使用 `opus`。
- **前端瘦身与容错**：开启 `noUnusedLocals/noUnusedParameters`，新增 `typecheck`/`test`（Node 原生测试 + 轻量 TS loader）；删除 11 个未启用音效及其死代码路径、6 个零引用动效文件；主包移除 `AudioContext`/`createConvolver`；Manrope 仅保留 latin 字体子集；About 样式拆分至 `about.css` 并清理 console 死 `.about-*` 规则；新增 `ErrorBoundary`、统一 SSE 重连 Hook（在线/离线感知与退避）、中文 `LocaleProvider`、消息行 `memo` 与稳定 Markdown 配置。
- **验收修正**：Dockerfile 使用 `ghcr.io/astral-sh/uv:0.12`、`UV_NO_CACHE=1` 与第二次 `uv sync --no-editable`；修复 Matrix 行内代码双重转义；`start()` 仅在首次 `poll_once()` 正常返回后创建后台任务；`release.yml` 的 `verify` 覆盖前端测试；`list_groups` 未归档消息过滤下推子查询。
- **验证**：Ruff 0 错误；全量 pytest **1,298 项通过，1 项跳过**（新增 23 项）；`npm run typecheck`、`npm run test`（14 项）与 Vite 构建全绿；静态产物 63 文件 / 1,672,906 字节 → 60 文件 / 1,609,960 字节，主包无 `AudioContext`/`createConvolver`；`install.sh` LF、`bash -n`、`--dry-run` 与 YAML 语法校验通过。未执行 git commit / push。

## 2026-12-15 v0.11.1 安全加固与运行期缺陷止血（OMP 开发并经 Gemini 独立验收）

- **鉴权与 Webhook 安全**：QQ Bot `op=13` 限制 challenge 令牌/时间戳格式，`op=0` 增加 300 秒防重放；WhatsApp 未配置 App Secret 时 fail-closed 返回 403；飞书配置 Encrypt Key 后回调必须携带有效 `X-Lark-Signature`（官方 challenge 保持兼容）；OneBot 无 Token 反向 WS 仅允许回环接入；无 `ADMIN_TOKEN` 时携带反代头直接拒绝；管理端 JSON 接口校验 `Content-Type`、`/webhooks/*` 限制 2 MiB、历史消息 `limit` 上限 200、`/api/auth/verify` 增加按 IP 60 秒限流。
- **运行期缺陷**：Slack Socket Mode 改用 `ProxyManager.resolve` 并在不支持的代理场景阻断直连，附件重定向不向非 Slack 域泄漏 Authorization，上传失败中止完成调用；WeCom/LINE/Matrix/WhatsApp/Slack 附件统一写入 `media_dir` 根目录并支持递归媒体清理；ACP 只读白名单移出 `env`/`pytest` 并扩充密钥脱敏；Compat API 修复多轮 `tool_choice=required`、新任务追问与历史重复熔断误伤；群聊平行模式同步游标改为 cutoff，跨群去重键纳入 `chat_id`/`thread_id`；SemVer 预发布完整比较与更新检查周期热生效；前端修复总览 11 渠道裁切、群聊 IME 与运行态、关于页依赖及存储容错；`install.sh` 合并保留既有 `.env`、`--repo` 镜像覆盖、`--build` 自动补齐上下文、权限与强随机令牌回退。
- **验收返工**：下载重定向仅允许 GitHub 官方 HTTPS 域或与初始 URL 同源，跨主机剥离 Authorization 并按跳转目标重解析代理，备份 ZIP 先设 `0o600` 再原子替换；WeCom 日志脱敏改为基于 `record.getMessage()` 覆盖 `httpx.URL` 参数；`install.sh` 采用单引号或 `$$` 双引号编码并配套往返解码，连续 dry-run 幂等；`/api/auth/verify` 限流器成功后删除 IP 键并清理过期条目、限制追踪上限；群聊 `group_updated` 同步 `running` 并以 `running` 为单一渲染源。
- **验证**：Ruff 0 错误；全量 pytest **1,275 项通过，1 项跳过**（Windows 下 POSIX bash 测试跳过，已用 bash 工具完成两轮 `--dry-run` 幂等实测）；`tsc --noEmit` 与 Vite 构建通过并更新 `src/muse_connect/web/static/`；`install.sh` 纯 LF、`bash -n` 与 `--dry-run` 合并/转义/仓库覆盖验证通过。未执行 git commit / push。

## 2026-12-14 v0.11.0 分页优化、502 网关自愈、11 个 IM 平台、Docker 可选 FFmpeg 与一键安装脚本

- **分页与日志按页读取**：`compat/routes.py` 为 `GET /api/compat/status` 增加 `page`/`page_size` 分页（未传 `page` 时保持原契约），`web/src/pages/api-access.tsx` 增加 API 旁支对话分页控件；`store.py`、`web/accounts.py`、`web/app.py` 增加 SQLite `LIMIT / OFFSET` 与服务端筛选分页（`GET /api/activities` 与筛选导出 `GET /api/activities/export`），`web/src/hooks/use-live-activity.ts` 与 `web/src/pages/activity.tsx` 取消全量读取 1,000 条，改为按页拉取（默认 30 条/页）。
- **网关 502 自愈与远程网页登录**：`muse/gateway.py` 在空闲连接遇到上游瞬时 `502 / 503 / 504 / -1` 或断链时自动关闭旧连接、重连（触发云端 VM 唤醒）并重试一次幂等读取请求，重连后仍失败则正确标记离线。`web/browser_login.py` 支持反向代理 `X-Forwarded-Proto: https` 以及可选 `MUSE_BROWSER_ALLOW_REMOTE_HTTP=true`（需配置强 `ADMIN_TOKEN`），改善服务器部署后跨电脑直接网页登录体验。`web/src/pages/about.tsx` 将「已启用 / 已连接」合并为单一「IM 渠道」状态行消除视觉冲突。
- **新增 5 个 IM 平台（累计 11 个）**：新增 `channels/wecom.py`（企业微信自建应用 AES-256-CBC 加密回调 + 主动回复）、`channels/slack.py`（Socket Mode 免公网域名 + 线程）、`channels/matrix.py`（Client-Server API v3 `/sync` 长轮询 + `mxc://` 媒体）、`channels/whatsapp.py`（Cloud API Webhook + HMAC-SHA256 验签 + Graph API）与 `channels/line.py`（Messaging API HMAC-SHA256 验签 + Reply/Push API）；同步接线 `models.py`、`config.py`、`core/settings_manager.py`、`core/push.py`（支持 Matrix 含冒号 ID 与 Slack 线程）、`main.py`、`web/app.py`（新增 `/webhooks/wecom`、`/webhooks/whatsapp`、`/webhooks/line`）及前端设置/推送/群聊界面。
- **Docker 可选 FFmpeg 与 Linux 一键安装脚本**：`Dockerfile` 增加 `ARG INSTALL_FFMPEG=false`，`docker-compose.yml` 与 `.github/workflows/release.yml` 同步发布精简镜像（`latest` / `v0.11.0`）与带转码镜像（`latest-ffmpeg` / `v0.11.0-ffmpeg`）；新增根目录 `install.sh`（纯 LF，支持交互与 `--ffmpeg`/`--no-browser`/`--allow-remote-http`/`--port`/`--proxy`/`--dry-run` 等参数，自动准备 `data/` UID 10001 权限与 `.env`）；同步精简重构 `README.md` 为 Cloudreve 风格（保留 `hero.svg`）。
- **验证与发布**：Ruff、全量 pytest 1,240 项、TypeScript、Vite 构建、WSL `install.sh` 语法与 `--dry-run` 及内置浏览器实机验证通过；发布标签 `v0.11.0`。[v0.11.0 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.11.0) / [与 v0.10.2 对比](https://github.com/znc15/MuseConnect/compare/v0.10.2...v0.11.0)。

## 2026-12-14 v0.10.2 全部署形态一键直接点击更新与容器内自更新

- **原生自更新与优雅重启**：`core/updater.py`、`models.py`、`web/update.py`、`main.py`、`__main__.py` 新增 `can_update` 与 `update_strategy`（`webhook` / `git_self` / `pip_self` / `docker_self` / `manual`）。`git_source`、`pip` 与新版非 root Docker 容器（`Dockerfile` 改用 `muse` 拥有的 `/app/.venv` 与静态目录并设 `MUSE_CONNECT_SELF_UPDATE_DIR`）零配置即可在控制台一键热备、拉取安装、SHA-256 校验替换前端静态资源并优雅重启（POSIX `os.execv` 保 PID，Windows 拉起新进程）；已配 Watchtower/Webhook 时优先走回调。同步修复 `docker-compose.yml` 与 `docker-compose.updater.yml` 缺少 GHCR 镜像名的问题。
- **更新页体验与缺陷修复**：`web/src/pages/about.tsx` 与 `group-chat.css` 将「备份并立即更新 / 立即更新」置顶至更新卡片首屏，切换正式版/预览版自动查询对应通道，展示 4 步进度与实时等宽日志；修复等待重启提前误刷新与失败重复弹窗问题。
- **验证与发布**：Ruff、全量 pytest 1,204 项（含新增 4 组自更新与安全校验用例）、TypeScript、Vite 构建及隔离 Mock 实机浏览器验证通过；发布标签 `v0.10.2`。[v0.10.2 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.10.2) / [与 v0.10.1 对比](https://github.com/znc15/MuseConnect/compare/v0.10.1...v0.10.2)。

## 2026-12-14 v0.10.1 同步升级 muse-cli 0.3.33 与更新通道分段切换样式

- **升级 `muse-cli`（`0.3.25` → `0.3.33`）**：同步 `pyproject.toml`、`uv.lock`、`.venv` 及协议说明/测试夹具；上游 Noise 网关连接参数（`app_id=hatch-web`）与令牌校验变更与现有网关封装兼容。
- **更新通道切换样式**：`web/src/pages/about.tsx` 与 `web/src/styles/group-chat.css` 将原生 `<select>` 替换为 Radix `RadioGroup` 分段切换控件（正式版/预览版），遵循 Radix UI Colors、0.5px 边框、10px/8px 同心圆圆角与 250ms ease-out 动效，并在状态卡显示对应通道徽章；`web/src/lib/settings-fields.ts` 同步统一文案。
- **验证与发布**：Ruff、全量 pytest 1,200 项、TypeScript、Vite 构建及隔离 Mock 内置浏览器实机验证（深浅色、390px 移动端、0 报错、`muse-cli 0.3.33` 显示）通过；发布标签 `v0.10.1`。[v0.10.1 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.10.1) / [与 v0.10.0 对比](https://github.com/znc15/MuseConnect/compare/v0.10.0...v0.10.1)。

## 2026-12-14 v0.10.0 多 Muse 网页群聊、Docker 在线更新、地基优化与 Radix 主题系统

- **多 Muse 机器人网页群聊与 IM 双向绑定**：新增 `core/group_chat.py`、`web/group_chat.py`、`web/src/pages/group-chat.tsx`、`web/src/styles/group-chat.css` 与 `tests/test_group_chat.py`。支持将多个已登录 Muse 账号拉入同一网页群聊，每成员懒创建专属 Muse 侧边会话并采用增量上下文注入；支持 `@` 提及/全员（默认顺序接力，可随时切换并行）、多轮接力（上限 5 轮）与主持人汇总，支持随时停止、独立 SSE 思考态与账号移除保护。支持绑定 6 大 IM 平台的群聊或个人（含 Telegram/飞书话题），正向支持逐条同步/仅发总结/手动推送及附件转发，反向支持按群聊提及或前缀/私聊直达回流网页群聊，带防回声循环、斜杠命令透传与跨群双向路由唯一性约束。
- **Docker Compose 在线更新、SQLite 热备份与发布流**：升级 `core/updater.py`、`config.py`、`core/settings_manager.py`、`models.py`、`web/src/pages/about.tsx`，新增 `web/update.py`、`core/maintenance.py`、`docker-compose.updater.yml`、`.github/workflows/release.yml` 与 `tests/test_online_update.py`。支持运行形态识别（Docker/Git/pip）、稳定/预览通道、GitHub Token 与 ETag 304 缓存；支持基于 SQLite Online Backup API 的热备 ZIP 创建、列表、下载、删除与轮转保留；Docker 场景通过可选 `docker-compose.updater.yml`（Watchtower HTTP API 独立隔离 `docker.sock`）或自定义 HMAC Webhook 触发在线更新，经 SSE 实时推送阶段状态并在重启后轮询 `/healthz` 自动刷新。补齐 tag 触发的 GitHub Actions 预构建前端包、`SHA256SUMS` 与多架构 GHCR 镜像发布流。
- **地基与配置优化**：`store.py` 启用 SQLite WAL、`synchronous=NORMAL`、`busy_timeout=5000`、`foreign_keys=ON` 与 `handled_events` 定期裁剪；`core/maintenance.py` 增加定时媒体过期清理与受限流式上传（默认 50MB/单文件、10 文件上限）；修复 `settings_manager.py` 中 `api_tool_repeat_limit` 缺少 0-20 范围校验的问题并在设置页补齐 `tool_repeat_limit`、`tool_nudge` 及完整更新配置项。
- **UI 美化、紧凑侧边栏与 Radix 6 主题系统**：新增 `web/src/lib/themes.ts`、`web/src/styles/themes.css`、`web/src/components/console/theme-switcher.tsx`，更新 `web/index.html`、`web/src/hooks/use-theme.ts`、`web/src/components/console/shell.tsx`、`web/src/styles/console.css`、`web/src/styles/chat.css`、`web/src/pages/overview.tsx`、`web/src/pages/proxy.tsx`。保持固定侧边栏并收紧桌面导航按钮高度至 31px；全部配色基于 Radix UI Colors 构建 6 套亮/暗双模式预设（青苔翠、靛蓝深空、极光紫鸢、暖砂琥珀、石墨极简、绯霞玫瑰）；顶栏提供一键明暗切换与外观面板，`index.html` 加入首屏同步初始化脚本消除深色闪烁；全站统一 `0.5px` 边框、4 级字号（12/14/16/24px，零 11px）、`12px/8px` 同心圆圆角、`250ms ease-out` 动效，移除左侧彩条与前端中点分隔符。
- **验证**：Ruff 全仓通过；Python 3.14.7 全量 pytest **1,200 项全部通过**；`tsc --noEmit` 与 Vite 生产构建通过（产物已写入 `src/muse_connect/web/static/`）；隔离 Mock 网关 + Kettu 内置浏览器实机验证 31px 侧边栏、亮/暗与主题切换、3 个模拟 Muse 机器人同群顺序接力协作、`@` 补全、Telegram 群双向绑定保存、Docker Compose 模式更新中心与热备 ZIP 创建、系统设置新字段以及 390px 窄屏无溢出，控制台错误为 0。待实机联调：真实多 Muse 账号群聊、真实 IM 双向回流及真实 Docker + Watchtower 容器滚动更新。
- **发布**：已升级版本号至 `0.10.0`，推送 `main` 并打标签 `v0.10.0` 触发 [release.yml](.github/workflows/release.yml) 构建前端静态产物与多架构 GHCR 镜像。[v0.10.0 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.10.0) / [与 v0.9.2 对比](https://github.com/znc15/MuseConnect/compare/v0.9.2...v0.10.0)。

## 2026-12-14 v0.9.2 工具调用可靠性

- 承接 v0.9.1 与 #6 第一批改动（`a893e3a`），本轮补齐 `auto` 模式下的推卸式回复：模型声称「读不到你本机」或让用户自己在终端跑命令再把输出贴回时，引擎判定为 stalled 并追问一次；追问后仍无工具调用则返回 `502 tool_call_required`，不再把空壳文本当作成功回合。`compat/prompt.py` 的 auto 分支说明工具由客户端在用户本机执行并返回真实结果，计划判定词扩充，新增 `looks_like_dodge()`（拒绝本机访问 / 让用户执行 + 要求贴回两类模式）；`compat/engine.py` 合并 plan/dodge 判定，日志区分原因；`tests/test_compat_reliability.py` 增补 `_PLANS`/`_DODGES` 样本与两条端到端用例，单文件 39 项通过，本地 compat 两文件 109 项、全量 1,165 项通过。
- 端到端实测（真实 Muse 账号、Claude Code 与 Codex CLI 真机）：26 条 API 契约（`/v1/chat/completions` 12、`/v1/messages` 7、`/v1/responses` 5 + `/v1/models` 4）、10 条边界与并发（含 409 `tool_loop_detected`、200KB 工具结果、3 路并发）全绿；Claude Code 8 个任务全部 `exit=0`，含 Bash→Read→Edit→Bash 修复测试的 5 轮任务；Codex CLI 0.177.3 经 `/v1/responses` 一次 `command_execution` 取得本机硬件信息。运行面 launchd 托管 8080，日志 ERROR 0、nudge 命中 2 次均落追问而非 502。
- 发布：分支 `fix/issue-6-tool-reliability` 以快进方式合入 `main`（`7ec51d5`），打标签 `v0.9.2`，沿用源码发布。升级替换源码即可，无需迁移数据；`API_TOOL_NUDGE`（默认开启）与 `API_TOOL_REPEAT_LIMIT`（默认 3）无需改动。
- [v0.9.2 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.9.2) / [与 v0.9.1 对比](https://github.com/znc15/MuseConnect/compare/v0.9.1...v0.9.2)。

## 2026-12-13 v0.9.1 默认网页登录

- 用户要求在网页点登录，完成官网验证即自动识别，无需专用启动脚本或手动复制 Cookie。当前源码中「账号管理 → 登录 Muse」和续登直接开窗；添加账号可先填备注。确认绑定或更新后保存并请求额度，取消、超时和身份冲突保留原账号。手动导入仅作备选。
- 普通安装包含 Selenium。桌面自动选择 Chrome 或 Edge，在本机回环地址打开控制台即可。默认 Compose 启动隔离的 Chromium，在控制台内显示官网；需自设管理员令牌，使用 localhost 或 HTTPS。原 `docker-compose.browser.yml` 只用于兼容独立桌面。单独运行网关镜像没有浏览器服务。
- `web/browser_login.py` 在用户发起的临时窗口内自动检测登录，保留旧版显式核对接口；`web/login_display.py` 和 `components/console/login-screen.tsx` 通过同源 WebSocket 显示一次登录窗口。授权由管理员 API 签发，短时单次使用，结束登录立即断开；浏览器容器没有对外映射端口和账号数据卷。
- Python 3.11.16 全量 1,126 项通过，Ruff、TypeScript、Vite 通过。Windows 下隔离测试由控制台单击打开 Chrome 的 Muse 官网登录页，未登录时保持等待，取消后关闭。模拟身份与显示服务实测识别、取消、绑定、额度、重连、错误身份拦截、续登及窄屏显示。Compose 规范和本机远程 WebDriver 会话通过；当前无 Docker，实际容器和本人真实账号登录仍待验证。
- [v0.9.1 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.9.1) / [与 v0.9.0 对比](https://github.com/znc15/MuseConnect/compare/v0.9.0...v0.9.1)。沿用源码发布；升级先备份 `.env` 和完整数据目录。桌面版需更新依赖并重建前端；Docker 使用新版默认 Compose 配置执行 `docker compose up -d --build`。

## 2026-12-13 v0.9.0 浏览器登录与多账号分配

- 基于 v0.8.0。网页登录、核对身份、确认绑定和进入对话已打通，保留手动导入。「切换」只改变标签页；「账号管理 → 账号分配」设置全局服务账号、六个 IM 渠道和各 API Key 的归属。初始账号 ID 为 `default`，固定选它和跟随服务账号是两个独立选项。保存后立即生效，原账号文件保持原位。
- v0.9.0 发布包原先需单独启用浏览器和点击核对。当前方式见顶部「默认网页登录」。`web/login_window.py` 使用独立临时浏览器，登录票据有效期 5 分钟。`web/accounts.py` 确认前使用临时连接，提交时复核 VM 身份；凭证不返回控制台。前端入口 `pages/cookie.tsx` 和 `components/console/browser-login.tsx`。
- `web/routing.py`、`web/accounts.py` 与 `components/console/account-routing.tsx` 管理分配、校验和持久化。管理员 API 为 `GET/PUT /api/account-routing`，修订号防止旧窗口覆盖。API 密钥按已认证身份分流，改序保留、移除解绑；每个账号独立管理 API 文件和会话。IM 消息、回复、审批和推送按渠道归属投递，远程 ACP 新线程随服务账号，已有线程固定到原账号。独立本机 ACP 沿用本机凭证。
- 各账号独立保存 YOLO，开启后即使关闭控制台也继续自动审批。登录失效时通知可直达原账号更新登录，分配不自动回退。账号管理可见时依次同步各账号额度，总览只同步当前账号，约 5 分钟一次，保留最近 96 次成功结果。前端主题使用 Radix Colors，拉取后先在 `web/` 运行 `npm ci`。
- 发布检查时复现 Python 3.11 同时唤醒与停止监听器导致设置保存挂起。`muse/watcher.py` 改用同任务的 `asyncio.timeout`，新增并发回归测试。Windows 插话测试等待时钟实际前进，保留原有严格期限断言。
- Python 3.11.16 隔离环境全量 pytest 1,118 项通过，Python 3.14.7 相关回归 20 项通过。Ruff、TypeScript 和 Vite 通过。隔离 Mock + Chromium 覆盖模拟登录、切换、保存及取消分配、冲突重载、YOLO 自动批准、额度历史、提醒重登和 320/375px 页面。SDK 替身覆盖重启、失效、同身份续登和账号隔离。Windows 启动器在隔离 Mock 下运行过，独立 Chrome 打开真实 Muse 官网登录页后取消。
- [v0.9.0 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.9.0) / [与 v0.8.0 对比](https://github.com/znc15/MuseConnect/compare/v0.8.0...v0.9.0)。沿用源码发布；README 已更新实机模拟截图、各启动方式和升级备份说明。升级保留 `.env` 和完整数据目录，Docker 用户重新构建。
- 待验收：本人完成真实 Muse 登录，核对关闭窗口后的消息、推送、审批和额度；真实 IM 渠道联调。当前环境无 Docker，已校验 Compose 规范并通过本地 WebDriver 远程会话测试，容器桌面联调待有 Docker 的主机。

## 2026-12-13 · v0.8.0 · YOLO 全自动审批与排障日志

- 基于 v0.7.2（`dc6565d`）。用户明确要求 YOLO 全部放行。服务账号开启后，已有和后续待审批项均自动处理，优先本次允许，提交失败或超时不再推送人工卡片。仅在重新读取列表、核对详情和修订号后重试；拒绝、过期和未确认分别记录。附加账号保持人工审批。
- 原「Muse 读取审批超时」来自 `egress.approvals` 的 5 秒读取，发生在取得审批 ID 之前。`muse/approvals.py`、`muse/watcher.py` 与 `core/router.py` 分账号合并并发读取、单独退避并记录恢复，状态页使用监听快照；YOLO 的「审批管理」页只看自动处理事件。真实现场的超时诱因仍需对应时段的日志。
- 「实时日志」按账号筛选、暂停和导出最近 1,000 条中的全部匹配事件。`GET /api/activities/export` 为全量窗口，`POST` 指定事件 ID；管理员鉴权、账号隔离，已滚动的选择返回 409。`web/diagnostics.py` 生成白名单 JSON，移除自由文本和凭证，使用文件内会话及审批代号。已保存的附加账号支持离线读取历史。
- [v0.8.0 发布入口](https://github.com/znc15/MuseConnect/releases/tag/v0.8.0) · [对比 v0.7.2](https://github.com/znc15/MuseConnect/compare/v0.7.2...v0.8.0)。沿用源码发布，Docker Compose 更新后需重新构建。仓库未配置 GitHub Actions。
- 发布版本全量测试 1,101 项通过，Ruff、TypeScript 和 Vite 构建通过。隔离 Mock + Chromium 验证连续超时 3 次后自动批准、页面零次请求人工审批列表、开关切换、暂停恢复、桌面与 320/375px 界面、实际下载 121 条和筛选导出。SDK 模拟接口覆盖 401/404/503、提交超时、拒绝与过期。真实 Muse、IM 账号联调待现场验证。

## 2026-12-12 · Telegram 链接卡片丢失（GitHub #4）

- [Issue #4](https://github.com/znc15/MuseConnect/issues/4) 上报于 v0.6.1，本地 v0.7.0 也复现了只收到正文、纯卡片超时。原逻辑清空了所有 `delta.presentation` 的文本。
- `muse/gateway.py` 在即时回复、历史和轮询中从助手 `external_link` 的 `payload.data.url` 读取有效 HTTP(S) 地址；纯链接用文本等待时间，保留仅含占位符的父消息 ID。`core/formatter.py` 单独处理整行 URL，防止 Markdown 改写路径。`core/router.py` 和 `muse/followups.py` 复用 #3 的关联与去重逻辑，Telegram 仅对延迟链接定向回传，其他推送沿用原策略。
- 新增 `tests/test_telegram_links.py`。9 项专项与 256 项相关回归通过，Ruff 通过。用 muse-cli 0.3.25 的 `demo-books` 原始事件核对历史、轮询及 Telegram 模拟 HTTP 请求。本地已修复，真实账号联调与发布尚未执行。

## 2026-12-12 · 多账号登录与额度预览

- 「账号管理」复用 `/cookie`。服务账号沿用原 Cookie 和 `POST /api/cookie`，IM、主动推送、ACP、`/v1` 固定走服务账号。附加 Muse 账号先验证 VM，再加密保存。当前选择按浏览器标签页保存在 `sessionStorage`，切换会重建控制台，草稿及文件按账号和会话保留在内存。
- `web/accounts.py` 管理 `/api/accounts`、独立网关、路由、监听和数据目录。控制台请求使用 `X-Muse-Account`，SSE 和媒体用 `?account=`。附加账号凭证密文存主库 KV；迁移保留整个数据目录，含 `muse-cli/profiles.key` 和 `profiles/`。移除登录保留本地历史文件。
- `muse/quota.py` 通过 Muse 登录检查及订阅接口读取周额度、重置时间与额外词元。控制台入口为 `web/src/components/console/accounts.tsx`、`pages/cookie.tsx`、`pages/overview.tsx`。当前账号在总览和账号管理约 5 分钟自动刷新，失败保留上次成功值和时间。
- 本地静态资源已构建。Ruff、TypeScript 和 278 项相关测试通过。Chromium 验证多窗口、切换失败、聊天及草稿附件隔离、更新登录和移除保护；用本地 HTTP 订阅数据验证 0 值、缺失和 429 缓存，检查桌面与 320/375px 窄屏。真实 Muse 账号和线上订阅数据待联调，未发布。

## 2026-12-12 · 钉钉延迟结果丢失（GitHub #3）

- 本地基线为 v0.7.0（`b9e2090`）。[Issue #3 的最新复现](https://github.com/znc15/MuseConnect/issues/3#issuecomment-7584462901)中两条回复相隔 38 秒。此前第一条返回后，后续结果走主动推送，受旧推送配置、子对话首次快照和共享主对话广播影响。
- `muse/followups.py`、`muse/gateway.py` 记录本轮提问、插话与回复 ID，在首轮返回后按 `MUSE_REPLY_TIMEOUT_SEC`（默认 240 秒）关联延迟消息；新用户消息截断无引用的隐式关联。记录仅在当前进程内，切换 Muse VM 清空。已识别且等待重连的回复保留原目标直至消费。
- `muse/watcher.py` 与 `core/router.py` 复用轮询、按序号去重、重新核对绑定和权限，后续结果仅发回原钉钉聊天。无需订阅推送或启用 YOLO。钉钉会话过期码 `300001` 切换机器人 OpenAPI；发送结果未知则记错误并继续后续消息。
- 新增 `tests/test_dingtalk_followups.py`，含私聊、群聊、多人隔离、断流恢复、文件下载及引用、插话等回归。Ruff 和 236 项相关测试通过。隔离回放用实际 SDK 历史解析、路由、轮询与钉钉适配器，模拟上游及 HTTP：1.57 秒发出首条，第 38 秒注入结果与 PDF，第 40.29 秒两者抵达，下一轮无重复。真实企业钉钉与 Muse 账号联调、发布尚未执行。

## 2026-12-12 · 会话管理、消息操作与设置保护

- 对话台可按名称筛选，在侧边对话右上角「…」重命名、置顶、归档。归档后可查历史，恢复后继续，草稿及附件按会话保留在当前页面内存。对话列表与信息查询通过 `session` 实时事件跨窗口更新。
- `GET /api/chats?include_archived=true` 含已归档对话，默认及 IM 仍只列活动会话。`POST /api/chats/action` 通过 Muse SDK 的 `session_op` 执行并回读。保护主对话与 IM、ACP、API 占用的会话；归档后拒绝旧窗口发送和旧 IM 序号切换。重命名同步 IM 绑定，修复 Markdown 导致文件名与会话名丢字。
- 消息支持复制、引用和带原附件手动重试。SDK 未提供独立聊天重生成操作；确认后在原会话追加改写请求，保留旧回答与草稿。前端入口为 `pages/chat.tsx`、`components/console/session-actions.tsx`。
- 系统设置「查看修改」与实际提交共用 `lib/settings-fields.ts` 的字段可见性和差异计算，支持逐项及全部撤销；预览隐藏密钥、连接地址、账号和自定义请求内容。离开设置、前进后退、刷新和退出登录有未保存确认。
- 本地静态资源已更新。Ruff、TypeScript、Vite 和 `test_muse/test_info/test_web/test_router` 共 179 项测试通过。隔离 Mock 网关 + Chromium 验证双窗口同步、断流后归档拦截、草稿与附件恢复、设置热保存及误退出保护，覆盖桌面和窄屏。真实 Muse 账号、外部 IM 联调和发布待后续授权。

## 2026-12-12 · 历史搜索与对话翻页

- 从对话台的搜索按钮或「信息查询 → 历史搜索」进入。搜索支持全部对话或指定侧边对话，首批 15 条，分批显示最多 50 条。结果可打开原文抽屉，按会话与序号核对命中项、查看相邻消息、复制完整文本或进入对应会话。返回时恢复关键词、范围和显示条数。
- 对话台每次加载 50 条，更早消息按最早序号前插并保持阅读位置。浏览时可在输入区回到最新。切换会话取消旧翻页请求；选中的会话已移除时禁用发送，提供返回主对话入口。
- 入口：`web/src/pages/info.tsx`、`web/src/pages/chat.tsx`、`web/src/app.tsx`。后端 `GET /api/chats/messages` 增加可选正整数 `before_seq`（严格小于，升序返回）；`muse/gateway.py` 与 `muse/mock.py` 实现 `get_history_before`。查询历史时空会话代表主对话；搜索时空会话代表全部对话。
- 隔离 Mock 下用 Chromium 验证 105 条消息翻页、实时更新、切换时取消、重试、草稿隔离、长文本和移动端。使用新版需同时加载后端和前端。

## 2026-12-12 · 控制台界面与交互修复

- Python / FastAPI 服务，React 19 + Vite + Tailwind 的控制台位于 `web/`。在 `web/` 执行 `npx tsc --noEmit` 和 `npm run build`；服务从 `src/muse_connect/web/static/` 提供构建结果，该目录由 Git 忽略。
- 已确认界面要求：圆角统一 12px，下拉触发器与展开列表均使用主题样式。共用 `web/src/index.css` 的 `--radius-xl`，Tailwind 用 `rounded-xl`；CSS、动效和裁剪沿用同一变量。分组内部拼接边保持直角。
- 下拉入口：`web/src/components/console/select.tsx` 复用 Radix Select，样式在 `web/src/styles/console.css`。系统设置、主动推送、ACP 接入、信息查询的会话文件均使用该组件。会话选项复用 `sessionKey`；主对话向接口传递原有的空会话语义。
- 回归要点：切换 TTS 或 IM 连接方式时，保存前可切回编辑草稿；隐藏字段不参与待保存状态和提交。文件上传期间切换会话，完成后刷新当前会话。审批请求失败保留手动重试，鉴权恢复时重试一次。
- 本地已构建。隔离 Mock 网关下用 Chromium 操作下拉、核对保存与回读、上传并切换会话、模拟审批请求失败与恢复；检查 12 个页面的桌面与窄屏布局，覆盖浅色与深色主题。TypeScript 检查和 6 项相关接口测试通过。真实 IM 与外部提供方未参与本次测试，未发布。
