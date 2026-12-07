import type { ReactNode } from "react";
import { AlertCircle, LoaderCircle, Radio, RefreshCw } from "lucide-react";
import { motion } from "motion/react";
import { AnimatedBadge, type AnimatedBadgeStatus } from "@/components/motion/animated-badge";
import { Button } from "@/components/motion/button/base";
import type { ToastInput } from "@/components/motion/animated-toast-stack";
import type { StreamState } from "@/hooks/use-live-activity";
import { cn } from "@/lib/utils";

export type Notify = (toast: ToastInput) => void;

export function Mark({ className }: { className?: string }) {
  return <img className={cn("brand-mark", className)} src="/muse-connect.svg" width="36" height="36" alt="" />;
}

export function PageHeading({ title, children }: { title: string; children?: ReactNode }) {
  return <header className="page-heading">
    <h1>{title}</h1>
    {children && <div className="page-actions">{children}</div>}
  </header>;
}

export function Badge({ children, tone = "neutral" }: { children: ReactNode; tone?: AnimatedBadgeStatus }) {
  return <AnimatedBadge size="sm" status={tone} data-status={tone} className="status-badge">{children}</AnimatedBadge>;
}

export function StreamIndicator({ state }: { state: StreamState }) {
  return (
    <span className="stream-indicator" data-live={state === "live"} aria-live="polite">
      <span className="stream-dot"><span /></span>
      {state === "live" ? "实时连接" : state === "connecting" ? "正在连接" : "正在重连"}
    </span>
  );
}

export function Trouble({ children, retry }: { children: ReactNode; retry?: () => void }) {
  return (
    <div className="trouble" role="alert">
      <AlertCircle size={17} aria-hidden="true" />
      <span>{children}</span>
      {retry && <Button size="sm" variant="ghost" onClick={retry}><RefreshCw size={14} />重试</Button>}
    </div>
  );
}

export function Busy({ children }: { children: ReactNode }) {
  return (
    <div className="busy-state" role="status">
      <LoaderCircle className="motion-safe:animate-spin" size={18} aria-hidden="true" />
      {children}
    </div>
  );
}

export function EmptyState({
  icon, title, children,
}: { icon?: ReactNode; title: string; children?: ReactNode }) {
  return (
    <div className="empty-state">
      <span className="empty-icon">{icon ?? <Radio size={22} />}</span>
      <h2>{title}</h2>
      {children && <div className="empty-detail">{children}</div>}
    </div>
  );
}

export function GateCard({ children }: { children: ReactNode }) {
  return (
    <div className="gate-layout">
      <motion.section className="gate-card" initial={{ opacity: 0, transform: "translateY(6px)" }}
        animate={{ opacity: 1, transform: "translateY(0px)" }} transition={{ duration: 0.24 }}
        aria-labelledby="gate-title">
        <Mark className="gate-mark" />
        <h1 id="gate-title">MuseConnect 控制台</h1>
        {children}
      </motion.section>
    </div>
  );
}

