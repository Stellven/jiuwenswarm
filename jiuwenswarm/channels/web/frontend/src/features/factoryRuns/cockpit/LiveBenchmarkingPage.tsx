import { useEffect, useMemo, useState, type KeyboardEvent } from 'react';
import { FileText } from 'lucide-react';
import { cockpitApi, type BenchmarkDimensionKey, type BenchmarkProvenance,
  type CockpitModelCatalogPayload, type CockpitSnapshot, type LiveBenchmarkPoint } from './cockpitApi';
import {
  ANY_MODEL_SCOPE,
  availableModelsForHardwareProfile,
  benchmarkSourceLabel,
  benchmarkWaveLabel,
  bestWaveBenchmark,
  defaultModelForHardwareProfile,
  matchesBenchmarkScope,
  resolveHardwareModelProfile,
  scopedLabSeries,
  DUAL_ROOFLINE_BOUNDS,
  HARDWARE_MODEL_PROFILES,
  ROOFLINE_STRATUM_META,
  computeDualLogLogRoofline,
  computeWaveDualLogLogRoofline,
  dualLogX,
  dualLogYTtft,
  dualLogYThroughput,
  formatRooflineSubstitution,
  activeContinuousCampaign,
  type ResolvedHardwareContext,
  type CockpitArtifactKind,
  type DualRooflinePoint,
  type HardwareProfileId,
  type RooflineStratum,
  type WaveRooflinePoint,
} from './cockpitModel';
import {
  REPO_FACTORY_ROOFLINE_SPEC,
  REPO_FACTORY_ROOFLINE_TOK_S,
  computeRepoFactoryBenchmark,
  type TrackBRun,
} from './trackB/trackBApi';
import { CdrWaveCarryoverPanel } from './CdrWaveCarryoverPanel';
import { CdrMatrixInspectorPanel } from './CdrMatrixInspectorPanel';
import { HillClimbTrajectoryPanel } from './HillClimbTrajectoryPanel';
import { KernelProfileCard } from './KernelProfileCard';
import { RooflineCallout } from './RooflineCallout';

export type BenchmarkFocusDim = 'all' | BenchmarkDimensionKey | 'repo_factory' | 'q4_k_m' | 'q2_k' | RooflineStratum;

interface LiveBenchmarkingPageProps {
  snapshot: CockpitSnapshot | null;
  focusDim: BenchmarkFocusDim;
  resolvedHw: ResolvedHardwareContext;
  onChangeProfile: (profile: HardwareProfileId) => void;
  selectedCycleIndex: number | null;
  trackBRuns?: TrackBRun[];
  trackBOnline?: boolean;
  trackBApiBase?: string;
  onChangeFocusDim: (dim: BenchmarkFocusDim) => void;
  onSelectCycle: (seriesIdx: number) => void;
  onOpenArtifact: (kind: CockpitArtifactKind, point?: LiveBenchmarkPoint) => void;
  onOpenTrackB?: () => void;
  onOpenWaveIntake?: () => void;
}

type DualTooltipState =
  | {
      mode: 'spark';
      pane: 'throughput' | 'ttft';
      node: DualRooflinePoint;
    }
  | {
      mode: 'wave';
      pane: 'throughput' | 'ttft';
      node: WaveRooflinePoint;
    };

// NVIDIA Nsight Compute standard log10 decade ticks (1% = 0.01 -> 10% = 0.1 -> 100% = 1)
const LOG_X_TICKS: Array<{ val: number; label: string; major?: boolean }> = [
  { val: 0.01, label: '0.01', major: true },
  { val: 0.02, label: '', major: false },
  { val: 0.05, label: '', major: false },
  { val: 0.1, label: '0.1', major: true },
  { val: 0.2, label: '', major: false },
  { val: 0.5, label: '', major: false },
  { val: 1, label: '1', major: true },
  { val: 2, label: '', major: false },
  { val: 5, label: '', major: false },
  { val: 10, label: '10', major: true },
];

const LOG_Y_THR_TICKS: Array<{ val: number; label: string; major?: boolean }> = [
  { val: 1, label: '100%', major: true },
  { val: 0.5, label: '50%', major: false },
  { val: 0.2, label: '20%', major: false },
  { val: 0.1, label: '10%', major: true },
  { val: 0.05, label: '5%', major: false },
  { val: 0.02, label: '2%', major: false },
  { val: 0.01, label: '1%', major: true },
];

const LOG_Y_TTFT_TICKS: Array<{ val: number; label: string; major?: boolean }> = [
  { val: 100, label: '≥100×', major: true },
  { val: 50, label: '50×', major: false },
  { val: 20, label: '20×', major: false },
  { val: 10, label: '10×', major: true },
  { val: 5, label: '5×', major: false },
  { val: 2, label: '2×', major: false },
  { val: 1, label: '≤1×', major: true },
];

const CORE_DERIVE_DIMS: Array<'decode' | 'ttft'> = ['decode', 'ttft'];

function observationDetails(provenance?: BenchmarkProvenance): string {
  if (!provenance) return benchmarkSourceLabel();
  return [benchmarkSourceLabel(provenance), provenance.statistic ?? provenance.aggregation,
    provenance.workload ?? provenance.request, provenance.recorded_at?.slice(0, 10),
    provenance.receipt, provenance.report_pointer].filter(Boolean).join(' · ');
}

function sameTimingScope(from?: BenchmarkProvenance, to?: BenchmarkProvenance): boolean {
  const workload = from?.workload ?? from?.request;
  const statistic = from?.statistic ?? from?.aggregation;
  return Boolean(workload && statistic && workload === (to?.workload ?? to?.request)
    && statistic === (to?.statistic ?? to?.aggregation));
}

function measuredSources(sources: Array<BenchmarkProvenance | undefined>): string {
  return [...new Set(sources.map(benchmarkSourceLabel))].join(' / ');
}

function readableWavePoints(
  points: WaveRooflinePoint[],
  pane: 'throughput' | 'ttft',
  featured: (point: WaveRooflinePoint) => boolean,
  winner: WaveRooflinePoint | null,
): WaveRooflinePoint[] {
  const cells = new Map<string, WaveRooflinePoint>();
  const foreground: WaveRooflinePoint[] = [];
  for (const point of points) {
    const x = pane === 'ttft' ? point.ttftX : point.decodeX;
    const y = pane === 'ttft' ? point.ttftY : point.decodeY;
    if (x === null || y === null) continue;
    if (featured(point)) {
      if (point !== winner) foreground.push(point);
      continue;
    }
    // Preserve separate shapes and count all observations in the summary.
    cells.set(`${point.quantKey}:${Math.floor(x / 7)}:${Math.floor(y / 7)}`, point);
  }
  return [...cells.values(), ...foreground, ...(winner && (pane !== 'ttft' || winner.ttftX !== null) ? [winner] : [])];
}

function pointKeys(event: KeyboardEvent<SVGGElement>, activate: () => void, dismiss: () => void) {
  if (event.key === 'Escape') dismiss();
  if (['ArrowRight', 'ArrowDown', 'ArrowLeft', 'ArrowUp'].includes(event.key)) {
    const marker = event.currentTarget;
    const marks = Array.from(marker.ownerSVGElement?.querySelectorAll<SVGGElement>('[data-roofline-marker]') ?? []);
    const offset = event.key === 'ArrowRight' || event.key === 'ArrowDown' ? 1 : -1;
    const next = marks.at((marks.indexOf(marker) + offset + marks.length) % marks.length);
    if (next) {
      event.preventDefault();
      next.focus();
    }
  }
  if (event.key === 'Enter' || event.key === ' ') {
    event.preventDefault();
    activate();
  }
}

function renderStratumMarker(
  shape: 'circle' | 'square' | 'triangle' | 'hollow',
  cx: number,
  cy: number,
  r: number,
  fill: string,
  stroke: string,
) {
  if (shape === 'square') {
    return (
      <rect
        x={cx - r}
        y={cy - r}
        width={r * 2}
        height={r * 2}
        rx={1.5}
        fill={fill}
        stroke={stroke}
        strokeWidth="1.8"
      />
    );
  }
  if (shape === 'triangle') {
    return (
      <polygon
        points={`${cx},${cy - r - 1} ${cx + r + 1},${cy + r} ${cx - r - 1},${cy + r}`}
        fill={fill}
        stroke={stroke}
        strokeWidth="1.8"
      />
    );
  }
  if (shape === 'hollow') {
    return <circle cx={cx} cy={cy} r={r} fill="#ffffff" stroke={fill} strokeWidth="2" />;
  }
  return <circle cx={cx} cy={cy} r={r} fill={fill} stroke={stroke} strokeWidth="1.8" />;
}

