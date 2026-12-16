import { useCallback, useEffect, useRef, useState } from "react";
import { ArrowLeft, LoaderCircle, RefreshCw, RotateCw, Type } from "lucide-react";
import { Button } from "@/components/motion/button/base";
import type { ConsoleApi } from "@/lib/api";
import {
  isPasteShortcut, keyMessage, screenPoint, SCREEN_HEIGHT, SCREEN_WIDTH, textMessage,
} from "@/lib/cdp-screen";

const reconnect = 1300;

export function CdpScreen({ api, ticket, grant, width = SCREEN_WIDTH, height = SCREEN_HEIGHT }: {
  api: ConsoleApi; ticket: string; grant: string; width?: number; height?: number;
}) {
  const frame = useRef<HTMLDivElement>(null);
  const image = useRef<HTMLImageElement>(null);
  const channel = useRef<WebSocket | undefined>(undefined);
  const lastMove = useRef(0);
  const [state, setState] = useState<"opening" | "connected" | "lost">("opening");
  const [text, setText] = useState("");
  const [textOpen, setTextOpen] = useState(false);
  const [attempt, setAttempt] = useState(0);

  const send = useCallback((message: object) => {
    const socket = channel.current;
    if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(message));
  }, []);

  useEffect(() => {
    let active = true;
    let timer = 0;
    let socket: WebSocket | undefined;
    setState("opening");

    async function open() {
      const reply = attempt === 0 ? { grant } : await api.loginScreen(ticket);
      if (!active) return;
      const address = new URL("/api/browser-login/screen", location.href);
      address.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      socket = new WebSocket(address);
      channel.current = socket;
      socket.addEventListener("open", () => { if (active) socket?.send(reply.grant); }, { once: true });
      // Match the VNC viewer: no endless spinner when the screencast never starts.
      timer = window.setTimeout(() => {
        if (!active) return;
        socket?.close();
        setState("lost");
      }, 15_000);
      socket.addEventListener("close", () => {
        if (!active) return;
        // A completed login closes the screen before the next status response.
        timer = window.setTimeout(() => { if (active) setState("lost"); }, reconnect);
      }, { once: true });
      socket.addEventListener("message", (event) => {
        if (!active || typeof event.data !== "string") return;
        try {
          const message = JSON.parse(event.data) as { type?: string; data?: string };
          if (message.type !== "frame" || !message.data || !image.current) return;
          window.clearTimeout(timer);
          setState("connected");
          image.current.src = `data:image/jpeg;base64,${message.data}`;
        } catch {
          // Ignore frames this console does not understand.
        }
      });
    }

    void open().catch(() => {
      if (active) setState("lost");
    });
    return () => {
      active = false;
      window.clearTimeout(timer);
      channel.current = undefined;
      socket?.close();
    };
  }, [api, ticket, grant, attempt]);

  useEffect(() => {
    const element = frame.current;
    if (!element) return;
    function wheel(event: WheelEvent) {
      event.preventDefault();
      if (!element) return;
      const point = screenPoint(event.clientX, event.clientY, element.getBoundingClientRect(), width, height);
      send({ type: "mouse", action: "wheel", ...point, deltaX: event.deltaX, deltaY: event.deltaY });
    }
    element.addEventListener("wheel", wheel, { passive: false });
    return () => element.removeEventListener("wheel", wheel);
  }, [send, width, height]);

  function pointer(event: React.PointerEvent<HTMLDivElement>) {
    const element = frame.current;
    if (!element) return;
    const point = screenPoint(event.clientX, event.clientY, element.getBoundingClientRect(), width, height);
    if (event.type === "pointermove") {
      const now = performance.now();
      if (now - lastMove.current < 33) return;
      lastMove.current = now;
      send({ type: "mouse", action: "move", ...point });
      return;
    }
    const button = event.button === 2 ? "right" : event.button === 1 ? "middle" : "left";
    send({
      type: "mouse", action: event.type === "pointerdown" ? "down" : "up", ...point, button,
      clickCount: Math.max(1, Math.min(3, event.detail || 1)),
    });
  }

  function key(event: React.KeyboardEvent<HTMLDivElement>, action: "down" | "up") {
    const modifiers = {
      altKey: event.altKey, ctrlKey: event.ctrlKey, metaKey: event.metaKey, shiftKey: event.shiftKey,
    };
    // Let Ctrl/Cmd+V through so the native paste event feeds onPaste below.
    if (isPasteShortcut({ ...modifiers, key: event.key })) return;
    const message = keyMessage({
      key: event.key, code: event.code, keyCode: event.keyCode, ...modifiers,
      isComposing: event.nativeEvent.isComposing,
    }, action);
    if (!message) return;
    // Keep Tab, arrows, Space and Backspace inside the remote page.
    event.preventDefault();
    send(message);
  }

  function submit() {
    const message = textMessage(text);
    setText("");
    if (message) send(message);
  }

  const connected = state === "connected";
  const disabled = !connected;
  return <div className="cdp-screen">
    <div className="cdp-screen-toolbar" role="toolbar" aria-label="登录画面操作">
      <Button variant="ghost" size="sm" disabled={disabled} aria-label="后退"
        onClick={() => send({ type: "nav", action: "back" })}>
        <ArrowLeft size={15} aria-hidden="true" />
      </Button>
      <Button variant="ghost" size="sm" disabled={disabled} aria-label="刷新页面"
        onClick={() => send({ type: "nav", action: "reload" })}>
        <RotateCw size={15} aria-hidden="true" />
      </Button>
      <Button variant="ghost" size="sm" aria-pressed={textOpen} aria-label="文本输入" disabled={disabled}
        onClick={() => setTextOpen((value) => !value)}>
        <Type size={15} aria-hidden="true" />文本输入
      </Button>
    </div>
    {textOpen && <div className="cdp-screen-text">
      <input value={text} aria-label="发送到登录画面" autoComplete="off" autoCapitalize="off"
        spellCheck={false} placeholder="输入文字、验证码或密码后发送"
        onChange={(event) => setText(event.target.value)}
        onKeyDown={(event) => {
          if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
          event.preventDefault();
          submit();
        }} />
      <Button variant="outline" size="sm" disabled={!text} onClick={submit}>发送</Button>
    </div>}
    <div className="cdp-screen-frame" ref={frame} role="group" aria-label="Muse 官网登录画面"
      tabIndex={0} onPointerDown={(event) => { frame.current?.focus(); pointer(event); }}
      onPointerMove={pointer} onPointerUp={pointer} onContextMenu={(event) => event.preventDefault()}
      onKeyDown={(event) => key(event, "down")} onKeyUp={(event) => key(event, "up")}
      onCompositionEnd={(event) => {
        const message = textMessage(event.data);
        if (message) send(message);
      }}
      onPaste={(event) => {
        const message = textMessage(event.clipboardData.getData("text"));
        if (!message) return;
        event.preventDefault();
        send(message);
      }}>
      <img ref={image} alt="" width={width} height={height} draggable={false} />
    </div>
    {state === "opening" && <div className="login-screen-status" role="status">
      <LoaderCircle size={17} className="motion-safe:animate-spin" />正在连接登录画面
    </div>}
    {state === "lost" && <div className="login-screen-status" role="status">
      登录画面已断开
      <Button size="sm" variant="outline" onClick={() => setAttempt((value) => value + 1)}>
        <RefreshCw size={15} />重新连接
      </Button>
    </div>}
  </div>;
}
