import { useEffect, useRef, useState } from "react";

export type StreamState = "connecting" | "live" | "reconnecting";

type EventSourceOptions = {
  events?: readonly string[];
  onMessage?: (message: MessageEvent, type: string) => void;
  onOpen?: (reconnected: boolean) => void;
  onError?: () => void;
};

export function useEventSource(url: string | null, options: EventSourceOptions = {}): StreamState {
  const { events, onMessage, onOpen, onError } = options;
  const handlers = useRef({ onMessage, onOpen, onError });
  handlers.current = { onMessage, onOpen, onError };
  const [state, setState] = useState<StreamState>("connecting");

  useEffect(() => {
    if (!url) {
      setState("connecting");
      return;
    }
    let source: EventSource | undefined;
    let timer: number | undefined;
    let disposed = false;
    let opened = false;
    let delay = 2000;

    function closeSource() {
      if (!source) return;
      source.onopen = null;
      source.onmessage = null;
      source.onerror = null;
      source.close();
      source = undefined;
    }

    function schedule(ms: number) {
      if (disposed || timer !== undefined) return;
      timer = window.setTimeout(() => {
        timer = undefined;
        connect();
      }, ms);
    }

    function connect() {
      if (disposed) return;
      if (typeof navigator !== "undefined" && navigator.onLine === false) {
        setState("reconnecting");
        return;
      }
      closeSource();
      setState(opened ? "reconnecting" : "connecting");
      const current = new EventSource(url!);
      source = current;
      current.onopen = () => {
        if (disposed || current !== source) return;
        const reconnected = opened;
        opened = true;
        delay = 2000;
        setState("live");
        handlers.current.onOpen?.(reconnected);
      };
      current.onmessage = (event) => {
        if (!disposed && current === source) handlers.current.onMessage?.(event, "message");
      };
      for (const type of events ?? []) {
        current.addEventListener(type, (event) => {
          if (!disposed && current === source) {
            handlers.current.onMessage?.(event as MessageEvent, type);
          }
        });
      }
      current.onerror = () => {
        if (disposed || current !== source) return;
        setState("reconnecting");
        handlers.current.onError?.();
        if (current.readyState === EventSource.CLOSED) {
          closeSource();
          schedule(delay);
          delay = Math.min(delay * 2, 30_000);
        }
      };
    }

    function online() {
      if (disposed) return;
      clearTimeout(timer);
      timer = undefined;
      delay = 2000;
      closeSource();
      connect();
    }

    function offline() {
      if (disposed) return;
      clearTimeout(timer);
      timer = undefined;
      closeSource();
      setState("reconnecting");
    }

    window.addEventListener("online", online);
    window.addEventListener("offline", offline);
    connect();
    return () => {
      disposed = true;
      window.removeEventListener("online", online);
      window.removeEventListener("offline", offline);
      clearTimeout(timer);
      closeSource();
    };
  }, [url, events]);

  return state;
}
