import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  TRACK_B_DEMO_STAGE_MS,
  TRACK_B_STORAGE_KEY,
  buildInstantTrackBArtifact,
  buildInstantTrackBDemoRun,
  createTrackBClient,
  getBrowserDefaultTrackBApiBase,
  isTrackBRunActive,
  normalizeApiBase,
  projectTrackBDemoProgress,
  type CreateTrackBRunInput,
  type TrackBArtifactContent,
  type TrackBEvent,
  type TrackBPreflight,
  type TrackBRun,
} from './trackBApi';

const MAX_LOG_LINES_PER_RUN = 600;

export interface UseTrackBRunsResult {
  apiBase: string;
  setApiBase: (nextBase: string) => void;
  online: boolean;
  error: string | null;
  preflight: TrackBPreflight | null;
  preflightLoading: boolean;
  runs: TrackBRun[];
  selectedRunId: string | null;
  selectedRun: TrackBRun | null;
  selectedLogs: TrackBEvent[];
  activeCount: number;
  launching: boolean;
  refreshPreflight: () => Promise<void>;
  refreshRuns: () => Promise<void>;
  selectRun: (runId: string) => void;
  launchRun: (input: CreateTrackBRunInput) => Promise<TrackBRun | null>;
  launchDemoRun: (input: CreateTrackBRunInput) => TrackBRun;
  cancelRun: (runId: string) => Promise<void>;
  fetchArtifact: (runId: string, filename: string) => Promise<TrackBArtifactContent>;
}

/**
 * Persistent Track B state & multi-run SSE hook mounted in CockpitShell.
 * Switching tabs between Track A and Track B never tears down active SSE streams.
 */
