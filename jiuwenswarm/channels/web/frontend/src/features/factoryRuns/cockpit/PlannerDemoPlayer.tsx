import { useEffect, useMemo, useRef, useState } from 'react';
import { CheckCircle2, Pause, Play, RotateCcw, ShieldCheck, Sparkles, X } from 'lucide-react';
import type { HardwareModelProfileSpec } from './cockpitModel';

export const PLANNER_DEMO_DURATION_MS = 16500;

interface PlannerDemoPlayerProps {
  activeProfile: HardwareModelProfileSpec;
  activeIntentId: string;
  activePlanId: string;
  onClose: () => void;
}

interface DemoPhase {
  idx: number;
  startMs: number;
  endMs: number;
  short: string;
  title: string;
  subtitle: string;
  accent: string;
}

const PHASES: DemoPhase[] = [
  {
    idx: 0,
    startMs: 0,
    endMs: 3000,
    short: '1. Intent',
    title: '① Intent Contract Intake (intent.contract/2)',
    subtitle: 'Ingesting frozen optimization objective, hardware target profile, and hard memory/parity guards.',
    accent: '#38bdf8',
  },
  {
    idx: 1,
    startMs: 3000,
    endMs: 6800,
    short: '2. CC Orchestrate',
    title: '② CC Roster Selection & Disjoint C × D × R Binding',
    subtitle: 'Matching certified CCs onto disjoint Compute / Data / Runtime slots & pruning conflicting traits.',
    accent: '#a78bfa',
  },
  {
    idx: 2,
    startMs: 6800,
    endMs: 11000,
    short: '3. TaskGraph DAG',
    title: '③ Executable TaskGraph DAG Assembly (factory.plan/1)',
    subtitle: 'Synthesizing parallel fan-out/fan-in execution nodes, dependency edges, and SHA-256 node contracts.',
    accent: '#60a5fa',
  },
  {
    idx: 3,
    startMs: 11000,
    endMs: 14200,
    short: '4. TLC Proof',
    title: '④ 2-Pass TLC Formal Safety & Reachability Proof',
    subtitle: 'Exhaustively verifying acyclicity, disjoint write-sets, memory guard enforcement & delivery reachability.',
    accent: '#34d399',
  },
  {
    idx: 4,
    startMs: 14200,
    endMs: 16500,
    short: '5. Seal → Sched',
    title: '⑤ Sealed plan.json Handoff → Scheduler',
    subtitle: 'TaskGraph frozen & cryptographically sealed for deterministic Scheduler build + Lab dispatch.',
    accent: '#10b981',
  },
];

function clamp01(v: number): number {
  return Math.max(0, Math.min(1, v));
}

function progressBetween(ms: number, start: number, end: number): number {
  if (end <= start) return ms >= end ? 1 : 0;
  return clamp01((ms - start) / (end - start));
}

