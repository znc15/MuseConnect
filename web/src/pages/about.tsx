import { ArrowRight, CircleAlert, CircleCheck, Code2, Copy, ExternalLink, Github, History, LoaderCircle, RefreshCw, Server, Terminal } from "lucide-react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { copyText } from "@/components/console/copy";
import { Badge, Busy, Mark, PageHeading, Trouble, type Notify } from "@/components/console/primitives";
import { Button, ButtonLink } from "@/components/motion/button/base";
import { useResource, type Resource } from "@/hooks/use-resource";
import { errorText, type ConsoleApi } from "@/lib/api";
import { channelLabel } from "@/lib/channels";
import type { AboutInfo, ImChannel, UpdateCheckResult } from "@/lib/contracts";
import { stampLabel, versionLabel } from "@/lib/presentation";

const dockerUpgrade = "git pull origin main && docker compose up -d --build";
type UpdateState = Pick<Resource<UpdateCheckResult>, "data" | "loading" | "error">;

function AboutHero({ about, checking, onCheck }: { about: AboutInfo; checking: boolean; onCheck: () => void }) {
  const CheckIcon = checking ? LoaderCircle : RefreshCw;
  return <section className="about-hero" aria-labelledby="about-product-title">
    <div className="about-hero-identity">
      <Mark className="about-mark" />
      <div>
        <div className="about-product">
          <h2 id="about-product-title">{about.name}</h2><span className="about-version technical">{versionLabel(about.version)}</span>
        </div>
        <p>{about.description}</p>
      </div>
    </div>
    <div className="about-hero-actions">
      <Button size="sm" className="action-button about-check" disabled={checking} aria-busy={checking} onClick={onCheck}>
        <CheckIcon size={15} className={checking ? "motion-safe:animate-spin" : ""} aria-hidden="true" />检查更新
      </Button>
      <ButtonLink href={about.repo_url} target="_blank" rel="noreferrer" variant="outline" size="sm" className="action-button about-external">
        <Github size={15} aria-hidden="true" />GitHub 仓库
      </ButtonLink>
      <ButtonLink href={about.releases_url} target="_blank" rel="noreferrer" variant="outline" size="sm" className="action-button about-external">
        <History size={15} aria-hidden="true" />Releases 历史
      </ButtonLink>
    </div>
  </section>;
}

function Release({ result, notify }: { result: UpdateCheckResult; notify: Notify }) {
  return <section className="panel about-release" aria-labelledby="about-release-title">
    <header className="about-release-header">
      <div>
        <div className="about-release-versions">
          <Badge tone="success">有新版本</Badge>
          <span className="technical">{versionLabel(result.current_version)}</span>
          <ArrowRight size={15} aria-label="升级至" />
          <strong className="technical">{result.latest_version ? versionLabel(result.latest_version) : "—"}</strong>
        </div>
        <h2 id="about-release-title">{result.release_name || "新版本已发布"}</h2>
        {result.published_at && <p className="about-release-date">发布于 <time dateTime={result.published_at}>{stampLabel(result.published_at)}</time></p>}
      </div>
      {result.release_url && <ButtonLink href={result.release_url} target="_blank" rel="noreferrer" variant="outline"
        size="sm" className="action-button"><ExternalLink size={15} aria-hidden="true" />查看 Release</ButtonLink>}
    </header>
    {result.release_notes && <div className="markdown about-release-notes" aria-label="更新说明">
      <Markdown remarkPlugins={[remarkGfm]} skipHtml disallowedElements={["img"]} components={{
        a: ({ node: _, ...props }) => <a {...props} target="_blank" rel="noreferrer" />,
        table: ({ node: _, ...props }) => <div className="markdown-table" tabIndex={0}><table {...props} /></div>,
      }}>{result.release_notes}</Markdown>
    </div>}
    <div className="about-docker">
      <div><h3><Terminal size={15} aria-hidden="true" />Docker 升级</h3><code>{dockerUpgrade}</code></div>
      <Button variant="outline" size="sm" className="action-button" aria-label="复制 Docker 升级命令"
        onClick={() => void copyText(dockerUpgrade, "已复制 Docker 升级命令", notify)}><Copy size={14} aria-hidden="true" />复制命令</Button>
    </div>
  </section>;
}

function UpdateStatus({ update, notify, onCheck }: { update: UpdateState; notify: Notify; onCheck: () => void }) {
  const result = update.data;
  const error = update.error ? errorText(update.error, "检查更新失败，请重试。") : result?.error;
  if (error) return <section className="about-update-warning" role="alert" aria-labelledby="about-update-error-title">
    <CircleAlert size={19} aria-hidden="true" />
    <div><h2 id="about-update-error-title">检查更新失败</h2><p>{error}</p></div>
    <Button variant="ghost" size="sm" className="action-button" disabled={update.loading} onClick={onCheck}>
      <RefreshCw size={15} className={update.loading ? "motion-safe:animate-spin" : ""} aria-hidden="true" />重试
    </Button>
  </section>;
  if (!result) return update.loading ? <div className="panel about-update-loading"><Busy>正在检查更新</Busy></div> : null;
  if (result.has_update) return <Release result={result} notify={notify} />;
  return <section className="panel about-current" aria-label="版本状态" role="status">
    <span className="icon-tile"><CircleCheck size={20} aria-hidden="true" /></span>
    <Badge tone="success">已是最新版本</Badge>
    <p>上次检查 <time dateTime={result.checked_at}>{stampLabel(result.checked_at)}</time></p>
  </section>;
}