export function LiveBenchmarkingPage({
  snapshot,
  focusDim,
  resolvedHw,
  onChangeProfile,
  selectedCycleIndex,
  trackBRuns = [],
  trackBOnline = false,
  trackBApiBase,
  onChangeFocusDim,
  onSelectCycle,
  onOpenArtifact,
  onOpenTrackB,
  onOpenWaveIntake,
}: LiveBenchmarkingPageProps) {
  const [expandedRoofline, setExpandedRoofline] = useState<Record<'decode' | 'ttft' | 'repo_factory', boolean>>({
    decode: false,
    ttft: false,
    repo_factory: false,
  });
  const [highlight, setHighlight] = useState<DualTooltipState | null>(null);
  const [modelCatalog, setModelCatalog] = useState<CockpitModelCatalogPayload | null>(null);
  const [modelSelectionByProfile, setModelSelectionByProfile] = useState<
    Partial<Record<HardwareProfileId, string>>
  >({});

  const baseProfileId = resolvedHw.profile.id;
  const requestedModel = modelSelectionByProfile[baseProfileId] ?? null;

  useEffect(() => {
    const ctrl = new AbortController();
    cockpitApi
      .getModels(ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted) setModelCatalog(data);
      })
      .catch(() => {
        // Offline environments without /models retain static hardware profile labels
      });
    return () => ctrl.abort();
  }, []);

  const activeProfile = useMemo(
    () =>
      resolveHardwareModelProfile(baseProfileId, {
        model: requestedModel ?? resolvedHw.profile.model,
        catalog: modelCatalog,
      }),
    [baseProfileId, modelCatalog, requestedModel, resolvedHw.profile.model],
  );

  const availableModels = useMemo(() => {
    const list = availableModelsForHardwareProfile(snapshot, activeProfile.id, modelCatalog);
    if (
      activeProfile.model !== ANY_MODEL_SCOPE &&
      !list.some((name) => name.toLowerCase() === activeProfile.model.toLowerCase())
    ) {
      return [activeProfile.model, ...list];
    }
    return list;
  }, [activeProfile.id, activeProfile.model, modelCatalog, snapshot]);

  const activeCatalogModels = useMemo(() => {
    if (!modelCatalog?.models?.length) return [];
    return modelCatalog.models.filter(
      (m) => m.compatible_targets.length === 0 || m.compatible_targets.includes(activeProfile.id),
    );
  }, [modelCatalog, activeProfile.id]);
  const isBluezoneSm89 = activeProfile.id === 'bluezone-sm89';
  const campaign = activeContinuousCampaign(snapshot);
  const continuousRunLabel = campaign
    ? `Running iter ${campaign.current_iteration}/${campaign.iterations_k}`
    : 'Start Continuous Run →';
  const kernelProfile = snapshot?.kernel_profile;
  const activeKernelProfile = kernelProfile &&
    kernelProfile.provenance?.target_profile === activeProfile.id
    ? kernelProfile : undefined;

  const repoBench = useMemo(() => computeRepoFactoryBenchmark(trackBRuns), [trackBRuns]);
  const bench = snapshot?.live_benchmark;
  const series = useMemo(() => bench?.series ?? [], [bench?.series]);
  const cdrWaves = snapshot?.cdr_waves;
  const useWavePlot = isBluezoneSm89;
  const sparkSeries = useMemo(
    () => scopedLabSeries(snapshot, isBluezoneSm89 ? HARDWARE_MODEL_PROFILES['spark-gb10'] : activeProfile),
    [snapshot, isBluezoneSm89, activeProfile],
  );
  const ledgerSeries = useWavePlot ? scopedLabSeries(snapshot, activeProfile) : sparkSeries;
  const dualGeom = useMemo(() => computeDualLogLogRoofline(sparkSeries), [sparkSeries]);
  const waveGeom = useMemo(
    () => computeWaveDualLogLogRoofline(cdrWaves?.waves ?? [], activeProfile),
    [cdrWaves?.waves, activeProfile],
  );
  const unknownScopeCount = series.filter((point) => point.measured && (!point.target_profile || !point.model)).length
    + (cdrWaves?.waves ?? []).filter((wave) => wave.target_profile === 'unknown' || wave.model === 'unknown').length;

  // Spark stratum filtering
  const activeStratumFilter: RooflineStratum | null =
    focusDim === 'iq2_xs' || focusDim === 'mxfp4' || focusDim === 'smoke' || focusDim === 'other'
      ? focusDim
      : null;

  const visibleSparkPoints = useMemo(() => {
    if (!activeStratumFilter) return dualGeom.points;
    return dualGeom.points.filter((p) => p.stratum === activeStratumFilter);
  }, [activeStratumFilter, dualGeom.points]);

  const visibleSparkArrows = useMemo(() => {
    if (!activeStratumFilter) return dualGeom.matchedArrows;
    return dualGeom.matchedArrows.filter((a) => a.stratum === activeStratumFilter);
  }, [activeStratumFilter, dualGeom.matchedArrows]);

  const waveQuantFilter = focusDim === 'q4_k_m' || focusDim === 'q2_k' ? focusDim.toUpperCase() : null;
  const visibleWaveArrows = useMemo(() => {
    if (focusDim === 'smoke') return [];
    return waveGeom.matchedArrows.filter((arrow) => !waveQuantFilter || arrow.quantKey === waveQuantFilter);
  }, [focusDim, waveGeom.matchedArrows, waveQuantFilter]);
  const visibleWavePoints = useMemo(() => waveGeom.points.filter((point) => {
    if (waveQuantFilter) return point.quantKey === waveQuantFilter;
    if (focusDim === 'smoke') {
      return point.candidate.control || /smoke|ref(?:erence)?/i.test(point.quantKey);
    }
    return true;
  }), [focusDim, waveGeom.points, waveQuantFilter]);

  const pointByCycle = useMemo(() => {
    const m = new Map<number, DualRooflinePoint>();
    for (const p of dualGeom.points) m.set(p.point.cycle, p);
    return m;
  }, [dualGeom.points]);

  const latestSpark = visibleSparkPoints[visibleSparkPoints.length - 1] ?? null;
  const bestWavePoint = useMemo(
    () => bestWaveBenchmark(visibleWavePoints, (point) => point.candidate), [visibleWavePoints],
  );
  const isWaveStock = (node: WaveRooflinePoint) => visibleWaveArrows.some(({ from }) => from === node);
  const isWaveHighlight = (node: WaveRooflinePoint) =>
    node === bestWavePoint || node.isPareto ||
    (focusDim === 'smoke' && node.candidate.control) ||
    isWaveStock(node);
  const plottedWavePoints = readableWavePoints(visibleWavePoints, 'throughput', isWaveHighlight, bestWavePoint);
  const plottedWaveTtftPoints = readableWavePoints(visibleWavePoints, 'ttft', isWaveHighlight, bestWavePoint);
  const waveTtftObservations = visibleWavePoints.filter((point) => point.ttftNormLatency !== null);
  const sparkDecodePoints = visibleSparkPoints.filter((point) => point.decodeRawTokS !== null);
  const sparkTtftPoints = visibleSparkPoints.filter((point) => point.ttftNormLatency !== null);
  const sparkCallout = sparkDecodePoints.at(-1);
  const sparkTtftCallout = sparkTtftPoints.at(-1);
  const hovered = highlight && (highlight.mode === 'wave'
    ? useWavePlot && visibleWavePoints.includes(highlight.node)
    : !useWavePlot && visibleSparkPoints.includes(highlight.node)) ? highlight : null;
  const isSparkHighlight = (node: DualRooflinePoint) =>
    node === sparkCallout || node === sparkTtftCallout || node.isPareto || node.isBaseline || selectedCycleIndex === node.seriesIndex;
  const plottedSparkPoints = [...visibleSparkPoints].sort((a, b) =>
    Number(isSparkHighlight(a)) - Number(isSparkHighlight(b)) || Number(a === sparkCallout) - Number(b === sparkCallout),
  );

  const paretoCount = useMemo(
    () =>
      useWavePlot
        ? visibleWavePoints.filter((p) => p.isPareto).length
        : visibleSparkPoints.filter((p) => p.isPareto).length,
    [useWavePlot, visibleSparkPoints, visibleWavePoints],
  );

  const toggleRooflineCalc = (key: 'decode' | 'ttft' | 'repo_factory') => {
    setExpandedRoofline((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const dismissPoint = () => setHighlight(null);

  // Active metrics for top cards & 4-gate promotion strip (100% data-driven from activeProfile!)
  const selectedSpark = selectedCycleIndex !== null ? pointByCycle.get(series[selectedCycleIndex]?.cycle) : undefined;
  const activeDual = selectedSpark && visibleSparkPoints.includes(selectedSpark) ? selectedSpark : latestSpark;
  const decodeDim = activeDual?.point.dimensions.decode;
  const ttftDim = activeDual?.point.dimensions.ttft;
  const memDim = activeDual?.point.dimensions.mem;
  const qualDim = activeDual?.point.dimensions.quality;
  const activeSparkArrow =
    (activeDual && dualGeom.matchedArrows.find((arrow) => arrow.to === activeDual)) ??
    null;

  // Derived display values switching cleanly between bluezone-sm89 (Granite) & spark-gb10 (MiMo)
  const primaryDecodeDisplay = useWavePlot
    ? bestWavePoint?.candidate.decode_tok_s !== null && bestWavePoint?.candidate.decode_tok_s !== undefined
      ? `${bestWavePoint.candidate.decode_tok_s.toFixed(2)} tok/s`
      : '—'
    : decodeDim?.measured
      ? decodeDim.raw_display
      : '—';
  const primaryDecodeRatioText = useWavePlot
    ? bestWavePoint
      ? `${bestWavePoint.decodeNormThr.toFixed(2)}× ${bestWavePoint.quantKey} roof`
      : 'awaiting wave'
    : activeDual?.decodeRawTokS != null
      ? `${activeDual.decodeNormThr.toFixed(2)}× ceiling`
      : 'Unavailable';
  const primaryDecodeBarPct = useWavePlot
    ? bestWavePoint
      ? Math.min(100, bestWavePoint.decodeNormThr * 100)
      : 0
    : decodeDim?.measured && decodeDim.pct !== null
      ? decodeDim.pct
      : 0;

  const ttftRatio = (useWavePlot ? bestWavePoint?.ttftNormLatency : activeDual?.ttftNormLatency) ?? null;
  const primaryTtftDisplay = ttftRatio === null ? 'Unavailable'
    : useWavePlot ? `${bestWavePoint!.candidate.ttft_ms!.toFixed(2)} ms` : ttftDim!.raw_display;
  const primaryTtftFloorRatioText = ttftRatio === null ? 'No client timing' : `${ttftRatio.toFixed(2)}× modeled floor`;
  const primaryTtftBarPct = ttftRatio === null ? null : Math.min(100, 100 / ttftRatio);

  const gate3Candidate = bestWavePoint?.candidate;
  const gate3Memory = gate3Candidate?.vram_peak_mib ?? null;
  const gate3Ttft = ttftRatio !== null ? gate3Candidate?.ttft_ms ?? null : null;
  const gate3OverCap = useWavePlot ? gate3Memory !== null && gate3Memory > activeProfile.memoryCapValue
    : memDim?.guard_failed;
  const gate3HasEvidence = (useWavePlot ? gate3Memory !== null : memDim?.measured) && ttftRatio !== null;
  const gate3Verdict = gate3OverCap ? 'FAIL' : gate3HasEvidence ? 'PASS' : 'UNMEASURED';
  const waveSource = gate3Candidate?.benchmark_provenance;
  const stock = gate3Candidate?.stock_comparison;
  const profileHint = cdrWaves?.active_profile;
  const profileSource = profileHint && matchesBenchmarkScope(profileHint, activeProfile)
    ? profileHint.source
    : requestedModel !== null
      ? 'user_model_selector'
      : resolvedHw.detectedFrom;
  const activeModelDisplay = activeProfile.model === ANY_MODEL_SCOPE ? 'All Models' : activeProfile.model;
  const decodeCeilingSummary = useMemo(() => {
    const entries = Object.entries(activeProfile.quantCeilings);
    if (isBluezoneSm89 && entries.length >= 2) {
      return `${activeProfile.id} · ${entries.slice(0, 2).map(([q, spec]) => `${q}: ${spec.ceilingRangeLabel}`).join(' · ')}`;
    }
    return `${activeProfile.id} · Ref ceiling ${activeProfile.defaultDecodeCeilingTokS} tok/s · Feasible below red roof`;
  }, [activeProfile, isBluezoneSm89]);
  const profileWave = cdrWaves?.waves.find((wave) => profileSource === `wave:${wave.wave_id}`);
  const profileReceipt = profileWave?.files.includes('wave-handoff.json') ? 'wave-handoff.json' : undefined;
  const decodeSources = useWavePlot
    ? measuredSources(visibleWavePoints.map((point) => point.candidate.benchmark_provenance))
    : measuredSources(sparkDecodePoints.map((point) => point.point.dimensions.decode.provenance));
  const ttftSources = useWavePlot
    ? measuredSources(waveTtftObservations.map((point) => point.candidate.ttft_provenance))
    : measuredSources(sparkTtftPoints.map((point) => point.point.dimensions.ttft.provenance));

  const correctness = useWavePlot
    ? bestWavePoint?.candidate.parity === false || bestWavePoint?.candidate.stage1 === false
      ? 'FAIL' : bestWavePoint?.candidate.parity === true && bestWavePoint.candidate.stage1 === true ? 'PASS' : 'UNMEASURED'
    : qualDim?.measured ? qualDim.guard_failed ? 'FAIL' : 'PASS' : 'UNMEASURED';

  const { width, height, plotLeft, plotRight, plotTop, plotBottom } = DUAL_ROOFLINE_BOUNDS;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-live-benchmarking">
      {/* Data-Driven Hardware & Model Profile Selector Bar (Issue #250 — Zero Hardcoded Fallback) */}
      <div className="ck-guard-strip" data-testid="hardware-profile-bar">
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <strong style={{ fontSize: 10.8, letterSpacing: '0.03em', color: '#0f172a', textTransform: 'uppercase' }}>
            Active Hardware &amp; Model Profile:
          </strong>
          {(['bluezone-sm89', 'spark-gb10'] as const).map((pid) => {
            const prof = HARDWARE_MODEL_PROFILES[pid];
            const isActive = activeProfile.id === pid;
            const hasData = pid === 'bluezone-sm89' ? resolvedHw.hasBluezoneWaves : resolvedHw.hasSparkSeries;
            const modelText = isActive
              ? activeModelDisplay
              : defaultModelForHardwareProfile(snapshot, pid);
            return (
              <button
                key={pid}
                type="button"
                className={`ck-sub-btn ${isActive ? 'on-l1' : ''}`}
                style={{ fontSize: 10.8, padding: '3px 10px' }}
                onClick={() => onChangeProfile(pid)}
                aria-pressed={isActive}
                data-testid={`factory-runs-benchmark-profile-${pid}`}
              >
                {prof.shortName} · {modelText}
                {hasData ? ' ●' : ''}
              </button>
            );
          })}
          <select
            aria-label="Benchmark model scope"
            className="ck-sub-btn ck-mono"
            style={{ fontSize: 10.6, padding: '3px 8px', maxWidth: 220 }}
            value={activeProfile.model}
            onChange={(event) => {
              const nextModel = event.target.value;
              setModelSelectionByProfile((prev) => ({
                ...prev,
                [activeProfile.id]: nextModel,
              }));
            }}
            data-testid="factory-runs-benchmark-model-select"
          >
            <option value={ANY_MODEL_SCOPE}>All models</option>
            {availableModels.map((modelName) => (
              <option key={modelName} value={modelName}>
                {modelName}
              </option>
            ))}
          </select>
          {activeCatalogModels.length > 0 && (
            <span
              className="ck-pill ck-pill-l2 ck-mono"
              style={{ fontSize: 10 }}
              data-testid="hardware-profile-catalog-models"
              title={activeCatalogModels.map((m) => `${m.label} (${m.architecture})`).join(', ')}
            >
              Catalog ({activeCatalogModels.length}): {activeCatalogModels.slice(0, 3).map((m) => m.label).join(' · ')}
              {activeCatalogModels.length > 3 ? ` +${activeCatalogModels.length - 3}` : ''}
            </span>
          )}
          {profileWave && profileReceipt ? (
            <a className="ck-pill ck-pill-muted ck-mono" data-testid="factory-runs-hardware-profile-source"
              href={cockpitApi.waveArtifactUrl(profileWave.wave_id, profileReceipt)} target="_blank" rel="noreferrer">
              Hardware profile source · {benchmarkWaveLabel(profileWave.wave_id, profileWave.label)}
            </a>
          ) : (
            <span className="ck-pill ck-pill-muted ck-mono" data-testid="factory-runs-hardware-profile-source">
              Hardware profile source · {profileWave?.label ?? profileSource}
            </span>
          )}
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <span className="ck-mono" style={{ fontSize: 10.4, color: '#334155' }}>
            {activeProfile.bandwidthUnitNote} · {activeProfile.memoryGuardLabel}
          </span>
          {onOpenWaveIntake && (
            <button
              type="button"
              className="ck-btn ck-btn-l2"
              style={{ padding: '3px 10px', fontSize: 10.5 }}
              onClick={onOpenWaveIntake}
              data-testid="factory-runs-benchmark-continuous-run"
            >
              {continuousRunLabel}
            </button>
          )}
        </div>
      </div>

      <div className="ck-benchmark-source" data-testid="factory-runs-benchmark-metric-source">
        {useWavePlot && bestWavePoint && waveSource?.receipt && waveSource.row != null ? (
          <>
            <a href={cockpitApi.waveArtifactUrl(bestWavePoint.waveId, waveSource.receipt, waveSource.row)}
              target="_blank" rel="noreferrer" className="ck-pill ck-pill-l2"
              data-testid="factory-runs-benchmark-source-row">
              {benchmarkSourceLabel(waveSource)} · {benchmarkWaveLabel(bestWavePoint.waveId, bestWavePoint.waveLabel)} · {gate3Candidate!.id} · row {waveSource.row + 1}
            </a>
            {gate3Candidate!.gpu != null && <span>GPU {gate3Candidate!.gpu}</span>}
            {stock && (
              <a href={cockpitApi.waveArtifactUrl(bestWavePoint.waveId, waveSource.receipt, stock.row)}
                target="_blank" rel="noreferrer" data-testid="factory-runs-benchmark-stock-source">
                Same-GPU stock · {stock.decode_tok_s.toFixed(2)} tok/s
              </a>
            )}
          </>
        ) : !useWavePlot && activeDual ? (
          <button type="button" className="ck-src-btn ck-src-btn-l2" data-testid="factory-runs-benchmark-source-lab"
            onClick={() => onOpenArtifact('lab_report', activeDual.point)}>
            {benchmarkSourceLabel(decodeDim?.measured ? decodeDim.provenance : ttftDim?.provenance)}
            {' · '}{activeDual.point.lab_request_id ?? activeDual.point.generation_label}
          </button>
        ) : <span>Benchmark source unavailable for this selection</span>}
      </div>

      {/* Top 3 Independent Metric Cards (No Single Composite Score Hiding Tradeoffs) */}
      <div className="ck-kpi-grid-3" data-testid="benchmark-scorecards">
        {/* 1. Primary Objective: Useful Decode Throughput */}
        <div
          className="ck-kpi-card"
          style={{
            borderTop: '3px solid #b91c1c',
            ...(focusDim === 'decode' ? { boxShadow: '0 0 0 2px #b91c1c35', background: '#fef2f2' } : {}),
          }}
          data-testid="scorecard-decode"
        >
          <button
            type="button"
            className="ck-scorecard-focus"
            aria-pressed={focusDim === 'decode'}
            onClick={() => onChangeFocusDim(focusDim === 'decode' ? 'all' : 'decode')}
            data-testid="factory-runs-scorecard-focus-decode"
          >
            <div className="ck-kpi-top">
              <span>1. PRIMARY OBJECTIVE · USEFUL DECODE</span>
              <span className="ck-mono" style={{ color: '#b91c1c', fontWeight: 750 }}>
                {primaryDecodeRatioText}
              </span>
            </div>
            <div className="ck-kpi-val" style={{ fontSize: 21, color: '#991b1b' }}>
              {primaryDecodeDisplay}{' '}
              <span style={{ fontSize: 11.5, fontWeight: 650, color: '#64748b' }}>
                {useWavePlot && bestWavePoint?.candidate.speedup_x
                  ? `(${bestWavePoint.candidate.speedup_x.toFixed(3)}× vs stock)`
                  : '(R ≤ min(P_ref/C, B_ref·J))'}
              </span>
            </div>
            <span className="ck-bar-track-full">
              <span className="ck-bar-fill" style={{ width: `${primaryDecodeBarPct}%`, background: '#b91c1c' }} />
            </span>
          </button>
          <div className="ck-roof-foot">
            <span className="ck-kpi-sub" style={{ fontSize: 10.2 }}>
              {decodeCeilingSummary}
            </span>
            <button
              type="button"
              className={`ck-roof-toggle-btn ${expandedRoofline.decode ? 'open' : ''}`}
              onClick={(e) => {
                e.stopPropagation();
                toggleRooflineCalc('decode');
              }}
              data-testid="roofline-derive-decode"
            >
              {expandedRoofline.decode ? '▴ Hide' : '▾ Derive'}
            </button>
          </div>
        </div>

        {/* 2. Latency Lower Bound: Client TTFT */}
        <div
          className="ck-kpi-card"
          style={{
            borderTop: '3px solid #1d4ed8',
            ...(focusDim === 'ttft' ? { boxShadow: '0 0 0 2px #1d4ed835', background: '#eff6ff' } : {}),
          }}
          data-testid="scorecard-ttft"
        >
          <button
            type="button"
            className="ck-scorecard-focus"
            aria-pressed={focusDim === 'ttft'}
            onClick={() => onChangeFocusDim(focusDim === 'ttft' ? 'all' : 'ttft')}
            data-testid="factory-runs-scorecard-focus-ttft"
          >
            <div className="ck-kpi-top">
              <span>2. LATENCY LOWER BOUND · CLIENT TTFT</span>
              <span className="ck-mono" style={{ color: '#1d4ed8', fontWeight: 750 }}>
                {primaryTtftFloorRatioText}
              </span>
            </div>
            <div className="ck-kpi-val" style={{ fontSize: 21, color: '#1e40af' }}>
              {primaryTtftDisplay}{' '}
              <span style={{ fontSize: 11.5, fontWeight: 650, color: '#64748b' }}>
                (lower is better · floor {activeProfile.ttftFloorMs} ms)
              </span>
            </div>
            {primaryTtftBarPct !== null && (
              <span className="ck-bar-track-full">
                <span className="ck-bar-fill" style={{ width: `${primaryTtftBarPct}%`, background: '#1d4ed8' }} />
              </span>
            )}
          </button>
          <div className="ck-roof-foot">
            <span className="ck-kpi-sub" style={{ fontSize: 10.2 }}>
              Right Log-Log Plot · T_TTFT ≥ max(F/P_ref, D/B_ref) · Feasible above blue
            </span>
            <button
              type="button"
              className={`ck-roof-toggle-btn ${expandedRoofline.ttft ? 'open' : ''}`}
              onClick={(e) => {
                e.stopPropagation();
                toggleRooflineCalc('ttft');
              }}
              data-testid="roofline-derive-ttft"
            >
              {expandedRoofline.ttft ? '▴ Hide' : '▾ Derive'}
            </button>
          </div>
        </div>

        {/* 3. Separate Hardware Ceiling: Track B Repo Factory (:18400 x86_64 DDR5) */}
        {(() => {
          const rf = repoBench.latest;
          const isRepoFocus = focusDim === 'repo_factory';
          const col = REPO_FACTORY_ROOFLINE_SPEC.color;
          return (
            <div
              className="ck-kpi-card"
              style={{
                borderTop: `3px solid ${col}`,
                ...(isRepoFocus ? { boxShadow: `0 0 0 2px ${col}40`, background: '#f0fdfa' } : {}),
              }}
              data-testid="scorecard-repo_factory"
            >
              <button
                type="button"
                className="ck-scorecard-focus"
                aria-pressed={isRepoFocus}
                onClick={() => onChangeFocusDim(isRepoFocus ? 'all' : 'repo_factory')}
                data-testid="factory-runs-scorecard-focus-repo-factory"
              >
                <div className="ck-kpi-top">
                  <span>3. TRACK B · REPO FACTORY (x86_64)</span>
                  <span className="ck-mono" style={{ color: !rf ? '#d97706' : '#0f766e', fontWeight: 750 }}>
                    {repoBench.activeRunning
                      ? '● running'
                      : rf
                        ? `${(rf.decodeTokS / REPO_FACTORY_ROOFLINE_TOK_S).toFixed(2)}× DDR5`
                        : trackBOnline
                          ? 'no runs'
                          : ':18400 offline'}
                  </span>
                </div>
                <div className="ck-kpi-val" style={{ fontSize: 21, color: col }}>
                  {rf ? `${rf.decodeTokS.toFixed(1)} tok/s` : '—'}{' '}
                  <span style={{ fontSize: 11.5, fontWeight: 650, color: '#64748b' }}>
                    ({rf?.ttftMs !== null && rf?.ttftMs !== undefined ? `${rf.ttftMs.toFixed(0)} ms TTFT` : 'Awaiting Track B'})
                  </span>
                </div>
                <span className="ck-bar-track-full">
                  <span
                    className="ck-bar-fill"
                    style={{
                      width: `${rf ? rf.pct : 0}%`,
                      background: rf && !rf.guardPassed ? '#dc2626' : col,
                    }}
                  />
                </span>
              </button>
              <div className="ck-roof-foot">
                <span className="ck-kpi-sub" style={{ fontSize: 10.2 }}>
                  Separate x86 CPU DDR5 ceiling ({REPO_FACTORY_ROOFLINE_TOK_S.toFixed(1)} tok/s · never GPU fallback)
                </span>
                <button
                  type="button"
                  className={`ck-roof-toggle-btn ${expandedRoofline.repo_factory ? 'open' : ''}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    toggleRooflineCalc('repo_factory');
                  }}
                  data-testid="roofline-derive-repo_factory"
                >
                  {expandedRoofline.repo_factory ? '▴ Hide' : '▾ Derive'}
                </button>
              </div>
            </div>
          );
        })()}
      </div>

      {/* 4 Independent Promotion Gates (Data-Driven by Active Hardware Profile) */}
      <div className="ck-gates-grid" data-testid="promotion-gates-strip">
        <div className={`ck-gate-box ${correctness === 'PASS' ? 'is-pass' : correctness === 'FAIL' ? 'is-fail' : 'is-inconclusive'}`}>
          <div style={{ display: 'flex', justifyContent: 'space-between', fontWeight: 800, color: '#0f172a' }}>
            <span>Gate 1 · Correctness</span>
            <span className="ck-mono">{correctness}</span>
          </div>
          <span style={{ color: '#475569' }}>Stage 1 activation, greedy parity, zero NaN/crash</span>
        </div>

        <div
          className={`ck-gate-box ${useWavePlot && (gate3Candidate?.ci95?.[0] ?? 0) > 1.05
            ? 'is-pass' : 'is-inconclusive'}`}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', fontWeight: 800, color: '#0f172a' }}>
            <span>Gate 2 · Performance</span>
            <span className="ck-mono" style={{ color: '#0f172a' }}>
              {useWavePlot
                ? bestWavePoint?.candidate.speedup_x
                  ? `${bestWavePoint.candidate.speedup_x.toFixed(3)}× vs stock`
                  : 'PENDING'
                : activeSparkArrow?.decodeSpeedupRatio
                  ? `${activeSparkArrow.decodeSpeedupRatio.toFixed(2)}× vs base`
                  : 'NEED PAIR'}
            </span>
          </div>
          <span style={{ color: '#475569' }}>Useful-decode 95% CI &gt; 1.05×; no stratum drop &gt; 5%</span>
        </div>

        <div
          className={`ck-gate-box ${gate3Verdict === 'PASS' ? 'is-pass' : gate3Verdict === 'FAIL' ? 'is-fail' : 'is-inconclusive'}`}
          data-testid="factory-runs-latency-memory-gate"
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', fontWeight: 800, color: '#0f172a' }}>
            <span>Gate 3 · Latency &amp; Memory</span>
            <span className="ck-mono">{gate3Verdict === 'PASS' ? 'PASS ✓' : gate3Verdict}</span>
          </div>
          <span style={{ color: '#475569' }}>
            {useWavePlot
              ? `${gate3Ttft === null ? 'Client TTFT unavailable' : `${gate3Ttft.toFixed(2)} ms TTFT`} · ${gate3Memory === null ? 'VRAM unmeasured' : `${gate3Memory.toLocaleString()} MiB peak`}`
              : `${primaryTtftDisplay} client TTFT · ${memDim?.measured ? memDim.raw_display : 'Memory unavailable'}`}
          </span>
          <span style={{ color: '#475569' }}>{activeProfile.memoryGuardLabel}</span>
        </div>

        <div
          className={`ck-gate-box ${
            useWavePlot
              ? bestWavePoint?.candidate.parity === true
                ? 'is-pass'
                : 'is-inconclusive'
              : !qualDim?.measured
                ? 'is-inconclusive'
                : qualDim.guard_failed
                  ? 'is-fail'
                  : 'is-pass'
          }`}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', fontWeight: 800, color: '#0f172a' }}>
            <span>Gate 4 · Quality &amp; Pareto</span>
            <span className="ck-mono" style={{ color: '#92400e' }}>
              {useWavePlot
                ? `${bestWavePoint?.candidate.parity === true ? 'PARITY PASS' : 'CHECK'} · ${paretoCount} Pareto`
                : `${qualDim?.measured ? qualDim.raw_display : 'INCONCLUSIVE'} · ${paretoCount} Pareto`}
            </span>
          </div>
          <span style={{ color: '#475569' }}>Independent non-inferiority ≤ 1 pt; keep Pareto frontier</span>
        </div>
      </div>

      {/* Expandable Roofline Derivation Panels (Data-Driven by Active Hardware Profile!) */}
      {expandedRoofline.repo_factory && (
        <div
          className="ck-roof-panel"
          style={{ borderLeft: `4px solid ${REPO_FACTORY_ROOFLINE_SPEC.color}` }}
          data-testid="roofline-panel-repo_factory"
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span
                className="ck-pill"
                style={{
                  background: REPO_FACTORY_ROOFLINE_SPEC.soft,
                  color: REPO_FACTORY_ROOFLINE_SPEC.color,
                  borderColor: REPO_FACTORY_ROOFLINE_SPEC.border,
                }}
              >
                TRACK B · x86 DDR5
              </span>
              <strong style={{ fontSize: 13, color: '#0f172a' }}>{REPO_FACTORY_ROOFLINE_SPEC.shortTitle}</strong>
            </div>
            <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
              {onOpenTrackB && (
                <button type="button" className="ck-src-btn ck-src-btn-l2" onClick={onOpenTrackB}>
                  <span>Open Track B Tab →</span>
                </button>
              )}
              <button type="button" className="ck-roof-toggle-btn open" onClick={() => toggleRooflineCalc('repo_factory')}>
                ✕ Collapse
              </button>
            </div>
          </div>
          <div className="ck-roof-panel-grid" style={{ marginTop: 8 }}>
            <div className="ck-roof-box">
              <div className="ck-roof-box-title" style={{ color: REPO_FACTORY_ROOFLINE_SPEC.color }}>
                <span>1. Physical Inputs (x86 Host)</span>
                <span className="ck-mono">{repoBench.latest?.hostname ?? 'tpcbluezone2'}</span>
              </div>
              {REPO_FACTORY_ROOFLINE_SPEC.inputs.map(([k, v]) => (
                <div key={k} className="ck-kv-row" style={{ padding: '4px 0', fontSize: 11 }}>
                  <span style={{ color: '#64748b' }}>{k}</span>
                  <span className="ck-mono" style={{ fontWeight: 700, textAlign: 'right' }}>{v}</span>
                </div>
              ))}
            </div>
            <div className="ck-roof-box">
              <div className="ck-roof-box-title" style={{ color: REPO_FACTORY_ROOFLINE_SPEC.color }}>
                <span>2. Step-by-Step Roofline Arithmetic</span>
              </div>
              <div className="ck-roof-formula">{REPO_FACTORY_ROOFLINE_SPEC.formula}</div>
            </div>
            <div className="ck-roof-box">
              <div className="ck-roof-box-title" style={{ color: REPO_FACTORY_ROOFLINE_SPEC.color }}>
                <span>3. Live Track B Substitution</span>
                <span className="ck-mono">{repoBench.latest?.runId ?? 'Standby'}</span>
              </div>
              <div style={{ fontSize: 11.2, color: '#334155', lineHeight: 1.55 }}>
                {repoBench.latest ? (
                  <>
                    <div>
                      <strong>Observed:</strong>{' '}
                      <span className="ck-mono">
                        {repoBench.latest.decodeTokS.toFixed(2)} tok/s ÷ {REPO_FACTORY_ROOFLINE_TOK_S.toFixed(1)} ={' '}
                        {repoBench.latest.pct.toFixed(1)}%
                      </span>
                    </div>
                    <div style={{ marginTop: 4 }}>
                      TTFT <span className="ck-mono">{repoBench.latest.ttftMs ?? 'N/A'} ms</span> · KV-Cartridge{' '}
                      <span className="ck-mono" style={{ color: '#059669', fontWeight: 700 }}>
                        {repoBench.latest.cartridgeSpeedup !== null ? `${repoBench.latest.cartridgeSpeedup.toFixed(2)}×` : 'N/A'}
                      </span>{' '}
                      · Peak RSS <span className="ck-mono">{repoBench.latest.peakRssGib ?? 'N/A'} GiB</span>
                    </div>
                  </>
                ) : (
                  <div>No completed Track B run on {trackBApiBase ?? ':18400'} yet.</div>
                )}
              </div>
            </div>
          </div>
        </div>
      )}

      {CORE_DERIVE_DIMS.filter((k) => expandedRoofline[k]).map((dimKey) => {
        const spec = activeProfile.derivations[dimKey];
        const dim = dimKey === 'decode' ? decodeDim : ttftRatio !== null ? ttftDim : undefined;
        const sub = formatRooflineSubstitution(dimKey, dim, activeDual?.point);
        return (
          <div
            key={`derive-${dimKey}`}
            className="ck-roof-panel"
            style={{ borderLeft: `4px solid ${dimKey === 'decode' ? '#b91c1c' : '#1d4ed8'}` }}
            data-testid={`roofline-panel-${dimKey}`}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <span className="ck-pill" style={{ background: spec.soft, color: spec.color, borderColor: spec.border }}>
                  {spec.label}
                </span>
                <strong style={{ fontSize: 13, color: '#0f172a' }}>{spec.shortTitle}</strong>
              </div>
              <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                <button
                  type="button"
                  className="ck-src-btn"
                  onClick={() => onOpenArtifact('intent_spec', activeDual?.point ?? undefined)}
                >
                  <FileText size={10} aria-hidden />
                  <span>target-spec.md</span>
                </button>
                <button type="button" className="ck-roof-toggle-btn open" onClick={() => toggleRooflineCalc(dimKey)}>
                  ✕ Collapse
                </button>
              </div>
            </div>
            <div className="ck-roof-panel-grid" style={{ marginTop: 8 }}>
              <div className="ck-roof-box">
                <div className="ck-roof-box-title" style={{ color: spec.color }}>
                  <span>1. Physical Reference Inputs ({activeProfile.shortName})</span>
                </div>
                {spec.inputs.map(([lbl, val]) => (
                  <div key={lbl} className="ck-kv-row" style={{ padding: '4px 0', fontSize: 10.8 }}>
                    <span style={{ color: '#475569' }}>{lbl}</span>
                    <span className="ck-mono" style={{ fontWeight: 650, textAlign: 'right' }}>{val}</span>
                  </div>
                ))}
              </div>
              <div className="ck-roof-box">
                <div className="ck-roof-box-title" style={{ color: spec.color }}>
                  <span>2. Reference Boundary Derivation</span>
                </div>
                <div className="ck-roof-formula">{spec.formulaBlock}</div>
              </div>
              <div className="ck-roof-box">
                <div className="ck-roof-box-title" style={{ color: spec.color }}>
                  <span>3. Receipt Values ({useWavePlot ? bestWavePoint?.waveLabel ?? 'Wave' : activeDual?.point?.generation_label ?? 'Standby'})</span>
                </div>
                {useWavePlot && bestWavePoint ? (
                  <div className="ck-mono" style={{ fontSize: 10.6, fontWeight: 700, color: spec.color }}>
                    {dimKey === 'decode'
                      ? `${bestWavePoint.candidate.id}: ${bestWavePoint.candidate.decode_tok_s?.toFixed(2)} tok/s ÷ ${bestWavePoint.ceilingTokS} tok/s (${bestWavePoint.quantKey}) = ${(bestWavePoint.decodeNormThr * 100).toFixed(1)}% · Implied BW ≈ ${bestWavePoint.impliedBandwidthGBs} / ${activeProfile.peakBandwidthGBs} GB/s`
                      : ttftRatio === null ? 'Client TTFT unavailable' : `${bestWavePoint.candidate.id}: ${bestWavePoint.candidate.ttft_ms?.toFixed(2)} ms ÷ ${activeProfile.ttftFloorMs} ms floor = ${ttftRatio?.toFixed(2)}×`}
                  </div>
                ) : (
                  <div className="ck-mono" style={{ fontSize: 10.6, fontWeight: 700, color: spec.color }}>
                    {sub.scoreRule}
                  </div>
                )}
                <div className="ck-roof-qa" style={{ marginTop: 8 }}>
                  <strong>{spec.qaTitle}</strong>
                  <br />
                  {spec.qaAnswer}
                </div>
              </div>
            </div>
          </div>
        );
      })}

      {/* FIGURE 1: SIDE-BY-SIDE LOG-LOG ROOFLINE COORDINATES (Throughput /--- & TTFT \___) */}
      <div className="ck-card" style={{ padding: '14px 16px' }} data-testid="live-roofline-chart-card">
        <div className="ck-card-title" style={{ marginBottom: 6, flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <span>
              Roofline Coordinates — {activeProfile.shortName} · {activeModelDisplay} (Log-Log Axes)
            </span>
            <span className="ck-pill ck-pill-muted ck-mono" data-testid="factory-runs-roofline-calibration">
              {activeKernelProfile ? `Kernel profile · ${activeKernelProfile.profiler_tier}` : 'Modeled reference bounds'}
            </span>
          </div>

          {!useWavePlot && activeDual && <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap', fontSize: 10.6 }}>
            <button
              type="button"
              className="ck-src-btn ck-src-btn-l2"
              style={{ padding: '4px 8px' }}
              onClick={() => onOpenArtifact('lab_report', activeDual.point)}
            >
              <FileText size={11} aria-hidden />
              <span>report.json</span>
            </button>
          </div>}
        </div>

        <div style={{ fontSize: 11, color: '#64748b', marginBottom: 10 }}>
          Lines show the modeled hardware bounds. Dots show receipt values against those bounds.
          Nearby wave observations share a background mark. Hover or focus a mark to read its source. Use arrow keys to move between marks.
        </div>

        {/* Side-by-Side Pair of Log-Log SVGs */}
        <div className="ck-roofline-pair-grid" data-testid="dual-loglog-roofline-grid">
          {/* LEFT PANE: Throughput: Roofline (Red /---) */}
          <div className="ck-roofline-pane" style={{ position: 'relative' }} data-testid="throughput-roofline-pane">
            <div className="ck-roofline-pane-title">
              <span style={{ color: '#991b1b' }}>Throughput: Roofline</span>
              <span className="ck-mono" style={{ fontSize: 10, color: '#64748b', fontWeight: 650 }}>
                R ≤ min(P_ref/C, B_ref·J) · higher is better
              </span>
            </div>

            <div className="ck-roofline-summary" id="roofline-decode-summary" data-testid="factory-runs-roofline-decode-summary">
              {decodeSources
                ? `${decodeSources} · ${useWavePlot ? visibleWavePoints.length : sparkDecodePoints.length} throughput observations`
                : 'Throughput unavailable for this selection'}
            </div>
            {hovered?.pane === 'throughput' && (
              <div className="ck-chart-tooltip" role="status" data-testid="benchmark-chart-tooltip">
                <strong>{hovered.mode === 'wave' ? hovered.node.candidate.id : hovered.node.point.generation_label}</strong>
                <span>{hovered.mode === 'wave'
                  ? `${hovered.node.candidate.decode_tok_s!.toFixed(2)} tok/s · ${hovered.node.waveLabel}`
                  : hovered.node.decodeRawDisplay}</span>
                <span>{observationDetails(hovered.mode === 'wave'
                  ? hovered.node.candidate.benchmark_provenance : hovered.node.point.dimensions.decode.provenance)}</span>
                <span>I / I* {hovered.node.decodeNormI.toPrecision(3)} ({hovered.node.decodeIntensitySource})
                  · {(hovered.node.decodeNormThr * 100).toFixed(1)}% of modeled ceiling</span>
                {hovered.mode === 'wave' && hovered.node.candidate.stock_comparison && (
                  <span>{hovered.node.candidate.speedup_x?.toFixed(3)}× vs same-GPU stock
                    · {hovered.node.candidate.stock_comparison.decode_tok_s.toFixed(2)} tok/s</span>
                )}
              </div>
            )}

            <svg viewBox={`0 0 ${width} ${height}`} width="100%" xmlns="http://www.w3.org/2000/svg" role="group" aria-label="Throughput Roofline" aria-describedby="roofline-decode-summary"
              data-testid="throughput-roofline-svg">
              <rect data-roofline-plot x={plotLeft} y={plotTop} width={plotRight - plotLeft} height={plotBottom - plotTop} fill="none" />

              <defs>
                <marker id="ck-arr-thr" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#0f172a" />
                </marker>
              </defs>

              <path d={dualGeom.thrFeasibleFill} fill="rgba(185, 28, 28, 0.065)" />

              {LOG_Y_THR_TICKS.map((t) => {
                const y = dualLogYThroughput(t.val);
                return (
                  <g key={`ty-${t.val}`}>
                    <line
                      x1={plotLeft}
                      y1={y}
                      x2={plotRight}
                      y2={y}
                      stroke={t.val === 0.01 ? '#94a3b8' : t.major ? '#cbd5e1' : '#f1f5f9'}
                      strokeWidth={t.val === 0.01 ? 1.4 : t.major ? 1.1 : 0.9}
                    />
                    {t.label && (
                      <text
                        x={plotLeft - 8}
                        y={y + 3.5}
                        textAnchor="end"
                        fill="#334155"
                        fontSize="13"
                        fontWeight={t.major ? 750 : 600}
                        fontFamily="SF Mono,Menlo,monospace"
                      >
                        {t.label}
                      </text>
                    )}
                  </g>
                );
              })}

              {LOG_X_TICKS.map((t) => {
                const x = dualLogX(t.val);
                const isRidge = t.val === 1;
                return (
                  <g key={`tx-${t.val}`}>
                    <line
                      x1={x}
                      y1={plotTop}
                      x2={x}
                      y2={plotBottom}
                      stroke={t.val === 0.01 ? '#94a3b8' : isRidge ? '#cbd5e1' : t.major ? '#e2e8f0' : '#f1f5f9'}
                      strokeWidth={t.val === 0.01 ? 1.4 : isRidge ? 1.4 : t.major ? 1 : 0.8}
                      strokeDasharray={isRidge ? '4,4' : undefined}
                    />
                    {t.label && (
                      <text
                        x={x}
                        y={plotBottom + 16}
                        textAnchor="middle"
                        fill={isRidge ? '#0f172a' : '#475569'}
                        fontSize="13"
                        fontWeight={isRidge ? 800 : 700}
                        fontFamily="SF Mono,Menlo,monospace"
                      >
                        {t.label}
                      </text>
                    )}
                  </g>
                );
              })}

              <text x={(plotLeft + plotRight) / 2} y={plotBottom + 38} textAnchor="middle" fill="#0f172a" fontSize="13" fontWeight="750">
                Arithmetic intensity · I / I* (log₁₀)
              </text>
              <text x="16" y={(plotTop + plotBottom) / 2} textAnchor="middle" fill="#0f172a" fontSize="13" fontWeight="750" transform={`rotate(-90 16 ${(plotTop + plotBottom) / 2})`}>
                Throughput · % of modeled ceiling
              </text>

              <path d={dualGeom.thrRoofPath} fill="none" stroke="#b91c1c" strokeWidth="3" strokeLinejoin="round" data-testid="throughput-roofline-envelope" />

              <text x={dualLogX(0.032)} y={dualLogYThroughput(0.16)} fill="#991b1b" fontSize="12.7" fontWeight="750">
                Bandwidth-limited
              </text>
              <text x={dualLogX(3.2)} y={plotTop - 10} textAnchor="middle" fill="#991b1b" fontSize="13" fontWeight="800">
                Compute ceiling (100%)
              </text>
              <text x={dualLogX(3.2)} y={dualLogYThroughput(0.11)} textAnchor="middle" fill="#64748b" fontSize="12.7" fontWeight="650">
                Feasible results
              </text>
              <text x={dualLogX(3.2)} y={dualLogYThroughput(0.11) + 13} textAnchor="middle" fill="#64748b" fontSize="12.7" fontWeight="650">
                lie below the curve
              </text>

              {useWavePlot ? (
                <>
                  {visibleWaveArrows.map((arr) => (
                    <line
                      key={`wt-arr-${arr.quantKey}`}
                      x1={arr.from.decodeX}
                      y1={arr.from.decodeY}
                      x2={arr.to.decodeX}
                      y2={arr.to.decodeY}
                      stroke="#0f172a"
                      strokeWidth="1.8"
                      strokeDasharray="4,2.5"
                      markerEnd="url(#ck-arr-thr)"
                      opacity="0.82"
                      data-testid={`thr-matched-arrow-${arr.quantKey}`}
                    />
                  ))}
                  {plottedWavePoints.map((node, i) => {
                    const highlighted = isWaveHighlight(node);
                    const r = node === bestWavePoint ? 6.2 : highlighted ? 4.5 : 3;
                    const shape = node.quantKey.includes('Q2') ? 'circle' : 'square';
                    return (
                      <g
                        key={`wt-pt-${node.waveId}-${node.candidate.id}-${i}`}
                        data-roofline-marker
                        opacity={highlighted ? 1 : 0.35}
                        style={{ cursor: 'pointer' }}
                        tabIndex={highlighted ? 0 : -1}
                        role="button"
                        aria-label={`${node.candidate.id} · ${node.candidate.decode_tok_s + " tok/s"}`}
                        onFocus={() => setHighlight({ mode: 'wave', pane: 'throughput', node })}
                        onBlur={dismissPoint}
                        onMouseEnter={() => setHighlight({ mode: 'wave', pane: 'throughput', node })}
                        onMouseLeave={(event) => document.activeElement !== event.currentTarget && dismissPoint()}
                        onKeyDown={(event) => pointKeys(event, () => setHighlight({ mode: 'wave', pane: 'throughput', node }), dismissPoint)}
                        onClick={() => setHighlight({ mode: 'wave', pane: 'throughput', node })}
                        data-testid={node === bestWavePoint ? 'thr-latest-point' : undefined}
                      >
                        {node.isPareto && (
                          <circle cx={node.decodeX} cy={node.decodeY} r={r + 3.5} fill="none" stroke="#f59e0b" strokeWidth="1.8" />
                        )}
                        {renderStratumMarker(
                          shape,
                          node.decodeX,
                          node.decodeY,
                          r,
                          node.candidate.eligible ? node.color : '#dc2626',
                          isWaveStock(node) ? '#0f172a' : '#ffffff',
                        )}
                      </g>
                    );
                  })}
                </>
              ) : (
                <>
                  {visibleSparkArrows.filter(({ from, to }) => from.decodeRawTokS !== null && to.decodeRawTokS !== null).map((arr) => (
                    <line
                      key={`t-arr-${arr.stratum}`}
                      x1={arr.from.decodeX}
                      y1={arr.from.decodeY}
                      x2={arr.to.decodeX}
                      y2={arr.to.decodeY}
                      stroke="#0f172a"
                      strokeWidth="1.8"
                      strokeDasharray="4,2.5"
                      markerEnd="url(#ck-arr-thr)"
                      opacity="0.78"
                      data-testid={`thr-matched-arrow-${arr.stratum}`}
                    />
                  ))}
                  {plottedSparkPoints.filter((node) => node.decodeRawTokS !== null).map((node) => {
                    const meta = ROOFLINE_STRATUM_META[node.stratum];
                    const isSelected = selectedCycleIndex === node.seriesIndex;
                    const highlighted = isSparkHighlight(node);
                    const r = node === sparkCallout || isSelected ? 6.2 : highlighted ? 4.5 : 3;
                    return (
                      <g
                        key={`t-pt-${node.point.cycle}`}
                        data-roofline-marker
                        opacity={highlighted ? 1 : 0.35}
                        style={{ cursor: 'pointer' }}
                        tabIndex={highlighted ? 0 : -1}
                        role="button"
                        aria-label={`${node.point.generation_label} · ${node.decodeRawDisplay}`}
                        onFocus={() => setHighlight({ mode: 'spark', pane: 'throughput', node })}
                        onBlur={dismissPoint}
                        onMouseEnter={() => setHighlight({ mode: 'spark', pane: 'throughput', node })}
                        onMouseLeave={(event) => document.activeElement !== event.currentTarget && dismissPoint()}
                        onKeyDown={(event) => pointKeys(event, () => onSelectCycle(node.seriesIndex), dismissPoint)}
                        onClick={() => onSelectCycle(node.seriesIndex)}
                        data-testid={node.isLatest ? 'thr-latest-point' : undefined}
                      >
                        {node.isPareto && (
                          <circle cx={node.decodeX} cy={node.decodeY} r={r + 3.5} fill="none" stroke="#f59e0b" strokeWidth="1.8" />
                        )}
                        {renderStratumMarker(
                          meta.shape,
                          node.decodeX,
                          node.decodeY,
                          r,
                          node.gateVerdict === 'FAIL' ? '#dc2626' : meta.color,
                          '#ffffff',
                        )}
                      </g>
                    );
                  })}
                </>
              )}
              {useWavePlot
                ? bestWavePoint && (
                    <RooflineCallout x={bestWavePoint.decodeX} y={bestWavePoint.decodeY}
                      label={`${bestWavePoint.candidate.decode_tok_s?.toFixed(2)} tok/s (${bestWavePoint.quantKey})`} markers={visibleWavePoints} />
                  )
                : sparkCallout && (
                    <RooflineCallout x={sparkCallout.decodeX} y={sparkCallout.decodeY}
                      label={`${sparkCallout.point.generation_label} (${sparkCallout.decodeRawDisplay})`} markers={visibleSparkPoints} />
                  )}
            </svg>
          </div>

          {/* RIGHT PANE: TTFT: latency lower bound (Blue \___) */}
          <div className="ck-roofline-pane" style={{ position: 'relative' }} data-testid="ttft-roofline-pane">
            <div className="ck-roofline-pane-title">
              <span style={{ color: '#1e40af' }}>TTFT: latency lower bound</span>
              <span className="ck-mono" style={{ fontSize: 10, color: '#64748b', fontWeight: 650 }}>
                T_TTFT ≥ max(F/P_ref, D/B_ref) · lower is better
              </span>
            </div>

            <div className="ck-roofline-summary" id="roofline-ttft-summary" data-testid="factory-runs-roofline-ttft-summary">
              {ttftSources
                ? `${ttftSources} · ${useWavePlot ? waveTtftObservations.length : sparkTtftPoints.length} client TTFT observations`
                : 'Client TTFT unavailable for this selection'}
            </div>
            {hovered?.pane === 'ttft' && hovered.node.ttftNormLatency !== null && (
              <div className="ck-chart-tooltip" role="status" data-testid="benchmark-chart-tooltip">
                <strong>{hovered.mode === 'wave' ? hovered.node.candidate.id : hovered.node.point.generation_label}</strong>
                <span>{hovered.mode === 'wave'
                  ? `${hovered.node.candidate.ttft_ms!.toFixed(2)} ms · ${hovered.node.waveLabel}`
                  : hovered.node.ttftRawDisplay} · client request → first token</span>
                <span>{observationDetails(hovered.mode === 'wave'
                  ? hovered.node.candidate.ttft_provenance : hovered.node.point.dimensions.ttft.provenance)}</span>
                <span>{hovered.node.ttftNormLatency.toFixed(2)}× modeled floor · Modeled I / I* {hovered.node.ttftNormI.toFixed(2)}
                  {hovered.node.ttftNormLatency < 1 || hovered.node.ttftNormLatency > 100 ? ' · shown at axis limit' : ''}</span>
              </div>
            )}

            <svg viewBox={`0 0 ${width} ${height}`} width="100%" xmlns="http://www.w3.org/2000/svg" role="group" aria-label="Client time to first token Roofline" aria-describedby="roofline-ttft-summary"
              data-testid="ttft-roofline-svg">
              <rect data-roofline-plot x={plotLeft} y={plotTop} width={plotRight - plotLeft} height={plotBottom - plotTop} fill="none" />

              <defs>
                <marker id="ck-arr-ttft" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#0f172a" />
                </marker>
              </defs>

              <path d={dualGeom.ttftFeasibleFill} fill="rgba(29, 78, 216, 0.065)" />

              {LOG_Y_TTFT_TICKS.map((t) => {
                const y = dualLogYTtft(t.val);
                return (
                  <g key={`ly-${t.val}`}>
                    <line
                      x1={plotLeft}
                      y1={y}
                      x2={plotRight}
                      y2={y}
                      stroke={t.val === 1 ? '#94a3b8' : t.major ? '#cbd5e1' : '#f1f5f9'}
                      strokeWidth={t.val === 1 ? 1.4 : t.major ? 1.1 : 0.9}
                    />
                    {t.label && (
                      <text
                        x={plotLeft - 8}
                        y={y + 3.5}
                        textAnchor="end"
                        fill="#334155"
                        fontSize="13"
                        fontWeight={t.major ? 750 : 600}
                        fontFamily="SF Mono,Menlo,monospace"
                      >
                        {t.label}
                      </text>
                    )}
                  </g>
                );
              })}

              {LOG_X_TICKS.map((t) => {
                const x = dualLogX(t.val);
                const isRidge = t.val === 1;
                return (
                  <g key={`lx-${t.val}`}>
                    <line
                      x1={x}
                      y1={plotTop}
                      x2={x}
                      y2={plotBottom}
                      stroke={t.val === 0.01 ? '#94a3b8' : isRidge ? '#cbd5e1' : t.major ? '#e2e8f0' : '#f1f5f9'}
                      strokeWidth={t.val === 0.01 ? 1.4 : isRidge ? 1.4 : t.major ? 1 : 0.8}
                      strokeDasharray={isRidge ? '4,4' : undefined}
                    />
                    {t.label && (
                      <text
                        x={x}
                        y={plotBottom + 16}
                        textAnchor="middle"
                        fill={isRidge ? '#0f172a' : '#475569'}
                        fontSize="13"
                        fontWeight={isRidge ? 800 : 700}
                        fontFamily="SF Mono,Menlo,monospace"
                      >
                        {t.label}
                      </text>
                    )}
                  </g>
                );
              })}

              <text x={(plotLeft + plotRight) / 2} y={plotBottom + 38} textAnchor="middle" fill="#0f172a" fontSize="13" fontWeight="750">
                Modeled arithmetic intensity · I / I* (log₁₀)
              </text>
              <text x="16" y={(plotTop + plotBottom) / 2} textAnchor="middle" fill="#0f172a" fontSize="13" fontWeight="750" transform={`rotate(-90 16 ${(plotTop + plotBottom) / 2})`}>
                Client TTFT · × modeled floor
              </text>

              <path d={dualGeom.ttftFloorPath} fill="none" stroke="#1d4ed8" strokeWidth="3" strokeLinejoin="round" data-testid="ttft-lower-bound-envelope" />

              <text x={dualLogX(0.08)} y={plotTop + 16} fill="#1e40af" fontSize="12.7" fontWeight="750">
                Memory-transfer bound
              </text>
              <g data-testid="ttft-floor-label">
                <line
                  x1={plotLeft + 8}
                  y1={plotBottom - 11}
                  x2={plotLeft + 24}
                  y2={plotBottom - 11}
                  stroke="#1d4ed8"
                  strokeWidth="2.5"
                />
                <text
                  x={plotLeft + 30}
                  y={plotBottom - 7}
                  textAnchor="start"
                  fill="#1e40af"
                  fontSize="12.5"
                  fontWeight="800"
                >
                  Modeled floor · {activeProfile.ttftFloorMs} ms
                </text>
              </g>
              <text x={dualLogX(3.2)} y={dualLogYTtft(14)} textAnchor="middle" fill="#64748b" fontSize="12.7" fontWeight="650">
                Feasible results
              </text>
              <text x={dualLogX(3.2)} y={dualLogYTtft(14) + 13} textAnchor="middle" fill="#64748b" fontSize="12.7" fontWeight="650">
                lie above the curve
              </text>

              {useWavePlot ? (
                <>
                  {visibleWaveArrows.filter(({ from, to }) => from.ttftX !== null && to.ttftX !== null
                    && sameTimingScope(from.candidate.ttft_provenance, to.candidate.ttft_provenance)).map((arr) => (
                    <line
                      key={`wl-arr-${arr.quantKey}`}
                      x1={arr.from.ttftX!}
                      y1={arr.from.ttftY!}
                      x2={arr.to.ttftX!}
                      y2={arr.to.ttftY!}
                      stroke="#0f172a"
                      strokeWidth="1.8"
                      strokeDasharray="4,2.5"
                      markerEnd="url(#ck-arr-ttft)"
                      opacity="0.82"
                      data-testid={`ttft-matched-arrow-${arr.quantKey}`}
                    />
                  ))}
                  {plottedWaveTtftPoints.map((node, i) => {
                    const highlighted = isWaveHighlight(node);
                    const r = node === bestWavePoint ? 6.2 : highlighted ? 4.5 : 3;
                    const shape = node.quantKey.includes('Q2') ? 'circle' : 'square';
                    return (
                      <g
                        key={`wl-pt-${node.waveId}-${node.candidate.id}-${i}`}
                        data-roofline-marker
                        opacity={highlighted ? 1 : 0.35}
                        style={{ cursor: 'pointer' }}
                        tabIndex={highlighted ? 0 : -1}
                        role="button"
                        aria-label={`${node.candidate.id} · ${node.candidate.ttft_ms + " ms"}`}
                        onFocus={() => setHighlight({ mode: 'wave', pane: 'ttft', node })}
                        onBlur={dismissPoint}
                        onMouseEnter={() => setHighlight({ mode: 'wave', pane: 'ttft', node })}
                        onMouseLeave={(event) => document.activeElement !== event.currentTarget && dismissPoint()}
                        onKeyDown={(event) => pointKeys(event, () => setHighlight({ mode: 'wave', pane: 'ttft', node }), dismissPoint)}
                        onClick={() => setHighlight({ mode: 'wave', pane: 'ttft', node })}
                        data-testid={node === bestWavePoint ? 'ttft-latest-point' : undefined}
                      >
                        {node.isPareto && (
                          <circle cx={node.ttftX!} cy={node.ttftY!} r={r + 3.5} fill="none" stroke="#f59e0b" strokeWidth="1.8" />
                        )}
                        {renderStratumMarker(
                          shape,
                          node.ttftX!,
                          node.ttftY!,
                          r,
                          node.candidate.eligible ? node.color : '#dc2626',
                          isWaveStock(node) ? '#0f172a' : '#ffffff',
                        )}
                      </g>
                    );
                  })}
                </>
              ) : (
                <>
                  {visibleSparkArrows.filter(({ from, to }) => from.ttftX !== null && to.ttftX !== null
                    && sameTimingScope(from.point.dimensions.ttft.provenance, to.point.dimensions.ttft.provenance)).map((arr) => (
                    <line
                      key={`l-arr-${arr.stratum}`}
                      x1={arr.from.ttftX!}
                      y1={arr.from.ttftY!}
                      x2={arr.to.ttftX!}
                      y2={arr.to.ttftY!}
                      stroke="#0f172a"
                      strokeWidth="1.8"
                      strokeDasharray="4,2.5"
                      markerEnd="url(#ck-arr-ttft)"
                      opacity="0.78"
                      data-testid={`ttft-matched-arrow-${arr.stratum}`}
                    />
                  ))}
                  {plottedSparkPoints.filter((node) => node.ttftNormLatency !== null).map((node) => {
                    const meta = ROOFLINE_STRATUM_META[node.stratum];
                    const isSelected = selectedCycleIndex === node.seriesIndex;
                    const highlighted = isSparkHighlight(node);
                    const r = node === sparkTtftCallout || isSelected ? 6.2 : highlighted ? 4.5 : 3;
                    return (
                      <g
                        key={`l-pt-${node.point.cycle}`}
                        data-roofline-marker
                        opacity={highlighted ? 1 : 0.35}
                        style={{ cursor: 'pointer' }}
                        tabIndex={highlighted ? 0 : -1}
                        role="button"
                        aria-label={`${node.point.generation_label} · ${node.ttftRawDisplay}`}
                        onFocus={() => setHighlight({ mode: 'spark', pane: 'ttft', node })}
                        onBlur={dismissPoint}
                        onMouseEnter={() => setHighlight({ mode: 'spark', pane: 'ttft', node })}
                        onMouseLeave={(event) => document.activeElement !== event.currentTarget && dismissPoint()}
                        onKeyDown={(event) => pointKeys(event, () => onSelectCycle(node.seriesIndex), dismissPoint)}
                        onClick={() => onSelectCycle(node.seriesIndex)}
                        data-testid={node === sparkTtftCallout ? 'ttft-latest-point' : undefined}
                      >
                        {node.isPareto && (
                          <circle cx={node.ttftX!} cy={node.ttftY!} r={r + 3.5} fill="none" stroke="#f59e0b" strokeWidth="1.8" />
                        )}
                        {renderStratumMarker(
                          meta.shape,
                          node.ttftX!,
                          node.ttftY!,
                          r,
                          node.gateVerdict === 'FAIL' ? '#dc2626' : meta.color,
                          '#ffffff',
                        )}
                      </g>
                    );
                  })}
                </>
              )}
              {useWavePlot
                ? bestWavePoint && bestWavePoint.ttftNormLatency !== null && (
                    <RooflineCallout x={bestWavePoint.ttftX!} y={bestWavePoint.ttftY!}
                      label={`${bestWavePoint.candidate.ttft_ms?.toFixed(2)} ms`} markers={visibleWavePoints} />
                  )
                : sparkTtftCallout && (
                    <RooflineCallout x={sparkTtftCallout.ttftX!} y={sparkTtftCallout.ttftY!}
                      label={`${sparkTtftCallout.point.generation_label} (${sparkTtftCallout.ttftRawDisplay})`} markers={visibleSparkPoints} />
                  )}
            </svg>
          </div>
        </div>

        {/* Calibration Record & Honest Provenance Footer (Data-Driven by Active Hardware Profile) */}
        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            flexWrap: 'wrap',
            gap: 8,
            marginTop: 10,
            paddingTop: 8,
            borderTop: '1px solid #e2e8f0',
            fontSize: 10.6,
            color: '#475569',
          }}
          data-testid="roofline-calibration-footer"
        >
          <span className="ck-mono">
            <strong>Ref Calibration ({activeProfile.hardwareLabel}):</strong> B_ref = {activeProfile.peakBandwidthGBs} GB/s ·
            T_floor = {activeProfile.ttftFloorMs} ms (modeled)
          </span>
          <ul className="ck-roofline-legend" data-testid="factory-runs-roofline-legend">
            {(useWavePlot
              ? [...new Map(visibleWavePoints.map((point) =>
                [point.quantKey, { color: point.color, symbol: point.quantKey.includes('Q2') ? '●' : '■' }])).entries()]
              : [...new Set(visibleSparkPoints.map((point) => point.stratum))].map((key) => {
                const meta = ROOFLINE_STRATUM_META[key];
                return [meta.label, { color: meta.color, symbol: { circle: '●', square: '■', triangle: '▲', hollow: '○' }[meta.shape] }] as const;
              })
            ).map(([label, { color, symbol }]) => <li key={label}><span aria-hidden style={{ color }}>{symbol}</span> {label}</li>)}
            {paretoCount > 0 && <li><span aria-hidden style={{ color: '#a05b0c' }}>◎</span> Decode / memory frontier</li>}
            {(useWavePlot ? visibleWavePoints.some((point) => !point.candidate.eligible)
              : visibleSparkPoints.some((point) => point.gateVerdict === 'FAIL'))
              && <li><span aria-hidden style={{ color: '#dc2626' }}>●</span> Failed check</li>}
            {(useWavePlot ? visibleWaveArrows.length : visibleSparkArrows.length) > 0
              && <li><span aria-hidden>⇢</span> Matched stock comparison</li>}
            <li><span aria-hidden>━</span> Modeled bound</li>
          </ul>
        </div>
      </div>

      {unknownScopeCount > 0 && (
        <p className="ck-muted" data-testid="factory-runs-benchmark-unknown-scope">
          {unknownScopeCount} benchmark records have an unknown device or model and are excluded from profile comparisons.
        </p>
      )}

      {activeKernelProfile && (
        <KernelProfileCard profile={activeKernelProfile} peakBandwidth={activeProfile.peakBandwidthGBs} />
      )}

      {/* Multi-Run Hill-Climb Trajectory View (Issue #258) */}
      {cdrWaves && cdrWaves.waves.length > 0 && (
        <HillClimbTrajectoryPanel
          waves={cdrWaves.waves}
          activeProfile={activeProfile}
          onStartContinuousRun={onOpenWaveIntake}
          continuousRunLabel={continuousRunLabel}
        />
      )}

      {/* C x D x R Combinatorial Wave Carryover & X-Factor Speedup Panel (Issue #250) */}
      <CdrWaveCarryoverPanel
        cdrWaves={cdrWaves}
        activeProfile={activeProfile}
        onJumpToIntake={onOpenWaveIntake ? () => onOpenWaveIntake() : undefined}
      />

      {/* CDR Pre-Compile Filter Funnel & Predicted-vs-Actual Reveal (Issue #430) */}
      <CdrMatrixInspectorPanel
        waves={cdrWaves?.waves}
        activeProfile={activeProfile}
      />

      {(series.length > 0 || (useWavePlot && visibleWavePoints.length > 0)) && (
        <div className="ck-card" data-testid="benchmark-ledger-table">
          <div className="ck-card-title">
            <span>Lab Configuration Results &amp; Pareto Ledger (Click Any Row to Focus)</span>
            <span className="ck-pill ck-pill-muted ck-mono" data-testid="factory-runs-benchmark-ledger-scope">
              {useWavePlot && ledgerSeries.length === 0 && visibleWavePoints.length > 0
                ? `${activeProfile.shortName} · ${visibleWavePoints.length} measured · ${campaign ? 1 : 0} in flight`
                : `${activeProfile.shortName} · ${ledgerSeries.filter((point) => point.measured).length} measured · ${ledgerSeries.filter((point) => point.status === 'running').length} in flight`}
            </span>
          </div>

          <div style={{ overflowX: 'auto' }}>
            <table className="ck-table">
              <thead>
                <tr>
                  <th>Configuration / Run</th>
                  <th>Stratum (Precision)</th>
                  <th>Useful Decode (tok/s · Norm R)</th>
                  <th>Client TTFT (ms · ×Floor)</th>
                  <th>Normalized I / I*</th>
                  <th>Peak Mem (cgroup)</th>
                  <th>4-Gate Verdict</th>
                  <th>Lab Report</th>
                </tr>
              </thead>
              <tbody>
                {ledgerSeries.length === 0 && !(useWavePlot && visibleWavePoints.length > 0) && (
                  <tr>
                    <td colSpan={8}>No Lab configuration results for {activeProfile.shortName}.</td>
                  </tr>
                )}
                {ledgerSeries.length === 0 && useWavePlot && [...visibleWavePoints].reverse().map((wp) => {
                  const cand = wp.candidate;
                  const rowCls = wp.isPareto ? 'winner-row' : cand.parity === false ? 'blocked-row' : '';
                  return (
                    <tr key={`${wp.waveId}:${cand.id}`} className={rowCls}>
                      <td>
                        <strong>{cand.id}</strong>{' '}
                        {wp.isPareto && (
                          <span className="ck-pill ck-pill-amber" style={{ fontSize: 9, padding: '1px 5px', marginLeft: 3 }}>
                            ★ Pareto
                          </span>
                        )}
                        <div className="ck-mono" style={{ fontSize: 9.5, color: '#64748b' }}>
                          {wp.waveId}
                        </div>
                      </td>
                      <td className="ck-mono">{wp.quantKey || cand.quant || '—'}</td>
                      <td className="ck-mono">
                        {cand.decode_tok_s != null ? `${cand.decode_tok_s.toFixed(1)} tok/s` : '—'}
                      </td>
                      <td className="ck-mono">
                        {wp.ttftNormLatency !== null && cand.ttft_ms != null ? `${cand.ttft_ms.toFixed(2)} ms` : '—'}
                      </td>
                      <td className="ck-mono">—</td>
                      <td className="ck-mono">
                        {cand.vram_peak_mib != null ? `${Math.round(cand.vram_peak_mib).toLocaleString()} MiB` : '—'}
                      </td>
                      <td>
                        {(() => {
                          const failed = cand.parity === false || cand.stage1 === false;
                          const passed = !failed && cand.parity === true;
                          const cls = failed ? 'ck-pill-red' : passed ? 'ck-pill-l2' : 'ck-pill-amber';
                          const label = failed ? 'FAIL' : passed ? 'PASS' : 'UNMEASURED';
                          return <span className={`ck-pill ${cls}`}>{label}</span>;
                        })()}
                      </td>
                      <td className="ck-mono">{wp.waveId}</td>
                    </tr>
                  );
                })}
                {[...ledgerSeries].reverse().map((item) => {
                  const seriesIdx = item.cycle - 1;
                  const dp = useWavePlot ? undefined : pointByCycle.get(item.cycle);
                  const stratumMeta = dp ? ROOFLINE_STRATUM_META[dp.stratum] : null;
                  const rowCls = dp?.isPareto ? 'winner-row' : dp?.gateVerdict === 'FAIL' ? 'blocked-row' : '';
                  return (
                    <tr
                      key={item.delivery_id ?? item.cycle}
                      className={rowCls}
                      style={{ cursor: 'pointer' }}
                      onClick={() => onSelectCycle(seriesIdx)}
                    >
                      <td>
                        <strong>{item.generation_label}</strong>{' '}
                        {dp?.isPareto && (
                          <span className="ck-pill ck-pill-amber" style={{ fontSize: 9, padding: '1px 5px', marginLeft: 3 }}>
                            ★ Pareto
                          </span>
                        )}{' '}
                        <span className="ck-mono" style={{ fontSize: 10, color: '#64748b' }}>
                          {item.task_id ?? item.tag}
                        </span>
                      </td>
                      <td>
                        {stratumMeta ? (
                          <span
                            className="ck-pill"
                            style={{
                              background: stratumMeta.soft,
                              color: stratumMeta.color,
                              borderColor: stratumMeta.border,
                              fontSize: 9.8,
                            }}
                          >
                            {stratumMeta.label}
                          </span>
                        ) : (
                          <span className="ck-pill ck-pill-muted" data-testid="factory-runs-benchmark-ledger-status" data-variant={item.status}>
                            {item.measured && item.target_profile && item.model
                              ? `${item.target_profile} · ${item.model}`
                              : item.measured ? 'Unknown device or model' : item.tag}
                          </span>
                        )}
                      </td>
                      <td className="ck-mono" style={{ fontWeight: 700, color: '#991b1b' }}
                        data-testid="factory-runs-benchmark-ledger-decode" data-variant={item.delivery_id ?? item.cycle}>
                        {dp?.decodeRawTokS != null
                          ? `${dp.decodeRawDisplay} (${dp.decodeNormThr.toFixed(2)}×)`
                          : item.dimensions.decode.measured ? item.dimensions.decode.raw_display : 'Unavailable'}
                      </td>
                      <td className="ck-mono" style={{ fontWeight: 700, color: '#1e40af' }}
                        data-testid="factory-runs-benchmark-ledger-ttft" data-variant={item.delivery_id ?? item.cycle}>
                        {dp?.ttftNormLatency != null
                          ? `${dp.ttftRawDisplay} (${dp.ttftNormLatency.toFixed(2)}×)`
                          : item.dimensions.ttft.measured ? item.dimensions.ttft.raw_display : 'Unavailable'}
                      </td>
                      <td className="ck-mono" style={{ color: '#64748b', fontSize: 10.8 }}>
                        {dp?.decodeRawTokS != null ? `Decode ${dp.decodeNormI.toPrecision(3)} (${dp.decodeIntensitySource})` : ''}
                        {dp?.ttftNormLatency != null ? ` TTFT ${dp.ttftNormI.toFixed(2)} (modeled)` : ''}
                      </td>
                      <td
                        className="ck-mono"
                        style={{
                          color: item.dimensions.mem.guard_failed ? '#dc2626' : '#0f172a',
                          fontWeight: item.dimensions.mem.guard_failed ? 800 : 500,
                        }}
                      >
                        {item.dimensions.mem.measured ? item.dimensions.mem.raw_display : 'N/A'}
                      </td>
                      <td>
                        {dp ? (
                          <span
                            className={`ck-pill ${
                              dp.gateVerdict === 'PASS'
                                ? 'ck-pill-l2'
                                : dp.gateVerdict === 'FAIL'
                                  ? 'ck-pill-danger'
                                  : 'ck-pill-amber'
                            }`}
                            style={{ fontSize: 9.5 }}
                          >
                            {dp.gateVerdict}
                          </span>
                        ) : (
                          <span className="ck-pill ck-pill-muted">PENDING</span>
                        )}
                      </td>
                      <td>
                        <button
                          type="button"
                          className="ck-src-btn ck-src-btn-l2"
                          onClick={(e) => {
                            e.stopPropagation();
                            onOpenArtifact('lab_report', item);
                          }}
                        >
                          <FileText size={10} aria-hidden />
                          <span>report.json</span>
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Separate Hardware Track: Parallel Repo Factory (x86_64 DDR5 · :18400) */}
      {(focusDim === 'repo_factory' || repoBench.series.length > 0) && (
        <div className="ck-card" style={{ borderLeft: '4px solid #0d9488' }} data-testid="repo-factory-benchmark-ledger">
          <div className="ck-card-title">
            <span>Separate Hardware Stratum — Parallel Repo Factory (x86_64 DDR5 · Live :18400)</span>
            <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
              <span className="ck-pill ck-pill-l2 ck-mono">
                {repoBench.completedCount} verified · {repoBench.activeRunning ? 'running now' : 'idle (latest shown)'}
              </span>
              {onOpenTrackB && (
                <button type="button" className="ck-btn ck-btn-ghost" style={{ padding: '3px 9px', fontSize: 11 }} onClick={onOpenTrackB}>
                  Open Track B →
                </button>
              )}
            </div>
          </div>
          <div style={{ overflowX: 'auto' }}>
            <table className="ck-table">
              <thead>
                <tr>
                  <th>Run</th>
                  <th>Norm. Decode (vs 50.0 tok/s DDR5)</th>
                  <th>Useful Decode</th>
                  <th>Client TTFT</th>
                  <th>KV-Cartridge Speedup</th>
                  <th>Peak RSS</th>
                  <th>Parity</th>
                  <th>Host / Model</th>
                </tr>
              </thead>
              <tbody>
                {repoBench.series.length === 0 ? (
                  <tr>
                    <td colSpan={8} style={{ textAlign: 'center', color: '#64748b', padding: 14 }}>
                      Awaiting completed Track B runs from {trackBApiBase ?? ':18400'}.
                    </td>
                  </tr>
                ) : (
                  [...repoBench.series].reverse().map((pt) => (
                    <tr key={pt.runId} className={pt.guardPassed ? 'winner-row' : 'blocked-row'}>
                      <td>
                        <strong>{pt.label}</strong> · <span className="ck-mono" style={{ fontSize: 11 }}>{pt.runId}</span>
                      </td>
                      <td className="ck-mono" style={{ fontWeight: 800, color: pt.guardPassed ? '#0f766e' : '#dc2626' }}>
                        {(pt.decodeTokS / REPO_FACTORY_ROOFLINE_TOK_S).toFixed(2)}× ({pt.pct.toFixed(1)}%)
                      </td>
                      <td className="ck-mono">{pt.decodeTokS.toFixed(2)} tok/s</td>
                      <td className="ck-mono">{pt.ttftMs !== null ? `${pt.ttftMs.toFixed(1)} ms` : 'N/A'}</td>
                      <td className="ck-mono" style={{ color: '#059669', fontWeight: 700 }}>
                        {pt.cartridgeSpeedup !== null ? `${pt.cartridgeSpeedup.toFixed(2)}×` : 'N/A'}
                      </td>
                      <td className="ck-mono">
                        {pt.peakRssGib !== null ? `${pt.peakRssGib.toFixed(2)} / ${pt.maxRssGib}G` : 'N/A'}
                      </td>
                      <td>
                        <strong style={{ color: pt.parity === 'PASS' ? '#059669' : '#dc2626' }}>{pt.parity}</strong>
                      </td>
                      <td className="ck-mono" style={{ fontSize: 10.5, color: '#475569' }}>
                        {pt.hostname} · {pt.modelFilename}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