export function PlannerDemoPlayer({
  activeProfile,
  activeIntentId,
  activePlanId,
  onClose,
}: PlannerDemoPlayerProps) {
  const [elapsedMs, setElapsedMs] = useState<number>(0);
  const [playing, setPlaying] = useState<boolean>(true);
  const rafRef = useRef<number | null>(null);
  const lastFrameRef = useRef<number | null>(null);

  useEffect(() => {
    if (!playing) {
      lastFrameRef.current = null;
      if (rafRef.current !== null) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
      return;
    }

    const tick = (now: number) => {
      if (lastFrameRef.current === null) {
        lastFrameRef.current = now;
      }
      const dt = Math.min(100, now - lastFrameRef.current);
      lastFrameRef.current = now;

      setElapsedMs((prev) => {
        const next = prev + dt;
        if (next >= PLANNER_DEMO_DURATION_MS) {
          setPlaying(false);
          return PLANNER_DEMO_DURATION_MS;
        }
        return next;
      });
      rafRef.current = requestAnimationFrame(tick);
    };

    rafRef.current = requestAnimationFrame(tick);
    return () => {
      if (rafRef.current !== null) {
        cancelAnimationFrame(rafRef.current);
        rafRef.current = null;
      }
    };
  }, [playing]);

  const currentPhase = useMemo(() => {
    for (let i = PHASES.length - 1; i >= 0; i -= 1) {
      if (elapsedMs >= PHASES[i].startMs) return PHASES[i];
    }
    return PHASES[0];
  }, [elapsedMs]);

  const isBluezone = activeProfile.id === 'bluezone-sm89';
  const modelShort = isBluezone ? 'Granite-4.0-H-Tiny' : 'MiMo (>200B MoE)';
  const guardShort = isBluezone ? 'VRAM ≤ 16,376 MiB' : 'cgroup ≤ 108 GiB';
  const computeCc = isBluezone ? 'backend.build_moe_block_fuser@1.0' : 'backend.build_mimo_sm121@1.0';
  const dataCc = isBluezone ? 'pack.granite_q2k_kvf16@1.2' : 'pack.mimo_iq2xs@1.1';
  const runtimeCc = isBluezone ? 'scheduler.dispatch_cdr_matrix@1.0' : 'scheduler.dispatch_spark_arm@1.0';

  // Per-element animation progress
  const pIntentPacket = progressBetween(elapsedMs, 200, 2200);
  const pNode0 = progressBetween(elapsedMs, 1400, 2600); // intent_intake / prepare_env
  const pCcC = progressBetween(elapsedMs, 3200, 4400);
  const pCcD = progressBetween(elapsedMs, 4100, 5300);
  const pCcR = progressBetween(elapsedMs, 5000, 6200);
  const pPruned = progressBetween(elapsedMs, 5800, 6600);

  const pEdge1 = progressBetween(elapsedMs, 6800, 7700); // prepare_env -> build_candidate & pack_weights
  const pNodeBuild = progressBetween(elapsedMs, 7300, 8200);
  const pNodePack = progressBetween(elapsedMs, 7700, 8600);
  const pEdge2 = progressBetween(elapsedMs, 8500, 9400); // build & pack -> verify_seal
  const pNodeSeal = progressBetween(elapsedMs, 9000, 9900);
  const pEdge3 = progressBetween(elapsedMs, 9800, 10600); // verify_seal -> deliver
  const pNodeDeliver = progressBetween(elapsedMs, 10200, 10900);

  const pTlcSweep = progressBetween(elapsedMs, 11000, 14000);
  const tlcStates = Math.round(pTlcSweep * 1428);
  const tlcChecks = [
    { label: 'Pass 1: Acyclic DAG & Disjoint C/D/R Write-Sets', at: 11400 },
    { label: `Pass 2: Hardware Guard (${guardShort}) & Parity Enforced`, at: 12200 },
    { label: 'Zero Self-Grading Path (Independent Lab Boundary)', at: 13000 },
    { label: 'Delivery Reachability → Scheduler Proven (0 deadlocks)', at: 13700 },
  ];

  const pHandoff = progressBetween(elapsedMs, 14200, 16100);
  const isFinished = elapsedMs >= PLANNER_DEMO_DURATION_MS;

  const traceEntries = useMemo(
    () => [
      { at: 200, tag: 'INTAKE', color: '#38bdf8', text: `Received ${activeIntentId} (intent.contract/2) for ${activeProfile.id}` },
      { at: 1500, tag: 'GROUND', color: '#38bdf8', text: `Bound target=${activeProfile.id} · model=${modelShort} · ${guardShort}` },
      { at: 3200, tag: 'ROSTER', color: '#a78bfa', text: `Selected C_compute → ${computeCc}` },
      { at: 4200, tag: 'ROSTER', color: '#a78bfa', text: `Selected D_data → ${dataCc} (disjoint file scope)` },
      { at: 5200, tag: 'ROSTER', color: '#a78bfa', text: `Selected R_runtime → ${runtimeCc}` },
      { at: 5900, tag: 'PRUNE', color: '#fbbf24', text: 'Pruned conflicting trait pair (R:graphs_off ⊥ R:cuda_graphs)' },
      { at: 7200, tag: 'DAG', color: '#60a5fa', text: 'Emitted parallel fork: prepare_env → [build_candidate, pack_weights]' },
      { at: 9000, tag: 'DAG', color: '#60a5fa', text: 'Converged fan-in: [build_candidate, pack_weights] → seal_release' },
      { at: 10200, tag: 'DAG', color: '#60a5fa', text: 'Attached terminal node: deliver → Scheduler (factory.plan/1)' },
      { at: 11400, tag: 'TLC-P1', color: '#34d399', text: 'TLC Pass 1 OK: 0 cycles, C ∩ D ∩ R = ∅ disjoint write-sets' },
      { at: 12900, tag: 'TLC-P2', color: '#34d399', text: 'TLC Pass 2 OK: 1,428 states explored · 0 deadlocks · 100% reachability' },
      { at: 14500, tag: 'SEALED', color: '#10b981', text: `Sealed ${activePlanId} (5 nodes, 6 edges) → handed off to Scheduler ✓` },
    ],
    [activeIntentId, activePlanId, activeProfile.id, computeCc, dataCc, guardShort, modelShort, runtimeCc],
  );

  const visibleLogs = traceEntries.filter((e) => elapsedMs >= e.at);

  const handleReplay = () => {
    setElapsedMs(0);
    setPlaying(true);
  };

  const handleTogglePlay = () => {
    if (isFinished) {
      handleReplay();
      return;
    }
    setPlaying((p) => !p);
  };

  const pct = (elapsedMs / PLANNER_DEMO_DURATION_MS) * 100;

  return (
    <div
      style={{
        borderRadius: 14,
        border: '1.5px solid #1e3a8a',
        background: 'linear-gradient(155deg, #090e1d 0%, #0f172a 58%, #101b33 100%)',
        color: '#f8fafc',
        padding: '14px 16px',
        boxShadow: '0 14px 36px rgba(15, 23, 42, 0.28)',
      }}
      data-testid="planner-demo-player"
    >
      {/* Top Control & Timeline Header */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 10, marginBottom: 10 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <span
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 5,
              padding: '3px 9px',
              borderRadius: 999,
              fontSize: 10,
              fontWeight: 800,
              letterSpacing: '0.04em',
              background: 'rgba(56, 189, 248, 0.16)',
              color: '#38bdf8',
              border: '1px solid rgba(56, 189, 248, 0.38)',
            }}
          >
            <Sparkles size={11} aria-hidden />
            <span>TEMP DEMO PLAYBACK · LIVE PLANNER UNTOUCHED</span>
          </span>
          <span style={{ fontWeight: 800, fontSize: 13, color: '#f8fafc' }}>
            Intent → CC Orchestration → Executable TaskGraph
          </span>
          <span
            className="ck-mono"
            style={{
              fontSize: 11,
              fontWeight: 800,
              color: isFinished ? '#34d399' : '#93c5fd',
              background: 'rgba(255,255,255,0.06)',
              padding: '2px 8px',
              borderRadius: 6,
            }}
            data-testid="planner-demo-clock"
          >
            {(elapsedMs / 1000).toFixed(1)}s / {(PLANNER_DEMO_DURATION_MS / 1000).toFixed(1)}s
          </span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <button
            type="button"
            onClick={handleTogglePlay}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 5,
              padding: '4px 10px',
              borderRadius: 7,
              border: '1px solid rgba(96, 165, 250, 0.45)',
              background: playing ? 'rgba(37, 99, 235, 0.35)' : 'rgba(16, 185, 129, 0.28)',
              color: '#ffffff',
              fontSize: 11,
              fontWeight: 700,
              cursor: 'pointer',
            }}
            data-testid="planner-demo-play-pause"
          >
            {playing ? <Pause size={11} aria-hidden /> : <Play size={11} aria-hidden />}
            <span>{playing ? 'Pause' : isFinished ? 'Replay' : 'Resume'}</span>
          </button>
          <button
            type="button"
            onClick={handleReplay}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 4,
              padding: '4px 9px',
              borderRadius: 7,
              border: '1px solid rgba(148, 163, 184, 0.35)',
              background: 'rgba(255,255,255,0.06)',
              color: '#e2e8f0',
              fontSize: 11,
              fontWeight: 650,
              cursor: 'pointer',
            }}
            data-testid="planner-demo-restart"
          >
            <RotateCcw size={11} aria-hidden />
            <span>Restart</span>
          </button>
          <button
            type="button"
            onClick={onClose}
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 4,
              padding: '4px 10px',
              borderRadius: 7,
              border: '1px solid rgba(248, 113, 113, 0.4)',
              background: 'rgba(239, 68, 68, 0.18)',
              color: '#fecaca',
              fontSize: 11,
              fontWeight: 700,
              cursor: 'pointer',
            }}
            data-testid="planner-demo-close"
          >
            <X size={11} aria-hidden />
            <span>Exit Demo</span>
          </button>
        </div>
      </div>

      {/* Interactive 5-Phase Scrubber & Progress Bar */}
      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginBottom: 8 }}>
        {PHASES.map((ph) => {
          const active = currentPhase.idx === ph.idx;
          const done = elapsedMs >= ph.endMs;
          return (
            <button
              key={ph.idx}
              type="button"
              onClick={() => {
                setElapsedMs(ph.startMs + 50);
                setPlaying(true);
              }}
              style={{
                flex: '1 1 120px',
                textAlign: 'left',
                padding: '5px 9px',
                borderRadius: 8,
                cursor: 'pointer',
                border: `1px solid ${active ? ph.accent : done ? 'rgba(52,211,153,0.45)' : 'rgba(148,163,184,0.2)'}`,
                background: active
                  ? 'rgba(37, 99, 235, 0.26)'
                  : done
                    ? 'rgba(16, 185, 129, 0.14)'
                    : 'rgba(255, 255, 255, 0.03)',
                color: active ? '#ffffff' : done ? '#6ee7b7' : '#94a3b8',
                fontSize: 10.5,
                fontWeight: active ? 800 : 650,
                transition: 'all 0.2s ease',
              }}
            >
              <span>{done ? '✓ ' : active ? '● ' : '○ '}</span>
              <span>{ph.short}</span>
            </button>
          );
        })}
      </div>

      {/* Smooth Continuous Progress Bar */}
      <div
        style={{
          height: 5,
          borderRadius: 999,
          background: 'rgba(148, 163, 184, 0.18)',
          overflow: 'hidden',
          marginBottom: 12,
        }}
      >
        <div
          style={{
            height: '100%',
            width: `${pct.toFixed(2)}%`,
            background: `linear-gradient(90deg, #38bdf8 0%, #818cf8 45%, #34d399 100%)`,
            transition: 'width 60ms linear',
          }}
        />
      </div>

      {/* Current Phase Narration Banner */}
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: 8,
          padding: '8px 12px',
          borderRadius: 9,
          background: 'rgba(30, 41, 59, 0.72)',
          borderLeft: `3px solid ${currentPhase.accent}`,
          marginBottom: 12,
        }}
      >
        <div>
          <div style={{ fontWeight: 800, fontSize: 12.2, color: currentPhase.accent }}>{currentPhase.title}</div>
          <div style={{ fontSize: 11, color: '#cbd5e1', marginTop: 2 }}>{currentPhase.subtitle}</div>
        </div>
        <span className="ck-mono" style={{ fontSize: 10.2, color: '#93c5fd' }}>
          {activeProfile.id} · {modelShort} · {guardShort}
        </span>
      </div>

      {/* Main Stage: Animated SVG TaskGraph Orchestration (Left) + Live Orchestrator Telemetry (Right) */}
      <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1.85fr) minmax(260px, 1fr)', gap: 12, alignItems: 'stretch' }}>
        {/* Left: Live Animated SVG Stage */}
        <div
          style={{
            borderRadius: 10,
            border: '1px solid rgba(96, 165, 250, 0.24)',
            background: 'radial-gradient(circle at 50% 45%, rgba(30, 58, 138, 0.25), rgba(9, 14, 29, 0.92))',
            padding: '10px 10px 8px',
            display: 'flex',
            flexDirection: 'column',
            justifyContent: 'space-between',
          }}
        >
          <svg
            viewBox="0 0 860 278"
            width="100%"
            xmlns="http://www.w3.org/2000/svg"
            data-testid="planner-demo-svg"
          >
            <defs>
              <marker id="pd-arr-b" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                <path d="M0 1 L10 5 L0 9 z" fill="#60a5fa" />
              </marker>
              <marker id="pd-arr-g" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                <path d="M0 1 L10 5 L0 9 z" fill="#34d399" />
              </marker>
              <filter id="pd-glow" x="-30%" y="-30%" width="160%" height="160%">
                <feGaussianBlur stdDeviation="3.5" result="blur" />
                <feMerge>
                  <feMergeNode in="blur" />
                  <feMergeNode in="SourceGraphic" />
                </feMerge>
              </filter>
            </defs>

            {/* Zone Dividers */}
            <rect x="10" y="10" width="136" height="256" rx="10" fill="rgba(56,189,248,0.05)" stroke="rgba(56,189,248,0.22)" strokeDasharray="4,4" />
            <text x="78" y="27" textAnchor="middle" fill="#38bdf8" fontSize="9.5" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">
              INTENT INPUT
            </text>

            <rect x="158" y="10" width="548" height="256" rx="10" fill="rgba(37,99,235,0.06)" stroke={pTlcSweep > 0.85 ? '#34d399' : 'rgba(96,165,250,0.32)'} strokeWidth={pTlcSweep > 0.85 ? 1.8 : 1.1} />
            <text x="432" y="27" textAnchor="middle" fill={pTlcSweep > 0.85 ? '#34d399' : '#93c5fd'} fontSize="9.8" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">
              PLANNER ORCHESTRATION ENGINE · {pTlcSweep > 0.85 ? 'TLC 2-PASS VERIFIED ✓' : 'SYNTHESIZING factory.plan/1'}
            </text>

            <rect x="718" y="10" width="132" height="256" rx="10" fill="rgba(16,185,129,0.05)" stroke={pHandoff > 0.7 ? '#10b981' : 'rgba(16,185,129,0.22)'} strokeDasharray={pHandoff > 0.7 ? undefined : '4,4'} strokeWidth={pHandoff > 0.7 ? 1.8 : 1} />
            <text x="784" y="27" textAnchor="middle" fill="#34d399" fontSize="9.5" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">
              SCHEDULER DOCK
            </text>

            {/* Intent Contract Box (Left Zone) */}
            <g>
              <rect x="22" y="90" width="112" height="92" rx="10" fill="#0f2544" stroke="#38bdf8" strokeWidth="1.8" />
              <text x="78" y="112" textAnchor="middle" fill="#e0f2fe" fontSize="10.5" fontWeight="800">intent.contract/2</text>
              <text x="78" y="129" textAnchor="middle" fill="#38bdf8" fontSize="9" fontFamily="SF Mono,Menlo,monospace">{activeProfile.id}</text>
              <text x="78" y="144" textAnchor="middle" fill="#94a3b8" fontSize="8.6">{modelShort.slice(0, 18)}</text>
              <rect x="31" y="154" width="94" height="18" rx="5" fill="rgba(16,185,129,0.2)" />
              <text x="78" y="166" textAnchor="middle" fill="#6ee7b7" fontSize="8.6" fontWeight="700" fontFamily="SF Mono,Menlo,monospace">
                {guardShort.slice(0, 18)}
              </text>
            </g>

            {/* Animated Intent -> Planner Intake Edge & Packet */}
            <line
              x1="134"
              y1="136"
              x2="174"
              y2="136"
              stroke="#38bdf8"
              strokeWidth="2.2"
              strokeDasharray="44"
              strokeDashoffset={44 * (1 - pIntentPacket)}
              markerEnd={pIntentPacket > 0.85 ? 'url(#pd-arr-b)' : undefined}
            />
            {pIntentPacket > 0.02 && pIntentPacket < 0.98 && (
              <circle cx={134 + 40 * pIntentPacket} cy={136} r="5" fill="#38bdf8" filter="url(#pd-glow)" />
            )}

            {/* CC Roster Strip inside Planner Top */}
            <g opacity={pCcC > 0 ? 1 : 0.18}>
              <rect x="176" y="40" width="160" height="32" rx="7" fill={pCcC > 0.8 ? 'rgba(139,92,246,0.24)' : 'rgba(148,163,184,0.08)'} stroke={pCcC > 0.8 ? '#a78bfa' : '#334155'} strokeWidth="1.2" />
              <text x="184" y="53" fill="#c4b5fd" fontSize="8.3" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">C_compute {pCcC > 0.8 ? '✓' : '…'}</text>
              <text x="184" y="65" fill="#e2e8f0" fontSize="8.2" fontFamily="SF Mono,Menlo,monospace">{computeCc.slice(0, 25)}</text>
            </g>
            <g opacity={pCcD > 0 ? 1 : 0.18}>
              <rect x="346" y="40" width="154" height="32" rx="7" fill={pCcD > 0.8 ? 'rgba(56,189,248,0.22)' : 'rgba(148,163,184,0.08)'} stroke={pCcD > 0.8 ? '#38bdf8' : '#334155'} strokeWidth="1.2" />
              <text x="354" y="53" fill="#7dd3fc" fontSize="8.3" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">D_data {pCcD > 0.8 ? '✓' : '…'}</text>
              <text x="354" y="65" fill="#e2e8f0" fontSize="8.2" fontFamily="SF Mono,Menlo,monospace">{dataCc.slice(0, 23)}</text>
            </g>
            <g opacity={pCcR > 0 ? 1 : 0.18}>
              <rect x="510" y="40" width="180" height="32" rx="7" fill={pCcR > 0.8 ? 'rgba(52,211,153,0.20)' : 'rgba(148,163,184,0.08)'} stroke={pCcR > 0.8 ? '#34d399' : '#334155'} strokeWidth="1.2" />
              <text x="518" y="53" fill="#6ee7b7" fontSize="8.3" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">R_runtime {pCcR > 0.8 ? '✓' : '…'}</text>
              <text x="518" y="65" fill="#e2e8f0" fontSize="8.2" fontFamily="SF Mono,Menlo,monospace">{runtimeCc.slice(0, 28)}</text>
            </g>

            {/* Pruned Trait Conflict Badge */}
            {pPruned > 0.1 && (
              <g opacity={pPruned}>
                <rect x="176" y="232" width="514" height="24" rx="6" fill="rgba(245,158,11,0.12)" stroke="rgba(251,191,36,0.4)" />
                <text x="433" y="247" textAnchor="middle" fill="#fcd34d" fontSize="9.2" fontWeight="700" fontFamily="SF Mono,Menlo,monospace">
                  {pTlcSweep > 0.1
                    ? `TLC Model Checker: ${tlcStates.toLocaleString()} states explored · 0 deadlocks · C ∩ D ∩ R = ∅ disjoint ✓`
                    : 'Trait Pruner: rejected R:graphs_off ⊥ R:cuda_graphs · verified disjoint C/D/R write-sets ✓'}
                </text>
              </g>
            )}

            {/* === EXECUTABLE TASKGRAPH DAG NODES & EDGES === */}

            {/* Node 1: prepare_env */}
            <g opacity={0.12 + 0.88 * pNode0}>
              <rect
                x="178"
                y="113"
                width="102"
                height="48"
                rx="9"
                fill={pTlcSweep > 0.3 ? '#064e3b' : '#172554'}
                stroke={pTlcSweep > 0.3 ? '#34d399' : '#38bdf8'}
                strokeWidth="1.8"
              />
              <text x="229" y="133" textAnchor="middle" fill="#f8fafc" fontSize="10" fontWeight="800">prepare_env</text>
              <text x="229" y="149" textAnchor="middle" fill={pTlcSweep > 0.3 ? '#6ee7b7' : '#7dd3fc'} fontSize="8.4" fontFamily="SF Mono,Menlo,monospace">
                {pTlcSweep > 0.3 ? 'TLC PASS ✓' : 'n1 · ground'}
              </text>
            </g>

            {/* Fork Edges: prepare_env -> build_candidate & pack_weights */}
            {pEdge1 > 0 && (
              <>
                <path
                  d="M 280 137 C 304 137, 304 108, 326 108"
                  fill="none"
                  stroke={pTlcSweep > 0.45 ? '#34d399' : '#60a5fa'}
                  strokeWidth="2.2"
                  strokeDasharray="72"
                  strokeDashoffset={72 * (1 - pEdge1)}
                  markerEnd={pEdge1 > 0.9 ? (pTlcSweep > 0.45 ? 'url(#pd-arr-g)' : 'url(#pd-arr-b)') : undefined}
                />
                <path
                  d="M 280 137 C 304 137, 304 186, 326 186"
                  fill="none"
                  stroke={pTlcSweep > 0.45 ? '#34d399' : '#60a5fa'}
                  strokeWidth="2.2"
                  strokeDasharray="72"
                  strokeDashoffset={72 * (1 - pEdge1)}
                  markerEnd={pEdge1 > 0.9 ? (pTlcSweep > 0.45 ? 'url(#pd-arr-g)' : 'url(#pd-arr-b)') : undefined}
                />
              </>
            )}

            {/* Node 2A: build_candidate (C-slot) */}
            <g opacity={0.1 + 0.9 * pNodeBuild}>
              <rect
                x="330"
                y="84"
                width="124"
                height="48"
                rx="9"
                fill={pTlcSweep > 0.55 ? '#064e3b' : '#1e1b4b'}
                stroke={pTlcSweep > 0.55 ? '#34d399' : '#a78bfa'}
                strokeWidth="1.8"
              />
              <text x="392" y="104" textAnchor="middle" fill="#f8fafc" fontSize="10" fontWeight="800">build_candidate</text>
              <text x="392" y="120" textAnchor="middle" fill={pTlcSweep > 0.55 ? '#6ee7b7' : '#c4b5fd'} fontSize="8.4" fontFamily="SF Mono,Menlo,monospace">
                {pTlcSweep > 0.55 ? 'DISJOINT ✓' : 'C-slot · CCv2'}
              </text>
            </g>

            {/* Node 2B: pack_weights (D-slot) */}
            <g opacity={0.1 + 0.9 * pNodePack}>
              <rect
                x="330"
                y="162"
                width="124"
                height="48"
                rx="9"
                fill={pTlcSweep > 0.55 ? '#064e3b' : '#0f2544'}
                stroke={pTlcSweep > 0.55 ? '#34d399' : '#38bdf8'}
                strokeWidth="1.8"
              />
              <text x="392" y="182" textAnchor="middle" fill="#f8fafc" fontSize="10" fontWeight="800">pack_weights</text>
              <text x="392" y="198" textAnchor="middle" fill={pTlcSweep > 0.55 ? '#6ee7b7' : '#7dd3fc'} fontSize="8.4" fontFamily="SF Mono,Menlo,monospace">
                {pTlcSweep > 0.55 ? 'SHA-256 ✓' : 'D-slot · quant'}
              </text>
            </g>

            {/* Fan-in Edges: build & pack -> seal_release */}
            {pEdge2 > 0 && (
              <>
                <path
                  d="M 454 108 C 476 108, 476 137, 496 137"
                  fill="none"
                  stroke={pTlcSweep > 0.7 ? '#34d399' : '#60a5fa'}
                  strokeWidth="2.2"
                  strokeDasharray="72"
                  strokeDashoffset={72 * (1 - pEdge2)}
                  markerEnd={pEdge2 > 0.9 ? (pTlcSweep > 0.7 ? 'url(#pd-arr-g)' : 'url(#pd-arr-b)') : undefined}
                />
                <path
                  d="M 454 186 C 476 186, 476 137, 496 137"
                  fill="none"
                  stroke={pTlcSweep > 0.7 ? '#34d399' : '#60a5fa'}
                  strokeWidth="2.2"
                  strokeDasharray="72"
                  strokeDashoffset={72 * (1 - pEdge2)}
                  markerEnd={pEdge2 > 0.9 ? (pTlcSweep > 0.7 ? 'url(#pd-arr-g)' : 'url(#pd-arr-b)') : undefined}
                />
              </>
            )}

            {/* Node 3: seal_release */}
            <g opacity={0.1 + 0.9 * pNodeSeal}>
              <rect
                x="500"
                y="113"
                width="96"
                height="48"
                rx="9"
                fill={pTlcSweep > 0.78 ? '#064e3b' : '#172554'}
                stroke={pTlcSweep > 0.78 ? '#34d399' : '#60a5fa'}
                strokeWidth="1.8"
              />
              <text x="548" y="133" textAnchor="middle" fill="#f8fafc" fontSize="10" fontWeight="800">seal_release</text>
              <text x="548" y="149" textAnchor="middle" fill={pTlcSweep > 0.78 ? '#6ee7b7' : '#93c5fd'} fontSize="8.2" fontFamily="SF Mono,Menlo,monospace">
                {pTlcSweep > 0.78 ? 'VERIFIED ✓' : 'sign-off'}
              </text>
            </g>

            {/* Edge: seal_release -> deliver */}
            {pEdge3 > 0 && (
              <line
                x1="596"
                y1="137"
                x2="622"
                y2="137"
                stroke={pTlcSweep > 0.85 ? '#34d399' : '#60a5fa'}
                strokeWidth="2.2"
                strokeDasharray="30"
                strokeDashoffset={30 * (1 - pEdge3)}
                markerEnd={pEdge3 > 0.85 ? (pTlcSweep > 0.85 ? 'url(#pd-arr-g)' : 'url(#pd-arr-b)') : undefined}
              />
            )}

            {/* Node 4: deliver */}
            <g opacity={0.1 + 0.9 * pNodeDeliver}>
              <rect
                x="626"
                y="113"
                width="68"
                height="48"
                rx="9"
                fill={pHandoff > 0.3 ? '#065f46' : '#172554'}
                stroke={pTlcSweep > 0.85 ? '#34d399' : '#60a5fa'}
                strokeWidth="2"
              />
              <text x="660" y="133" textAnchor="middle" fill="#f8fafc" fontSize="10" fontWeight="800">deliver</text>
              <text x="660" y="149" textAnchor="middle" fill="#6ee7b7" fontSize="8.2" fontFamily="SF Mono,Menlo,monospace">R-slot</text>
            </g>

            {/* Final Handoff Edge -> Scheduler Dock */}
            {pHandoff > 0 && (
              <>
                <line
                  x1="694"
                  y1="137"
                  x2="730"
                  y2="137"
                  stroke="#34d399"
                  strokeWidth="2.6"
                  strokeDasharray="40"
                  strokeDashoffset={40 * (1 - pHandoff)}
                  markerEnd={pHandoff > 0.8 ? 'url(#pd-arr-g)' : undefined}
                />
                {pHandoff > 0.02 && pHandoff < 0.98 && (
                  <circle cx={694 + 36 * pHandoff} cy={137} r="5.5" fill="#34d399" filter="url(#pd-glow)" />
                )}
              </>
            )}

            {/* Scheduler Dock Box (Right Zone) */}
            <g opacity={0.35 + 0.65 * pHandoff}>
              <rect
                x="732"
                y="90"
                width="106"
                height="92"
                rx="10"
                fill={pHandoff > 0.85 ? '#064e3b' : '#0f172a'}
                stroke={pHandoff > 0.85 ? '#34d399' : '#475569'}
                strokeWidth={pHandoff > 0.85 ? 2.2 : 1.4}
              />
              <text x="785" y="112" textAnchor="middle" fill="#f8fafc" fontSize="10.5" fontWeight="800">Scheduler</text>
              <text x="785" y="128" textAnchor="middle" fill="#6ee7b7" fontSize="8.8" fontFamily="SF Mono,Menlo,monospace">factory.plan/1</text>
              <text x="785" y="144" textAnchor="middle" fill="#cbd5e1" fontSize="8.4">5 nodes · 6 edges</text>
              <rect x="742" y="154" width="86" height="18" rx="5" fill={pHandoff > 0.85 ? 'rgba(16,185,129,0.3)' : 'rgba(148,163,184,0.12)'} />
              <text x="785" y="166" textAnchor="middle" fill={pHandoff > 0.85 ? '#6ee7b7' : '#94a3b8'} fontSize="8.5" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">
                {pHandoff > 0.85 ? 'SEALED ✓' : 'AWAITING'}
              </text>
            </g>
          </svg>
        </div>

        {/* Right: Formal TLC Proofs + Live Planner Orchestration Log */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {/* TLC Proof Checklist */}
          <div
            style={{
              borderRadius: 10,
              border: '1px solid rgba(52, 211, 153, 0.25)',
              background: 'rgba(15, 23, 42, 0.78)',
              padding: '9px 11px',
            }}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6 }}>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 10.5, fontWeight: 800, color: '#6ee7b7' }}>
                <ShieldCheck size={12} aria-hidden />
                <span>2-Pass TLC Formal Verification</span>
              </span>
              <span className="ck-mono" style={{ fontSize: 9.8, color: '#34d399', fontWeight: 700 }}>
                {tlcStates.toLocaleString()} states
              </span>
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              {tlcChecks.map((chk) => {
                const passed = elapsedMs >= chk.at;
                return (
                  <div
                    key={chk.label}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      gap: 6,
                      fontSize: 10,
                      color: passed ? '#d1fae5' : '#64748b',
                      fontWeight: passed ? 700 : 500,
                      transition: 'color 0.25s ease',
                    }}
                  >
                    <CheckCircle2 size={11} style={{ color: passed ? '#34d399' : '#475569', flexShrink: 0 }} aria-hidden />
                    <span>{chk.label}</span>
                  </div>
                );
              })}
            </div>
          </div>

          {/* Live Planner Trace Log */}
          <div
            style={{
              flex: 1,
              borderRadius: 10,
              border: '1px solid rgba(148, 163, 184, 0.2)',
              background: 'rgba(2, 6, 23, 0.78)',
              padding: '8px 10px',
              display: 'flex',
              flexDirection: 'column',
              gap: 4,
              maxHeight: 158,
              overflowY: 'auto',
            }}
            data-testid="planner-demo-trace-log"
          >
            <div style={{ fontSize: 9.6, fontWeight: 800, color: '#94a3b8', letterSpacing: '0.05em', marginBottom: 2 }}>
              LIVE PLANNER ORCHESTRATION TRACE
            </div>
            {visibleLogs.slice(-6).map((entry) => (
              <div key={`${entry.at}-${entry.tag}`} style={{ display: 'flex', gap: 6, fontSize: 9.8, lineHeight: 1.35 }}>
                <span className="ck-mono" style={{ color: '#64748b', flexShrink: 0 }}>
                  +{(entry.at / 1000).toFixed(1)}s
                </span>
                <span className="ck-mono" style={{ color: entry.color, fontWeight: 800, flexShrink: 0 }}>
                  [{entry.tag}]
                </span>
                <span style={{ color: '#e2e8f0' }}>{entry.text}</span>
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
