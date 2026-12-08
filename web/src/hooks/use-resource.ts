import { useCallback, useEffect, useRef, useState } from "react";

/** Keep the last confirmed read visible while revalidating it. A successful
 * mutation invalidates any read that started before that mutation settled.
 * Disabled resources stay idle until their first enabled render. */
export function useResource<T>(read: (signal: AbortSignal) => Promise<T>, enabled = true) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState<unknown>();
  const [loading, setLoading] = useState(true);
  const [updatedAt, setUpdatedAt] = useState<number>();
  const inFlight = useRef<AbortController>(null);

  const refresh = useCallback(async () => {
    if (!enabled) return;
    inFlight.current?.abort();
    const controller = new AbortController();
    inFlight.current = controller;
    setLoading(true);
    setError(undefined);
    try {
      const value = await read(controller.signal);
      if (controller.signal.aborted) return;
      setData(value);
      setUpdatedAt(Date.now());
    } catch (failure) {
      if (!controller.signal.aborted) setError(failure);
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, [enabled, read]);

  const update = useCallback((apply: (value: T | undefined) => T | undefined) => {
    inFlight.current?.abort();
    setLoading(false);
    setData(apply);
  }, []);

  useEffect(() => {
    void refresh();
    return () => inFlight.current?.abort();
  }, [refresh]);

  return { data, error, loading: enabled && loading, updatedAt, refresh, update };
}

export type Resource<T> = ReturnType<typeof useResource<T>>;
