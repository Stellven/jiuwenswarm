import { useCallback, useEffect, useRef, useState } from 'react';
import { cockpitApi, type CockpitSnapshot } from './cockpitApi';
import { isSnapshotActive } from './cockpitModel';

export interface UseCockpitSnapshotResult {
  snapshot: CockpitSnapshot | null;
  loading: boolean;
  error: string | null;
  paused: boolean;
  setPaused: (next: boolean) => void;
  togglePaused: () => void;
  pollIntervalMs: number;
  lastUpdatedAt: number | null;
  refresh: () => Promise<void>;
}

const ACTIVE_POLL_MS = 2500;
const IDLE_POLL_MS = 6000;

export function useCockpitSnapshot(): UseCockpitSnapshotResult {
  const [snapshot, setSnapshot] = useState<CockpitSnapshot | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [paused, setPaused] = useState<boolean>(false);
  const [lastUpdatedAt, setLastUpdatedAt] = useState<number | null>(null);

  const inFlightRef = useRef<boolean>(false);
  const mountedRef = useRef<boolean>(true);

  const refresh = useCallback(async () => {
    if (inFlightRef.current) return;
    inFlightRef.current = true;
    try {
      const data = await cockpitApi.getSnapshot();
      if (!mountedRef.current) return;
      setSnapshot(data);
      setError(null);
      setLastUpdatedAt(Date.now());
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      inFlightRef.current = false;
      if (mountedRef.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    void refresh();
    return () => {
      mountedRef.current = false;
    };
  }, [refresh]);

  const active = isSnapshotActive(snapshot);
  const pollIntervalMs = active ? ACTIVE_POLL_MS : IDLE_POLL_MS;

  useEffect(() => {
    if (paused) return;
    const timer = window.setInterval(() => {
      void refresh();
    }, pollIntervalMs);
    return () => window.clearInterval(timer);
  }, [paused, pollIntervalMs, refresh]);

  const togglePaused = useCallback(() => {
    setPaused((prev) => !prev);
  }, []);

  return {
    snapshot,
    loading,
    error,
    paused,
    setPaused,
    togglePaused,
    pollIntervalMs,
    lastUpdatedAt,
    refresh,
  };
}
