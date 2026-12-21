import { useCallback, useEffect, useRef, useState } from "react";
import { useEventSource, type StreamState } from "@/hooks/use-event-source";
import { errorText, type ConsoleApi } from "@/lib/api";
import type { ActivityEvent, SessionId } from "@/lib/contracts";

export type { StreamState };
const LIVE_FEED_LIMIT = 30;
const LIVE_EVENT_TYPES = ["activity"] as const;

export const sessionKey = (id: SessionId) => id === null ? "main" : `side:${id}`;

export function activityKey(event: ActivityEvent) {
  return event.id === null
    ? JSON.stringify([event.created_at, event.kind, event.level, event.title, event.detail, event.channel, event.session_id])
    : `${event.id}:${event.created_at}`;
}

function mergeEvents(history: ActivityEvent[], live: ActivityEvent[]) {
  const unique = new Map<string, ActivityEvent>();
  for (const event of [...history, ...live]) unique.set(activityKey(event), event);
  return [...unique.values()].sort((a, b) =>
    Date.parse(b.created_at) - Date.parse(a.created_at) || (b.id ?? 0) - (a.id ?? 0),
  ).slice(0, LIVE_FEED_LIMIT);
}

export function useLiveActivity(
  api: ConsoleApi,
  onActivity: (event: ActivityEvent) => void,
  onReconnect: () => void,
) {
  const [events, setEvents] = useState<ActivityEvent[]>([]);
  const [historyLoading, setHistoryLoading] = useState(true);
  const [historyError, setHistoryError] = useState("");
  const [reconnects, setReconnects] = useState(0);
  const [sessionRevision, setSessionRevision] = useState(0);
  const [chatCursors, setChatCursors] = useState<Record<string, string>>({});
  const controllerRef = useRef<AbortController | undefined>(undefined);
  const bufferedRef = useRef<ActivityEvent[] | null>(null);
  const historyRequestedRef = useRef(false);
  const callbacksRef = useRef({ onActivity, onReconnect });
  callbacksRef.current = { onActivity, onReconnect };

  const loadHistory = useCallback(() => {
    historyRequestedRef.current = true;
    controllerRef.current?.abort();
    const current = new AbortController();
    controllerRef.current = current;
    const receivedDuringRead: ActivityEvent[] = [];
    bufferedRef.current = receivedDuringRead;
    setHistoryLoading(true);
    setHistoryError("");
    void api.activities(current.signal, LIVE_FEED_LIMIT).then(
      (history) => {
        if (!current.signal.aborted) setEvents(mergeEvents(history, receivedDuringRead));
      },
      (error: unknown) => {
        if (!current.signal.aborted) setHistoryError(errorText(error, "读取历史日志失败。"));
      },
    ).finally(() => {
      if (!current.signal.aborted) {
        bufferedRef.current = null;
        setHistoryLoading(false);
      }
    });
  }, [api]);

  const reloadHistory = useRef<() => void>(() => {});
  reloadHistory.current = loadHistory;

  const state = useEventSource(api.eventsUrl(), {
    events: LIVE_EVENT_TYPES,
    onOpen: (reconnected) => {
      loadHistory();
      if (reconnected) {
        setReconnects((count) => count + 1);
        setSessionRevision((revision) => revision + 1);
        callbacksRef.current.onReconnect();
      }
    },
    onError: () => {
      if (!historyRequestedRef.current) loadHistory();
    },
    onMessage: (message, type) => {
      if (type !== "activity" || typeof message.data !== "string") return;
      let event: ActivityEvent;
      try {
        event = JSON.parse(message.data) as ActivityEvent;
      } catch {
        return;
      }
      if (!event || typeof event.created_at !== "string" || typeof event.title !== "string") return;
      const buffered = bufferedRef.current;
      if (buffered) {
        buffered.push(event);
        if (buffered.length > LIVE_FEED_LIMIT) buffered.shift();
      }
      setEvents((previous) => mergeEvents([event], previous));
      if (event.kind === "session") setSessionRevision((revision) => revision + 1);
      if (
        event.kind === "push"
        || event.kind === "message"
        || event.metadata?.code === "CREDENTIAL_SUBMITTED"
      ) {
        setChatCursors((previous) => ({ ...previous, [sessionKey(event.session_id)]: activityKey(event) }));
      }
      callbacksRef.current.onActivity(event);
    },
  });

  useEffect(() => () => {
    controllerRef.current?.abort();
    reloadHistory.current = () => {};
  }, []);

  return { events, state, historyLoading, historyError, reconnects, sessionRevision, chatCursors, reloadHistory };
}
