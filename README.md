<p align="center">
  <img src="./assets/readme/hero.svg" width="100%" alt="MuseConnect：自托管 Meta Muse 多平台网关与 Web 控制台">
</p>

<h4 align="center">自托管的 Meta Muse 多平台网关，将多账号 Muse 接入 IM 平台、网页群聊、兼容 API 与 IDE。</h4>

<p align="center">
  <a href="https://github.com/znc15/MuseConnect/releases">
    <img src="https://img.shields.io/github/v/release/znc15/MuseConnect?include_prereleases&color=17645b&style=flat-square" alt="Release">
  </a>
  <a href="./LICENSE">
    <img src="https://img.shields.io/badge/License-MIT-17645b.svg?style=flat-square" alt="License: MIT">
  </a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-17645b.svg?style=flat-square" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Docker-Compose-0f4c45.svg?style=flat-square" alt="Docker Compose">
</p>

<p align="center">
  <a href="#features">特性</a> &emsp;
  <a href="#deploy">部署</a> &emsp;
  <a href="#build">构建</a> &emsp;
  <a href="./docs/API.md">API 文档</a> &emsp;
  <a href="./CHANGELOG.md">更新日志</a> &emsp;
  <a href="https://github.com/znc15/MuseConnect/releases">下载</a> &emsp;
  <a href="https://qm.qq.com/q/DEZWZwhsZM">QQ 群</a>
</p>

![MuseConnect 控制台](./assets/readme/console-accounts.png)

<a id="features"></a>
## ✨ 特性

- 👤 **多账号网页登录**：在浏览器直接登录多个 Muse 账号，自动监控周额度历史，并按 IM 渠道或 API Key 独立分配账号
- 💬 **多 Muse 网页群聊**：多个 Muse 机器人同群协作，支持 `@` 点名、顺序接力、并行、多轮与主持人汇总，并双向同步到 IM 群聊或个人
- 📡 **11 个 IM 平台**：接入 QQ OneBot v11、官方 QQ Bot、Telegram、飞书 / Lark、钉钉、Discord、企业微信、Slack、Matrix、WhatsApp 与 LINE，支持会话隔离与 `/push` 主动推送
- 🔌 **OpenAI / Anthropic 兼容 API**：支持 Chat Completions、Responses、Messages 与文件会话接口，可接入 Claude Code、Codex CLI 与 Cherry Studio（详见 [API 文档](./docs/API.md)）
- 💻 **ACP v1 IDE 桥接**：支持 Zed、Codeg 本机直连或远程 Docker 桥接
- 🎙️ **多模态与语音**：双向收发图片和文件，支持 OpenAI 兼容 STT 语音转写与 Edge、Cartesia、OpenAI、ElevenLabs、自定义模板 TTS
- 🎨 **现代化控制台**：内置 6 套 Radix UI Colors 亮/暗双模式主题，支持历史搜索、对话归档、中途插话、按账号 YOLO 自动审批与脱敏日志导出
- 🚀 **一键在线更新**：支持全部署形态在控制台直接热备份、校验替换与优雅重启，支持正式版与预览版通道切换
- 🛡️ **出站代理管控**：按服务独立配置代理，开启 `PROXY_ONLY` 后缺失代理直接拦截；每个 Muse 账号可单独指定 SOCKS5 出口，对话与请求只走该出口，账号之间互不影响（带密码的代理不用于网页登录窗口）

<a id="deploy"></a>
## 🛠️ 部署

### Linux 一键部署（Docker Compose）

```bash
curl -fsSL https://raw.githubusercontent.com/znc15/MuseConnect/main/install.sh | bash
```

脚本会引导完成端口、`ADMIN_TOKEN`、可选 FFmpeg 镜像（`latest-ffmpeg` / 精简版 `latest`）与无头浏览器远程登录配置。

如需手动使用 Docker Compose：

```bash
git clone https://github.com/znc15/MuseConnect.git && cd MuseConnect
cp .env.example .env  # 将 ADMIN_TOKEN 改为强随机令牌；如需语音/视频转码可将 MUSE_CONNECT_IMAGE_TAG 设为 latest-ffmpeg
docker compose up -d
```

启动后打开 `http://127.0.0.1:8080/cookie`，输入管理员令牌并点击 **登录 Muse** 即可开始使用。后续版本可直接在控制台「关于与更新」页一键更新。

> Linux 手动部署如遇数据卷权限问题，先执行 `sudo install -d -o 10001 -g 10001 -m 0700 data`。本地源码构建可选 `docker compose build --build-arg INSTALL_FFMPEG=true`。

### 本机运行

安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)、[Node.js 22+](https://nodejs.org/) 和 Chrome 或 Edge，在项目根目录执行（Windows 也可直接双击 [start-browser.cmd](./start-browser.cmd)）：

```bash
(cd web && npm ci && npm run build)
uv run --locked muse-connect run --host 127.0.0.1
```

<a id="build"></a>
## ⚙️ 构建

使用离线模拟模式启动本地开发环境：

```bash
(cd web && npm ci && npm run build)
uv run --locked muse-connect run --mock --host 127.0.0.1 --port 8080
```

## 🧪 技术栈

- [Python 3.11+](https://www.python.org/) + [FastAPI](https://fastapi.tiangolo.com/) + [muse-cli](https://github.com/nikships/muse-cli) + SQLite
- [React 19](https://react.dev/) + [Vite](https://vite.dev/) + [Tailwind CSS](https://tailwindcss.com/) + [Radix UI](https://www.radix-ui.com/)

## 💬 社区与致谢

- 交流讨论：[QQ 群](https://qm.qq.com/q/DEZWZwhsZM)
- 致谢：[nikships/muse-cli](https://github.com/nikships/muse-cli)、[ana52070/museai-acp](https://github.com/ana52070/museai-acp)、[beUI](https://beui.dev/)、[shadcn/ui](https://ui.shadcn.com/)、[Radix Colors](https://www.radix-ui.com/colors)、[Linux DO](https://linux.do)（第三方许可见 [THIRD_PARTY.md](./web/THIRD_PARTY.md)）

> [!NOTE]
> MuseConnect 通过非官方协议连接 `muse.ai`，仅限个人自托管使用。暴露公网时请配置高强度 `ADMIN_TOKEN` 与 HTTPS/WSS。

## 📜 许可证

[MIT License](./LICENSE)
