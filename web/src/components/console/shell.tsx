import { useEffect, useState, type MouseEvent, type ReactNode } from "react";
import {
  Activity, BellRing, ChevronRight, Compass, KeyRound, LayoutGrid, LogOut, Menu, MessageSquare,
  Monitor, Moon, Network, ShieldCheck, SquareTerminal, Sun,
} from "lucide-react";
import { motion } from "motion/react";
import { Button } from "@/components/motion/button/base";
import { Sheet, SheetContent, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import type { StreamState } from "@/hooks/use-live-activity";
import type { Theme } from "@/hooks/use-theme";
import { Mark, StreamIndicator } from "./primitives";

const pages = [
  { id: "overview", path: "/", title: "总览", icon: LayoutGrid },
  { id: "chat", path: "/chat", title: "对话台", icon: MessageSquare },
  { id: "info", path: "/info", title: "信息查询", icon: Compass },
  { id: "acp", path: "/acp", title: "ACP 接入", icon: SquareTerminal },
  { id: "push", path: "/push", title: "主动推送", icon: BellRing },
  { id: "cookie", path: "/cookie", title: "Cookie 凭证", icon: KeyRound },
  { id: "proxy", path: "/proxy", title: "网络代理", icon: Network },
  { id: "approvals", path: "/approvals", title: "人工审批", icon: ShieldCheck },
  { id: "activity", path: "/activity", title: "实时日志", icon: Activity },
] as const;
type Page = typeof pages[number]["id"];

function readPage(): Page {
  const path = location.pathname.replace(/\/$/, "") || "/";
  return pages.find((page) => page.path === path)?.id ?? "overview";
}

export function usePage() {
  const [page, setPage] = useState(readPage);
  useEffect(() => {
    const read = () => setPage(readPage());
    addEventListener("popstate", read);
    return () => removeEventListener("popstate", read);
  }, []);
  useEffect(() => {
    document.title = `${pages.find(({ id }) => id === page)?.title} | MuseConnect 控制台`;
  }, [page]);
  return {
    page,
    go: (next: Page) => {
      const target = pages.find(({ id }) => id === next);
      if (!target || target.path === location.pathname) return;
      history.pushState(null, "", target.path);
      setPage(next);
    },
  };
}

const themeOptions = [
  { id: "light", label: "浅色主题", icon: Sun },
  { id: "dark", label: "深色主题", icon: Moon },
  { id: "system", label: "跟随系统", icon: Monitor },
] as const;

interface ShellProps {
  children: ReactNode;
  page: Page;
  go: (next: Page) => void;
  stream: StreamState;
  pending?: number;
  version: string;
  theme: Theme;
  setTheme: (theme: Theme) => void;
  onLogout?: () => void;
}

export function Shell({
  children, page, go, stream, pending, version, theme, setTheme, onLogout,
}: ShellProps) {
  const [drawer, setDrawer] = useState(false);
  const pageTitle = pages.find(({ id }) => id === page)?.title;
  // Release the mobile dialog and its focus trap when the full nav returns.
  useEffect(() => {
    const desktop = matchMedia("(min-width: 900px)");
    const closeOnDesktop = () => { if (desktop.matches) setDrawer(false); };
    desktop.addEventListener("change", closeOnDesktop);
    return () => desktop.removeEventListener("change", closeOnDesktop);
  }, []);

  function navigate(event: MouseEvent<HTMLAnchorElement>, id: Page) {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    go(id);
    setDrawer(false);
  }

  const sidebar = (scope: string) => (
    <>
      <a href="/" className="wordmark" onClick={(event) => navigate(event, "overview")}>
        <Mark />
        <span>MuseConnect<span className="wordmark-subtitle">控制台</span></span>
      </a>
      <nav className="main-nav" aria-label="控制台导航">
        {pages.map(({ id, path, icon: Icon, title }) => (
          <a key={id} href={path} onClick={(event) => navigate(event, id)} aria-current={id === page ? "page" : undefined}>
            {id === page && <motion.span className="nav-selection" layoutId={`nav-selection-${scope}`}
              transition={{ type: "spring", stiffness: 420, damping: 36 }} />}
            <Icon size={17} strokeWidth={1.75} aria-hidden="true" />
            <span>{title}</span>
            {id === "approvals" && !!pending && <span className="nav-count" aria-label={`${pending} 条待审批`}>{pending}</span>}
          </a>
        ))}
      </nav>
      <div className="nav-footer">
        <div className="theme-control" role="group" aria-label="界面主题">
          {themeOptions.map(({ id, label, icon: Icon }) => (
            <Button key={id} variant="ghost" size="icon" aria-label={label} aria-pressed={theme === id} title={label}
              onClick={() => setTheme(id)} className="theme-option">
              <Icon size={16} />
            </Button>
          ))}
        </div>
        {onLogout && <Button variant="ghost" size="sm" className="logout" onClick={onLogout}><LogOut size={16} />退出登录</Button>}
      </div>
    </>
  );

  return (
    <div className="app-shell">
      <a className="skip-link" href="#workspace">跳到工作区</a>
      <aside className="sidebar desktop-sidebar">{sidebar("desktop")}</aside>
      <div className="workspace">
        <header className="topbar">
          <div className="topbar-start">
            <Sheet open={drawer} onOpenChange={setDrawer}>
              <SheetTrigger asChild>
                <Button variant="ghost" size="icon" className="mobile-menu" aria-label="打开导航">
                  <Menu size={20} />
                </Button>
              </SheetTrigger>
              <SheetContent side="left" className="sidebar nav-drawer" aria-describedby={undefined}>
                <SheetTitle className="sr-only">控制台导航</SheetTitle>
                {sidebar("mobile")}
              </SheetContent>
            </Sheet>
            <span className="breadcrumb-root">控制台</span>
            <ChevronRight className="breadcrumb-divider" size={13} aria-hidden="true" />
            <span className="breadcrumb-page">{pageTitle}</span>
          </div>
          <div className="topbar-end">
            <StreamIndicator state={stream} />
            <span className="version" aria-label={`版本 ${version}`}>v{version}</span>
          </div>
        </header>
        <main className="workspace-main" id="workspace" tabIndex={-1}>{children}</main>
      </div>
    </div>
  );
}