export function useTrackBRuns(isTabVisible: boolean): UseTrackBRunsResult {
  const [apiBase, setApiBaseState] = useState<string>(() => getBrowserDefaultTrackBApiBase());
  const [online, setOnline] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [preflight, setPreflight] = useState<TrackBPreflight | null>(null);
  const [preflightLoading, setPreflightLoading] = useState<boolean>(false);
  const [runs, setRuns] = useState<TrackBRun[]>([]);
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null);
  const [logsByRun, setLogsByRun] = useState<Record<string, TrackBEvent[]>>({});
  const [launching, setLaunching] = useState<boolean>(false);

  const client = useMemo(() => createTrackBClient(apiBase), [apiBase]);
  const streamsRef = useRef<Map<string, EventSource>>(new Map());
  const lastSeqRef = useRef<Map<string, number>>(new Map());
  const hydratedRef = useRef<Set<string>>(new Set());
  const mountedRef = useRef<boolean>(true);
  const preflightLoadedRef = useRef<boolean>(false);
  const localDemoRunsRef = useRef<Map<string, { run: TrackBRun; sourceRunId: string | null }>>(new Map());
  const localDemoRafsRef = useRef<Map<string, number>>(new Map());

  const closeAllStreams = useCallback(() => {
    for (const es of streamsRef.current.values()) {
      es.close();
    }
    streamsRef.current.clear();
    for (const rafId of localDemoRafsRef.current.values()) {
      cancelAnimationFrame(rafId);
    }
    localDemoRafsRef.current.clear();
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      closeAllStreams();
    };
  }, [closeAllStreams]);

  const setApiBase = useCallback(
    (nextBase: string) => {
      const cleaned = normalizeApiBase(nextBase);
      if (!cleaned) return;
      closeAllStreams();
      lastSeqRef.current.clear();
      hydratedRef.current.clear();
      preflightLoadedRef.current = false;
      try {
        window.localStorage.setItem(TRACK_B_STORAGE_KEY, cleaned);
      } catch {
        // Ignore storage errors
      }
      setApiBaseState(cleaned);
    },
    [closeAllStreams],
  );

  const refreshRuns = useCallback(async () => {
    try {
      const list = await client.listRuns();
      if (!mountedRef.current) return;
      setOnline(true);
      setError(null);
      const localDemos = Array.from(localDemoRunsRef.current.values()).map((x) => x.run);
      const merged = [...localDemos, ...list.filter((r) => !localDemoRunsRef.current.has(r.run_id))];
      setRuns(merged);
      setSelectedRunId((prev) => {
        if (prev && merged.some((r) => r.run_id === prev)) return prev;
        return merged[0]?.run_id ?? null;
      });
    } catch (err) {
      if (!mountedRef.current) return;
      setOnline(false);
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [client]);

  const refreshPreflight = useCallback(async () => {
    setPreflightLoading(true);
    try {
      const pf = await client.getPreflight();
      if (!mountedRef.current) return;
      setPreflight(pf);
      setOnline(true);
      setError(null);
      preflightLoadedRef.current = true;
    } catch (err) {
      if (!mountedRef.current) return;
      setOnline(false);
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setPreflightLoading(false);
    }
  }, [client]);

  const refreshSingleRun = useCallback(
    async (runId: string) => {
      try {
        const detail = await client.getRun(runId);
        if (!mountedRef.current) return;
        setRuns((prev) => {
          const exists = prev.some((r) => r.run_id === runId);
          if (!exists) return [detail, ...prev];
          return prev.map((r) => (r.run_id === runId ? { ...r, ...detail } : r));
        });
        if (detail.events && detail.events.length > 0) {
          const tail = detail.events.slice(-MAX_LOG_LINES_PER_RUN);
          lastSeqRef.current.set(runId, tail[tail.length - 1].seq);
          setLogsByRun((prev) => {
            const cur = prev[runId];
            if (cur && cur.length >= tail.length && cur[cur.length - 1]?.seq >= tail[tail.length - 1].seq) {
              return prev;
            }
            return { ...prev, [runId]: tail };
          });
        }
        hydratedRef.current.add(runId);
      } catch {
        // Keep existing state on transient error
      }
    },
    [client],
  );

  // Initial lightweight discovery so top-nav badge shows active runs immediately
  useEffect(() => {
    void refreshRuns();
  }, [refreshRuns]);

  // Run SSH preflight automatically the first time Track B tab is opened
  useEffect(() => {
    if (isTabVisible && !preflightLoadedRef.current) {
      void refreshPreflight();
      void refreshRuns();
    }
  }, [isTabVisible, refreshPreflight, refreshRuns]);

  // Hydrate events for selected completed/historical run on demand
  useEffect(() => {
    if (!selectedRunId || !online) return;
    if (!hydratedRef.current.has(selectedRunId)) {
      void refreshSingleRun(selectedRunId);
    }
  }, [online, refreshSingleRun, selectedRunId]);

  // Maintain independent live SSE streams for EVERY active run concurrently
  useEffect(() => {
    if (!online || typeof EventSource === 'undefined') return;

    const activeIds = new Set(
      runs
        .filter((r) => isTrackBRunActive(r.status) && !localDemoRunsRef.current.has(r.run_id))
        .map((r) => r.run_id),
    );

    // Close streams for runs that are no longer active
    for (const [rid, es] of Array.from(streamsRef.current.entries())) {
      if (!activeIds.has(rid)) {
        es.close();
        streamsRef.current.delete(rid);
      }
    }

    // Open SSE stream for each newly active run
    for (const runId of activeIds) {
      if (streamsRef.current.has(runId)) continue;
      const afterSeq = lastSeqRef.current.get(runId) ?? 0;
      const es = new EventSource(client.eventsUrl(runId, afterSeq));
      streamsRef.current.set(runId, es);

      const handleEvent = (raw: MessageEvent) => {
        try {
          const ev = JSON.parse(raw.data) as TrackBEvent;
          if (!ev || typeof ev.seq !== 'number') return;
          const prevSeq = lastSeqRef.current.get(runId) ?? 0;
          if (ev.seq <= prevSeq) return;
          lastSeqRef.current.set(runId, ev.seq);

          setLogsByRun((prev) => {
            const cur = prev[runId] ?? [];
            const next = [...cur, ev];
            return {
              ...prev,
              [runId]: next.length > MAX_LOG_LINES_PER_RUN ? next.slice(-MAX_LOG_LINES_PER_RUN) : next,
            };
          });

          if (ev.event_type === 'stage_status' || ev.event_type === 'run_finished' || ev.event_type === 'cancelled') {
            void refreshSingleRun(runId);
          }
        } catch {
          // Ignore malformed keepalive frames
        }
      };

      for (const evType of ['run_created', 'stage_status', 'log', 'run_finished', 'cancelled']) {
        es.addEventListener(evType, handleEvent as EventListener);
      }
      es.addEventListener('done', () => {
        es.close();
        streamsRef.current.delete(runId);
        void refreshSingleRun(runId);
        void refreshRuns();
      });
      es.onerror = () => {
        // EventSource auto-reconnects unless closed; refresh state cleanly
        void refreshSingleRun(runId);
      };
    }
  }, [client, online, refreshRuns, refreshSingleRun, runs]);

  const launchRun = useCallback(
    async (input: CreateTrackBRunInput): Promise<TrackBRun | null> => {
      setLaunching(true);
      try {
        const created = await client.createRun(input);
        if (!mountedRef.current) return null;
        setRuns((prev) => [created, ...prev.filter((r) => r.run_id !== created.run_id)]);
        setSelectedRunId(created.run_id);
        setOnline(true);
        setError(null);
        return created;
      } catch (err) {
        if (!mountedRef.current) return null;
        setError(err instanceof Error ? err.message : String(err));
        return null;
      } finally {
        if (mountedRef.current) setLaunching(false);
      }
    },
    [client],
  );

  const launchDemoRun = useCallback(
    (input: CreateTrackBRunInput): TrackBRun => {
      const templateRun =
        runs.find((r) => !localDemoRunsRef.current.has(r.run_id) && r.status === 'completed' && Boolean(r.report)) ??
        null;
      const { run: fullRun, events: fullEvents, sourceRunId } = buildInstantTrackBDemoRun({
        repoUrl: input.repo_url,
        synthesisMode: input.synthesis_mode || 'guided_x86',
        modelFilename: input.model_filename || 'Qwen2.5-1.5B-Instruct-Q4_K_M.gguf',
        useCachedRepo: input.use_cached_repo ?? true,
        templateRun,
      });

      const initial = projectTrackBDemoProgress(fullRun, fullEvents, 0, TRACK_B_DEMO_STAGE_MS);
      localDemoRunsRef.current.set(fullRun.run_id, { run: initial.run, sourceRunId });
      hydratedRef.current.add(fullRun.run_id);
      setLogsByRun((prev) => ({ ...prev, [fullRun.run_id]: initial.events }));
      setRuns((prev) => [initial.run, ...prev.filter((r) => r.run_id !== fullRun.run_id)]);
      setSelectedRunId(fullRun.run_id);

      const startTs = performance.now();
      let lastPaint = 0;

      const step = (now: number) => {
        if (!mountedRef.current || !localDemoRunsRef.current.has(fullRun.run_id)) {
          localDemoRafsRef.current.delete(fullRun.run_id);
          return;
        }
        const elapsed = now - startTs;
        const proj = projectTrackBDemoProgress(fullRun, fullEvents, elapsed, TRACK_B_DEMO_STAGE_MS);

        if (proj.finished || now - lastPaint >= 60) {
          lastPaint = now;
          localDemoRunsRef.current.set(fullRun.run_id, { run: proj.run, sourceRunId });
          setRuns((prev) => prev.map((r) => (r.run_id === fullRun.run_id ? proj.run : r)));
          setLogsByRun((prev) => ({ ...prev, [fullRun.run_id]: proj.events }));
        }

        if (proj.finished) {
          localDemoRafsRef.current.delete(fullRun.run_id);
          return;
        }
        const rafId = requestAnimationFrame(step);
        localDemoRafsRef.current.set(fullRun.run_id, rafId);
      };

      const firstRaf = requestAnimationFrame(step);
      localDemoRafsRef.current.set(fullRun.run_id, firstRaf);
      return initial.run;
    },
    [runs],
  );

  const cancelRun = useCallback(
    async (runId: string) => {
      const localEntry = localDemoRunsRef.current.get(runId);
      if (localEntry) {
        const rafId = localDemoRafsRef.current.get(runId);
        if (rafId !== undefined) {
          cancelAnimationFrame(rafId);
          localDemoRafsRef.current.delete(runId);
        }
        const cancelled: TrackBRun = {
          ...localEntry.run,
          status: 'cancelled',
          outcome: 'cancelled',
          stages: localEntry.run.stages.map((st) =>
            st.status === 'running' ? { ...st, status: 'cancelled' } : st,
          ),
        };
        localDemoRunsRef.current.set(runId, { ...localEntry, run: cancelled });
        setRuns((prev) => prev.map((r) => (r.run_id === runId ? cancelled : r)));
        return;
      }
      await client.cancelRun(runId);
      await refreshSingleRun(runId);
      await refreshRuns();
    },
    [client, refreshRuns, refreshSingleRun],
  );

  const fetchArtifact = useCallback(
    async (runId: string, filename: string): Promise<TrackBArtifactContent> => {
      const localEntry = localDemoRunsRef.current.get(runId);
      if (localEntry) {
        if (localEntry.sourceRunId) {
          try {
            const realArt = await client.getArtifact(localEntry.sourceRunId, filename);
            return { ...realArt, run_id: runId };
          } catch {
            // Fall through to synthesized instant artifact
          }
        }
        return buildInstantTrackBArtifact(localEntry.run, filename);
      }
      return client.getArtifact(runId, filename);
    },
    [client],
  );

  const selectedRun = useMemo(
    () => runs.find((r) => r.run_id === selectedRunId) ?? runs[0] ?? null,
    [runs, selectedRunId],
  );

  const selectedLogs = useMemo(
    () => (selectedRun ? logsByRun[selectedRun.run_id] ?? [] : []),
    [logsByRun, selectedRun],
  );

  const activeCount = useMemo(
    () => runs.filter((r) => isTrackBRunActive(r.status)).length,
    [runs],
  );

  return {
    apiBase,
    setApiBase,
    online,
    error,
    preflight,
    preflightLoading,
    runs,
    selectedRunId: selectedRun?.run_id ?? null,
    selectedRun,
    selectedLogs,
    activeCount,
    launching,
    refreshPreflight,
    refreshRuns,
    selectRun: setSelectedRunId,
    launchRun,
    launchDemoRun,
    cancelRun,
    fetchArtifact,
  };
}