function uptimeLabel(seconds: number) {
  if (seconds < 60) return `${Math.floor(seconds)} 秒`;
  const parts = [
    [Math.floor(seconds / 86_400), "天"], [Math.floor(seconds / 3600) % 24, "小时"], [Math.floor(seconds / 60) % 60, "分钟"],
  ] as const;
  return parts.filter(([count]) => count > 0).map(([count, unit]) => `${count} ${unit}`).join(" ");
}

function ChannelBadges({ channels, online }: { channels: ImChannel[]; online?: boolean }) {
  return channels.length ? <div className="about-channel-badges">
    {channels.map((channel) => <Badge tone={online ? "success" : "neutral"} key={channel}>{channelLabel(channel)}</Badge>)}
  </div> : <span className="data-subtle">无</span>;
}

function Runtime({ about }: { about: AboutInfo }) {
  return <section className="panel about-panel about-runtime" aria-labelledby="about-runtime-title">
    <div className="section-heading"><Server size={19} aria-hidden="true" /><h2 id="about-runtime-title">运行环境</h2></div>
    <dl className="about-runtime-grid">
      <div><dt>Python 版本</dt><dd className="technical">{about.python_version || "未报告"}</dd></div>
      <div><dt>muse-cli 版本</dt><dd className="technical">{about.muse_cli_version || "未报告"}</dd></div>
      <div><dt>FFmpeg</dt><dd><Badge tone={about.ffmpeg_available ? "success" : "neutral"}>{about.ffmpeg_available ? "就绪" : "未安装"}</Badge></dd></div>
      <div><dt>运行模式</dt><dd><Badge tone={about.mock_mode ? "warning" : "success"}>{about.mock_mode ? "Mock 模拟" : "真实网关"}</Badge></dd></div>
      <div><dt>运行时长</dt><dd title={`启动于 ${stampLabel(about.started_at)}`}>{uptimeLabel(about.uptime_seconds)}</dd></div>
    </dl>
    <dl className="about-channel-summary" aria-label="IM 渠道状态">
      <div><dt>已启用</dt><dd><ChannelBadges channels={about.enabled_channels} /></dd></div>
      <div><dt>已连接</dt><dd><ChannelBadges channels={about.connected_channels} online /></dd></div>
    </dl>
  </section>;
}

function Credits({ license }: { license: string }) {
  return <section className="panel about-panel about-credits" aria-labelledby="about-credits-title">
    <div className="section-heading"><Code2 size={19} aria-hidden="true" /><h2 id="about-credits-title">开源与致谢</h2></div>
    <p className="about-license"><a href="https://github.com/znc15/MuseConnect/blob/main/LICENSE" target="_blank" rel="noreferrer">{license} License</a>
      <span>Copyright (c) 2026 znc15</span></p>
    <ul>
      <li><a href="https://github.com/nikships/muse-cli" target="_blank" rel="noreferrer">muse-cli</a><span>Muse 网关协议</span></li>
      <li><a href="https://github.com/ana52070/museai-acp" target="_blank" rel="noreferrer">museai-acp</a><span>ACP 架构参考</span></li>
      <li><span><a href="https://beui.dev/" target="_blank" rel="noreferrer">beUI</a> / <a href="https://ui.shadcn.com/" target="_blank" rel="noreferrer">shadcn/ui</a></span><span>控制台组件</span></li>
      <li><a href="https://linux.do/" target="_blank" rel="noreferrer">LinuxDO</a><span>社区支持</span></li>
    </ul>
  </section>;
}

export function AboutPage({ api, notify, update, onCheck }: { api: ConsoleApi; notify: Notify; update: UpdateState; onCheck: () => void }) {
  const about = useResource(api.getAbout);
  return <div className="page about-page">
    <PageHeading title="关于与更新" />
    <div className="about-sections">
      {!!about.error && <Trouble retry={() => void about.refresh()}>{errorText(about.error, "读取运行环境失败。")}</Trouble>}
      {about.data && <AboutHero about={about.data} checking={update.loading} onCheck={onCheck} />}
      {!about.data && about.loading && <Busy>正在读取运行环境</Busy>}
      <UpdateStatus update={update} notify={notify} onCheck={onCheck} />
      {about.data && <div className="about-detail-grid">
        <Runtime about={about.data} /><Credits license={about.data.license} />
      </div>}
    </div>
  </div>;
}
