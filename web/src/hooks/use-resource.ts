import { useCallback, useEffect, useRef, useState } from "react";

/** Keep the last confirmed read visible while revalidating it. A successful
 * mutation invalidates any read that started before that mutation settled. */
export function useResource<T>(read: (signal: AbortSignal) => Promise<T>) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState<unknown>();
  const [loading, setLoading] = useState(true);
  const [updatedAt, setUpdatedAt] = useState<number>();
  const inFlight = useRef<AbortController>(null);

  const refresh = useCallback(async () => {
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
  }, [read]);

  const update = useCallback((apply: (value: T | undefined) => T | undefined) => {
    inFlight.current?.abort();
    setLoading(false);
    setData(apply);
  }, []);

  useEffect(() => {
    void refresh();
    return () => inFlight.current?.abort();
  }, [refresh]);

  return { data, error, loading, updatedAt, refresh, update };
}

export type Resource<T> = ReturnType<typeof useResource<T>>;
