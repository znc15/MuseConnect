import { useEffect, useRef, useState } from "react";
import { LoaderCircle, RefreshCw } from "lucide-react";
import type RFB from "@novnc/novnc";
import { Button } from "@/components/motion/button/base";
import { errorText, type ConsoleApi } from "@/lib/api";
import type { LoginScreenGrant } from "@/lib/contracts";
import { CdpScreen } from "./cdp-screen";

export function LoginScreen({ api, ticket }: { api: ConsoleApi; ticket: string }) {
  const [session, setSession] = useState<LoginScreenGrant>();
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [waiting, setWaiting] = useState(true);

  useEffect(() => {
    let active = true;
    setSession(undefined);
    setError("");
    setWaiting(true);
    api.loginScreen(ticket).then((value) => {
      if (active) setSession(value);
    }).catch((failure) => {
      if (!active) return;
      setWaiting(false);
      setError(errorText(failure, "登录窗口暂时无法打开，请重试。"));
    });
    return () => { active = false; };
  }, [api, ticket, retry]);

  if (session?.transport === "cdp") {
    return <div className="login-screen" data-transport="cdp">
      <CdpScreen api={api} ticket={ticket} grant={session.grant}
        width={session.width} height={session.height} />
    </div>;
  }
  return <div className="login-screen" data-transport={session ? "vnc" : "opening"}>
    {session
      ? <VncScreen key={retry} grant={session.grant} password={session.vnc_password}
        onRetry={() => setRetry((value) => value + 1)} />
      : <>
        <div className="login-screen-view" aria-hidden="true" />
        <div className="login-screen-status" role="status">
          {waiting ? <>
            <LoaderCircle size={17} className="motion-safe:animate-spin" />正在连接登录窗口
          </> : <>
            {error}
            <Button size="sm" variant="outline" onClick={() => setRetry((value) => value + 1)}>
              <RefreshCw size={15} />重新连接
            </Button>
          </>}
        </div>
      </>}
  </div>;
}

function VncScreen({ grant, password, onRetry }: {
  grant: string; password?: string; onRetry: () => void;
}) {
  const host = useRef<HTMLDivElement>(null);
  const [state, setState] = useState<"opening" | "connected" | "lost" | "denied">("opening");

  useEffect(() => {
    const target = host.current;
    if (!target) return;
    let active = true;
    let denied = false;
    let client: RFB | undefined;
    let socket: WebSocket | undefined;
    let timer = 0;

    const lost = () => {
      if (!active || denied) return;
      window.clearTimeout(timer);
      // A successful login closes the screen before the next status response.
      timer = window.setTimeout(() => { if (active) setState("lost"); }, 1300);
    };

    async function attach(view: HTMLDivElement) {
      // Lazy by contract: the CDP screen must never pull the VNC client chunk.
      const { default: Viewer } = await import("@novnc/novnc");
      if (!active) return;
      const address = new URL("/api/browser-login/screen", location.href);
      address.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      const channel = new WebSocket(address);
      socket = channel;
      channel.addEventListener("open", () => { if (active) channel.send(grant); }, { once: true });
      channel.addEventListener("close", lost, { once: true });
      client = new Viewer(view, channel, password ? { credentials: { password } } : undefined);
      client.background = "var(--sage-3)";
      client.scaleViewport = true;
      client.showDotCursor = true;
      client.addEventListener("connect", () => {
        window.clearTimeout(timer);
        if (active) setState("connected");
      });
      const reject = () => {
        denied = true;
        if (active) setState("denied");
        client?.disconnect();
      };
      client.addEventListener("credentialsrequired", reject);
      client.addEventListener("securityfailure", reject);
      timer = window.setTimeout(() => { client?.disconnect(); lost(); }, 15_000);
    }

    void attach(target).catch(lost);
    return () => {
      active = false;
      window.clearTimeout(timer);
      client?.disconnect();
      socket?.close();
      target.replaceChildren();
    };
  }, [grant, password]);

  return <>
    <div className="login-screen-view" ref={host} role="group" aria-label="Muse 官网登录窗口" />
    {state !== "connected" && <div className="login-screen-status" role="status">
      {state === "lost" || state === "denied" ? <>
        {state === "denied" ? "VNC 密码校验失败，请检查网页登录设置" : "登录窗口已断开"}
        <Button size="sm" variant="outline" onClick={onRetry}>
          <RefreshCw size={15} />重新连接
        </Button>
      </> : <><LoaderCircle size={17} className="motion-safe:animate-spin" />正在连接登录窗口</>}
    </div>}
  </>;
}
