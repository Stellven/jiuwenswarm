import { useEffect, useMemo, useRef, useState } from 'react';
import { CheckCircle2, Cpu, Pause, Play, RotateCcw, ShieldCheck, X } from 'lucide-react';
import type { HardwareModelProfileSpec } from './cockpitModel';

export const PLANNER_ORCHESTRATION_DURATION_MS = 16500;

interface PlannerDemoPlayerProps {
  activeProfile: HardwareModelProfileSpec;
  activeIntentId: string;
  activePlanId: string;
  onClose: () => void;
}

interface OrchestrationPhase {
  idx: number;
  startMs: number;
  endMs: number;
  short: string;
  title: string;
  subtitle: string;
  accent: string;
}

const PHASES: OrchestrationPhase[] = [
  {
    idx: 0,
    startMs: 0,
    endMs: 2800,
    short: '1. Intent Intake',
    title: '① Intent Contract Parsing (intent.contract/2)',
    subtitle: 'Reading frozen objective, active hardware target profile, and hard memory/parity constraints.',
    accent: '#38bdf8',
  },
  {
    idx: 1,
    startMs: 2800,
    endMs: 6400,
    short: '2. CC Binding',
    title: '② CC Roster Selection & Disjoint C × D × R Binding',
    subtitle: 'Assigning certified CCs to orthogonal Compute / Data / Runtime slots and pruning conflicting traits.',
    accent: '#a78bfa',
  },
  {
    idx: 2,
    startMs: 6400,
    endMs: 10800,
    short: '3. TaskGraph Build',
    title: '③ TaskGraph DAG Synthesis (factory.plan/1)',
    subtitle: 'Constructing parallel execution nodes, dependency edges, and SHA-256 node contracts from scratch.',
    accent: '#60a5fa',
  },
  {
    idx: 3,
    startMs: 10800,
    endMs: 14400,
    short: '4. TLC Gate',
    title: '④ 2-Pass TLC Formal Verification Gate',
    subtitle: 'Inspecting acyclicity, disjoint write-sets, hardware guards & reachability before unlocking the gate.',
    accent: '#34d399',
  },
  {
    idx: 4,
    startMs: 14400,
    endMs: 16500,
    short: '5. Scheduler Handoff',
    title: '⑤ Verified Plan Passage → Scheduler',
    subtitle: 'TLC Gate unlocked — sealed factory.plan/1 passes through to Scheduler for build & Lab dispatch.',
    accent: '#10b981',
  },
];

function clamp01(v: number): number {
  return Math.max(0, Math.min(1, v));
}

function easeOutBack(t: number): number {
  const c1 = 1.70158;
  const c3 = c1 + 1;
  return 1 + c3 * Math.pow(t - 1, 3) + c1 * Math.pow(t - 1, 2);
}

function easeOutCubic(t: number): number {
  return 1 - Math.pow(1 - clamp01(t), 3);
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
        if (next >= PLANNER_ORCHESTRATION_DURATION_MS) {
          setPlaying(false);
          return PLANNER_ORCHESTRATION_DURATION_MS;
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
  const computeCc = isBluezone ? 'backend.build_moe_block_fuser' : 'backend.build_mimo_sm121';
  const dataCc = isBluezone ? 'pack.granite_q2k_kvf16' : 'pack.mimo_iq2xs';
  const runtimeCc = isBluezone ? 'scheduler.dispatch_cdr_matrix' : 'scheduler.dispatch_spark_arm';

  // Stage 1: Intent Contract enters from left
  const pIntentEnter = easeOutCubic(progressBetween(elapsedMs, 0, 1100));
  const pIntentPacket = progressBetween(elapsedMs, 950, 2400);

  // Stage 2: CC cards materialize from nothing onto top rail (NO dim pre-rendered placeholders)
  const pCcC = progressBetween(elapsedMs, 2900, 3900);
  const pCcD = progressBetween(elapsedMs, 3800, 4800);
  const pCcR = progressBetween(elapsedMs, 4700, 5600);
  const pConflictIn = progressBetween(elapsedMs, 5200, 5750);
  const pConflictStrike = progressBetween(elapsedMs, 5750, 6250);
  const pConflictOut = progressBetween(elapsedMs, 6250, 6750);

  // Stage 3: Executable TaskGraph DAG constructed node-by-node & edge-by-edge from empty canvas
  const pNodePrep = progressBetween(elapsedMs, 6450, 7200);
  const pEdgeFork = progressBetween(elapsedMs, 7100, 7950);
  const pNodeBuild = progressBetween(elapsedMs, 7650, 8350);
  const pNodePack = progressBetween(elapsedMs, 8000, 8700);
  const pEdgeJoin = progressBetween(elapsedMs, 8600, 9400);
  const pNodeSeal = progressBetween(elapsedMs, 9150, 9850);
  const pEdgeDeliv = progressBetween(elapsedMs, 9750, 10350);
  const pNodeDeliv = progressBetween(elapsedMs, 10100, 10750);

  // Stage 4: Physical TLC Gate scanning -> unlocking -> doors sliding open!
  const pTlcScan = progressBetween(elapsedMs, 10850, 13450);
  const tlcStates = Math.round(pTlcScan * 1428);
  const tlcAllPassed = elapsedMs >= 13450;
  // Gate opening animation (doors physically retract vertically)
  const pGateOpen = easeOutCubic(progressBetween(elapsedMs, 13450, 14450));
  const shutterRetractPx = pGateOpen * 56; // Top shutter slides up 56px, bottom shutter slides down 56px

  const tlcChecks = [
    { label: 'Pass 1 · Acyclic DAG & Disjoint C/D/R Write-Sets', at: 11250 },
    { label: `Pass 2 · Hardware Guard (${guardShort}) & Parity`, at: 12000 },
    { label: 'Zero Self-Grading Path (Independent Lab Boundary)', at: 12750 },
    { label: 'Delivery Reachability → Scheduler (0 deadlocks)', at: 13400 },
  ];

  // Stage 5: Plan flies cleanly through the OPEN TLC Gate into Scheduler
  const pHandoff = progressBetween(elapsedMs, 14400, 16150);
  const isFinished = elapsedMs >= PLANNER_ORCHESTRATION_DURATION_MS;

  // Trace entries with ZERO second timestamps
  const traceEntries = useMemo(
    () => [
      { at: 150, tag: 'INTENT', color: '#38bdf8', text: `Ingested ${activeIntentId} (intent.contract/2) for ${activeProfile.id}` },
      { at: 1300, tag: 'GROUND', color: '#38bdf8', text: `Pinned target=${activeProfile.id} · model=${modelShort} · ${guardShort}` },
      { at: 3000, tag: 'C-SLOT', color: '#a78bfa', text: `Bound Compute CC → ${computeCc}` },
      { at: 3900, tag: 'D-SLOT', color: '#38bdf8', text: `Bound Data CC → ${dataCc} (disjoint file scope)` },
      { at: 4800, tag: 'R-SLOT', color: '#34d399', text: `Bound Runtime CC → ${runtimeCc}` },
      { at: 5750, tag: 'PRUNE', color: '#fbbf24', text: 'Rejected conflicting trait pair (R:graphs_off ⊥ R:cuda_graphs)' },
      { at: 6600, tag: 'SYNTH', color: '#60a5fa', text: 'Created root node: prepare_env' },
      { at: 7700, tag: 'SYNTH', color: '#60a5fa', text: 'Synthesized parallel branches: build_candidate ∥ pack_weights' },
      { at: 9200, tag: 'SYNTH', color: '#60a5fa', text: 'Converged fan-in → seal_release → deliver (factory.plan/1)' },
      { at: 11250, tag: 'TLC-1', color: '#34d399', text: 'TLC Gate Pass 1: acyclic DAG & C ∩ D ∩ R = ∅ verified' },
      { at: 13400, tag: 'TLC-2', color: '#34d399', text: 'TLC Gate Pass 2: 1,428 states · 0 deadlocks — GATE UNLOCKED' },
      { at: 14600, tag: 'HANDOFF', color: '#10b981', text: `${activePlanId} cleared TLC Gate → docked at Scheduler ✓` },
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

  const pct = (elapsedMs / PLANNER_ORCHESTRATION_DURATION_MS) * 100;

  // Helper for spring entrance transform around a node's center (cx, cy)
  const popTransform = (p: number, cx: number, cy: number) => {
    const s = 0.65 + 0.35 * easeOutBack(clamp01(p));
    return `translate(${cx} ${cy}) scale(${s.toFixed(3)}) translate(${-cx} ${-cy})`;
  };

  // Scanning beam Y coordinate inside the closed TLC gate
  const scanY = 44 + ((Math.sin(pTlcScan * Math.PI * 5) + 1) / 2) * 198;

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
      data-testid="planner-orchestration-stage"
    >
      {/* Top Bar — clean native title, ZERO seconds, ZERO "temp/demo" text */}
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
            <Cpu size={11} aria-hidden />
            <span>TASKGRAPH SYNTHESIS</span>
          </span>
          <span style={{ fontWeight: 800, fontSize: 13, color: '#f8fafc' }}>
            Intent → CC Orchestration → TLC Gate → Executable TaskGraph
          </span>
          <span
            className="ck-mono"
            style={{
              fontSize: 10.2,
              fontWeight: 800,
              color: isFinished ? '#34d399' : '#93c5fd',
              background: 'rgba(255,255,255,0.06)',
              padding: '2px 8px',
              borderRadius: 6,
            }}
            data-testid="planner-stage-status"
          >
            {isFinished ? 'SEALED ✓' : `STAGE ${currentPhase.idx + 1} / ${PHASES.length}`}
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
            data-testid="planner-stage-play-pause"
          >
            {playing ? <Pause size={11} aria-hidden /> : <Play size={11} aria-hidden />}
            <span>{playing ? 'Pause' : 'Start'}</span>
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
            data-testid="planner-stage-restart"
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
              border: '1px solid rgba(148, 163, 184, 0.35)',
              background: 'rgba(255,255,255,0.06)',
              color: '#cbd5e1',
              fontSize: 11,
              fontWeight: 700,
              cursor: 'pointer',
            }}
            data-testid="planner-stage-close"
          >
            <X size={11} aria-hidden />
            <span>Exit Demo</span>
          </button>
        </div>
      </div>

      {/* 5-Phase Scrubber */}
      <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginBottom: 8 }}>
        {PHASES.map((ph) => {
          const active = currentPhase.idx === ph.idx;
          const done = elapsedMs >= ph.endMs;
          return (
            <button
              key={ph.idx}
              type="button"
              onClick={() => {
                setElapsedMs(ph.startMs + 40);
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

      {/* Progress Line */}
      <div
        style={{
          height: 4,
          borderRadius: 999,
          background: 'rgba(148, 163, 184, 0.16)',
          overflow: 'hidden',
          marginBottom: 12,
        }}
      >
        <div
          style={{
            height: '100%',
            width: `${pct.toFixed(2)}%`,
            background: 'linear-gradient(90deg, #38bdf8 0%, #818cf8 45%, #34d399 100%)',
            transition: 'width 60ms linear',
          }}
        />
      </div>

      {/* Phase Narration */}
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

      {/* Main Stage: From-Scratch Orchestration Canvas + TLC Gate (Left) | Formal Proofs & Trace (Right) */}
      <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1.9fr) minmax(260px, 1fr)', gap: 12, alignItems: 'stretch' }}>
        <div
          style={{
            borderRadius: 10,
            border: '1px solid rgba(96, 165, 250, 0.24)',
            background: 'radial-gradient(circle at 46% 48%, rgba(30, 58, 138, 0.24), rgba(9, 14, 29, 0.94))',
            padding: '10px 10px 8px',
            display: 'flex',
            flexDirection: 'column',
            justifyContent: 'center',
          }}
        >
          <svg
            viewBox="0 0 880 286"
            width="100%"
            xmlns="http://www.w3.org/2000/svg"
            data-testid="planner-orchestration-svg"
          >
            <defs>
              <pattern id="po-dots" width="22" height="22" patternUnits="userSpaceOnUse">
                <circle cx="2" cy="2" r="0.9" fill="rgba(148,163,184,0.16)" />
              </pattern>
              <marker id="po-arr-b" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                <path d="M0 1 L10 5 L0 9 z" fill="#60a5fa" />
              </marker>
              <marker id="po-arr-g" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                <path d="M0 1 L10 5 L0 9 z" fill="#34d399" />
              </marker>
              <filter id="po-glow" x="-30%" y="-30%" width="160%" height="160%">
                <feGaussianBlur stdDeviation="3.5" result="blur" />
                <feMerge>
                  <feMergeNode in="blur" />
                  <feMergeNode in="SourceGraphic" />
                </feMerge>
              </filter>
              <clipPath id="po-gate-clip">
                <rect x="668" y="34" width="44" height="224" rx="6" />
              </clipPath>
            </defs>

            {/* Zone 1: Intent Input */}
            <rect x="8" y="10" width="128" height="264" rx="10" fill="rgba(56,189,248,0.04)" stroke="rgba(56,189,248,0.22)" strokeDasharray="4,4" />
            <text x="72" y="27" textAnchor="middle" fill="#38bdf8" fontSize="9.2" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">
              INTENT CONTRACT
            </text>

            {/* Zone 2: Empty-to-Assembled Planner Workspace */}
            <rect x="148" y="10" width="510" height="264" rx="10" fill="url(#po-dots)" stroke="rgba(96,165,250,0.28)" strokeWidth="1.2" />
            <text x="403" y="27" textAnchor="middle" fill="#93c5fd" fontSize="9.5" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">
              PLANNER WORKSPACE · {pNodeDeliv >= 1 ? 'TASKGRAPH ASSEMBLED (5 NODES · 6 EDGES)' : pCcC > 0 ? 'ORCHESTRATING C × D × R SLOTS' : 'AWAITING INTENT GROUNDING'}
            </text>

            {/* Zone 4: Scheduler Dock */}
            <rect
              x="724"
              y="10"
              width="148"
              height="264"
              rx="10"
              fill={pHandoff > 0.75 ? 'rgba(16,185,129,0.08)' : 'rgba(15,23,42,0.45)'}
              stroke={pHandoff > 0.75 ? '#10b981' : 'rgba(148,163,184,0.22)'}
              strokeDasharray={pHandoff > 0.75 ? undefined : '4,4'}
              strokeWidth={pHandoff > 0.75 ? 1.8 : 1.1}
            />
            <text x="798" y="27" textAnchor="middle" fill={pHandoff > 0.75 ? '#34d399' : '#64748b'} fontSize="9.2" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">
              SCHEDULER
            </text>

            {/* === STEP 1: INTENT CONTRACT SLIDES IN === */}
            <g transform={`translate(${(-24 * (1 - pIntentEnter)).toFixed(1)} 0)`} opacity={pIntentEnter}>
              <rect x="18" y="96" width="108" height="94" rx="10" fill="#0f2544" stroke="#38bdf8" strokeWidth="1.8" />
              <text x="72" y="118" textAnchor="middle" fill="#e0f2fe" fontSize="10" fontWeight="800">intent.contract/2</text>
              <text x="72" y="135" textAnchor="middle" fill="#38bdf8" fontSize="8.8" fontFamily="SF Mono,Menlo,monospace">{activeProfile.id}</text>
              <text x="72" y="150" textAnchor="middle" fill="#94a3b8" fontSize="8.3">{modelShort.slice(0, 17)}</text>
              <rect x="26" y="160" width="92" height="18" rx="5" fill="rgba(16,185,129,0.2)" />
              <text x="72" y="172" textAnchor="middle" fill="#6ee7b7" fontSize="8.2" fontWeight="700" fontFamily="SF Mono,Menlo,monospace">
                {guardShort.slice(0, 17)}
              </text>
            </g>

            {/* Intent -> Planner Intake Packet */}
            {pIntentPacket > 0 && (
              <>
                <line
                  x1="126"
                  y1="143"
                  x2="164"
                  y2="143"
                  stroke="#38bdf8"
                  strokeWidth="2.2"
                  strokeDasharray="40"
                  strokeDashoffset={40 * (1 - pIntentPacket)}
                  markerEnd={pIntentPacket > 0.85 ? 'url(#po-arr-b)' : undefined}
                />
                {pIntentPacket < 0.96 && (
                  <circle cx={126 + 38 * pIntentPacket} cy={143} r="4.8" fill="#38bdf8" filter="url(#po-glow)" />
                )}
              </>
            )}

            {/* Empty-canvas hint before Stage 2 begins */}
            {pCcC === 0 && (
              <text x="403" y="148" textAnchor="middle" fill="rgba(148,163,184,0.45)" fontSize="11" fontFamily="SF Mono,Menlo,monospace">
                Parsing intent contract &amp; grounding constraints...
              </text>
            )}

            {/* === STEP 2: CC SLOT CARDS MATERIALIZE ONE-BY-ONE (FROM NOTHING) === */}
            {pCcC > 0 && (
              <g transform={`translate(0 ${(-16 * (1 - easeOutCubic(pCcC))).toFixed(1)})`} opacity={pCcC}>
                <rect x="162" y="40" width="154" height="34" rx="7" fill="rgba(139,92,246,0.22)" stroke="#a78bfa" strokeWidth="1.3" />
                <text x="170" y="54" fill="#c4b5fd" fontSize="8.2" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">C_compute · BOUND</text>
                <text x="170" y="66" fill="#f1f5f9" fontSize="8" fontFamily="SF Mono,Menlo,monospace">{computeCc.slice(0, 24)}</text>
              </g>
            )}
            {pCcD > 0 && (
              <g transform={`translate(0 ${(-16 * (1 - easeOutCubic(pCcD))).toFixed(1)})`} opacity={pCcD}>
                <rect x="324" y="40" width="146" height="34" rx="7" fill="rgba(56,189,248,0.20)" stroke="#38bdf8" strokeWidth="1.3" />
                <text x="332" y="54" fill="#7dd3fc" fontSize="8.2" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">D_data · BOUND</text>
                <text x="332" y="66" fill="#f1f5f9" fontSize="8" fontFamily="SF Mono,Menlo,monospace">{dataCc.slice(0, 22)}</text>
              </g>
            )}
            {pCcR > 0 && (
              <g transform={`translate(0 ${(-16 * (1 - easeOutCubic(pCcR))).toFixed(1)})`} opacity={pCcR}>
                <rect x="478" y="40" width="166" height="34" rx="7" fill="rgba(52,211,153,0.18)" stroke="#34d399" strokeWidth="1.3" />
                <text x="486" y="54" fill="#6ee7b7" fontSize="8.2" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">R_runtime · BOUND</text>
                <text x="486" y="66" fill="#f1f5f9" fontSize="8" fontFamily="SF Mono,Menlo,monospace">{runtimeCc.slice(0, 25)}</text>
              </g>
            )}

            {/* Conflicting Trait Card: briefly appears, struck through, and pruned away */}
            {pConflictIn > 0 && pConflictOut < 1 && (
              <g opacity={pConflictIn * (1 - pConflictOut)}>
                <rect x="248" y="232" width="310" height="28" rx="6" fill="rgba(239,68,68,0.16)" stroke="#f87171" strokeWidth="1.2" />
                <text x="403" y="249" textAnchor="middle" fill="#fca5a5" fontSize="9.2" fontWeight="750" fontFamily="SF Mono,Menlo,monospace">
                  ✗ Pruned conflict: R:graphs_off ⊥ R:cuda_graphs
                </text>
                {pConflictStrike > 0 && (
                  <line
                    x1="262"
                    y1="246"
                    x2={262 + 282 * pConflictStrike}
                    y2="246"
                    stroke="#ef4444"
                    strokeWidth="2"
                  />
                )}
              </g>
            )}

            {/* === STEP 3: EXECUTABLE TASKGRAPH ASSEMBLED FROM ZERO (NO PRE-DRAWN GHOSTS) === */}

            {/* Node 1: prepare_env */}
            {pNodePrep > 0 && (
              <g transform={popTransform(pNodePrep, 214, 143)} opacity={pNodePrep}>
                <rect
                  x="166"
                  y="119"
                  width="96"
                  height="48"
                  rx="9"
                  fill={tlcAllPassed ? '#064e3b' : '#172554'}
                  stroke={tlcAllPassed ? '#34d399' : '#38bdf8'}
                  strokeWidth="1.8"
                />
                <text x="214" y="139" textAnchor="middle" fill="#f8fafc" fontSize="9.8" fontWeight="800">prepare_env</text>
                <text x="214" y="154" textAnchor="middle" fill={tlcAllPassed ? '#6ee7b7' : '#7dd3fc'} fontSize="8.2" fontFamily="SF Mono,Menlo,monospace">
                  n1 · ground
                </text>
              </g>
            )}

            {/* Fork Edges: prepare_env -> build_candidate & pack_weights */}
            {pEdgeFork > 0 && (
              <>
                <path
                  d="M 262 143 C 284 143, 284 112, 304 112"
                  fill="none"
                  stroke={tlcAllPassed ? '#34d399' : '#60a5fa'}
                  strokeWidth="2.2"
                  strokeDasharray="68"
                  strokeDashoffset={68 * (1 - pEdgeFork)}
                  markerEnd={pEdgeFork > 0.88 ? (tlcAllPassed ? 'url(#po-arr-g)' : 'url(#po-arr-b)') : undefined}
                />
                <path
                  d="M 262 143 C 284 143, 284 190, 304 190"
                  fill="none"
                  stroke={tlcAllPassed ? '#34d399' : '#60a5fa'}
                  strokeWidth="2.2"
                  strokeDasharray="68"
                  strokeDashoffset={68 * (1 - pEdgeFork)}
                  markerEnd={pEdgeFork > 0.88 ? (tlcAllPassed ? 'url(#po-arr-g)' : 'url(#po-arr-b)') : undefined}
                />
              </>
            )}

            {/* Node 2A: build_candidate */}
            {pNodeBuild > 0 && (
              <g transform={popTransform(pNodeBuild, 366, 112)} opacity={pNodeBuild}>
                <rect
                  x="308"
                  y="88"
                  width="116"
                  height="48"
                  rx="9"
                  fill={tlcAllPassed ? '#064e3b' : '#1e1b4b'}
                  stroke={tlcAllPassed ? '#34d399' : '#a78bfa'}
                  strokeWidth="1.8"
                />
                <text x="366" y="108" textAnchor="middle" fill="#f8fafc" fontSize="9.8" fontWeight="800">build_candidate</text>
                <text x="366" y="123" textAnchor="middle" fill={tlcAllPassed ? '#6ee7b7' : '#c4b5fd'} fontSize="8.2" fontFamily="SF Mono,Menlo,monospace">
                  C-slot · CCv2
                </text>
              </g>
            )}

            {/* Node 2B: pack_weights */}
            {pNodePack > 0 && (
              <g transform={popTransform(pNodePack, 366, 190)} opacity={pNodePack}>
                <rect
                  x="308"
                  y="166"
                  width="116"
                  height="48"
                  rx="9"
                  fill={tlcAllPassed ? '#064e3b' : '#0f2544'}
                  stroke={tlcAllPassed ? '#34d399' : '#38bdf8'}
                  strokeWidth="1.8"
                />
                <text x="366" y="186" textAnchor="middle" fill="#f8fafc" fontSize="9.8" fontWeight="800">pack_weights</text>
                <text x="366" y="201" textAnchor="middle" fill={tlcAllPassed ? '#6ee7b7' : '#7dd3fc'} fontSize="8.2" fontFamily="SF Mono,Menlo,monospace">
                  D-slot · SHA-256
                </text>
              </g>
            )}

            {/* Fan-in Edges: build & pack -> seal_release */}
            {pEdgeJoin > 0 && (
              <>
                <path
                  d="M 424 112 C 446 112, 446 143, 464 143"
                  fill="none"
                  stroke={tlcAllPassed ? '#34d399' : '#60a5fa'}
                  strokeWidth="2.2"
                  strokeDasharray="68"
                  strokeDashoffset={68 * (1 - pEdgeJoin)}
                  markerEnd={pEdgeJoin > 0.88 ? (tlcAllPassed ? 'url(#po-arr-g)' : 'url(#po-arr-b)') : undefined}
                />
                <path
                  d="M 424 190 C 446 190, 446 143, 464 143"
                  fill="none"
                  stroke={tlcAllPassed ? '#34d399' : '#60a5fa'}
                  strokeWidth="2.2"
                  strokeDasharray="68"
                  strokeDashoffset={68 * (1 - pEdgeJoin)}
                  markerEnd={pEdgeJoin > 0.88 ? (tlcAllPassed ? 'url(#po-arr-g)' : 'url(#po-arr-b)') : undefined}
                />
              </>
            )}

            {/* Node 3: seal_release */}
            {pNodeSeal > 0 && (
              <g transform={popTransform(pNodeSeal, 513, 143)} opacity={pNodeSeal}>
                <rect
                  x="468"
                  y="119"
                  width="90"
                  height="48"
                  rx="9"
                  fill={tlcAllPassed ? '#064e3b' : '#172554'}
                  stroke={tlcAllPassed ? '#34d399' : '#60a5fa'}
                  strokeWidth="1.8"
                />
                <text x="513" y="139" textAnchor="middle" fill="#f8fafc" fontSize="9.8" fontWeight="800">seal_release</text>
                <text x="513" y="154" textAnchor="middle" fill={tlcAllPassed ? '#6ee7b7' : '#93c5fd'} fontSize="8.2" fontFamily="SF Mono,Menlo,monospace">
                  sign-off
                </text>
              </g>
            )}

            {/* Edge: seal_release -> deliver */}
            {pEdgeDeliv > 0 && (
              <line
                x1="558"
                y1="143"
                x2="580"
                y2="143"
                stroke={tlcAllPassed ? '#34d399' : '#60a5fa'}
                strokeWidth="2.2"
                strokeDasharray="24"
                strokeDashoffset={24 * (1 - pEdgeDeliv)}
                markerEnd={pEdgeDeliv > 0.85 ? (tlcAllPassed ? 'url(#po-arr-g)' : 'url(#po-arr-b)') : undefined}
              />
            )}

            {/* Node 4: deliver */}
            {pNodeDeliv > 0 && (
              <g transform={popTransform(pNodeDeliv, 616, 143)} opacity={pNodeDeliv}>
                <rect
                  x="584"
                  y="119"
                  width="64"
                  height="48"
                  rx="9"
                  fill={tlcAllPassed ? '#065f46' : '#172554'}
                  stroke={tlcAllPassed ? '#34d399' : '#60a5fa'}
                  strokeWidth="2"
                />
                <text x="616" y="139" textAnchor="middle" fill="#f8fafc" fontSize="9.8" fontWeight="800">deliver</text>
                <text x="616" y="154" textAnchor="middle" fill="#6ee7b7" fontSize="8.1" fontFamily="SF Mono,Menlo,monospace">R-slot</text>
              </g>
            )}

            {/* === STEP 4: PHYSICAL TLC FORMAL VERIFICATION GATE (一道可开启的安全门) === */}
            <g data-testid="planner-tlc-gate">
              {/* Outer Gate Portal Frame */}
              <rect
                x="666"
                y="10"
                width="48"
                height="264"
                rx="8"
                fill="rgba(2,6,23,0.88)"
                stroke={pGateOpen > 0.6 ? '#34d399' : pTlcScan > 0 ? '#38bdf8' : '#f59e0b'}
                strokeWidth="2"
              />
              <text
                x="690"
                y="26"
                textAnchor="middle"
                fill={pGateOpen > 0.6 ? '#34d399' : pTlcScan > 0 ? '#38bdf8' : '#fbbf24'}
                fontSize="8.6"
                fontWeight="900"
                fontFamily="SF Mono,Menlo,monospace"
              >
                TLC GATE
              </text>

              {/* Open Doorway Glow Behind Retracting Shutters */}
              {pGateOpen > 0.05 && (
                <rect
                  x="670"
                  y="98"
                  width="40"
                  height="90"
                  rx="4"
                  fill="rgba(16,185,129,0.22)"
                  stroke="rgba(52,211,153,0.55)"
                  strokeDasharray="3,3"
                />
              )}

              {/* Clipped Retracting Upper & Lower Gate Shutters */}
              <g clipPath="url(#po-gate-clip)">
                {/* Upper Gate Door Leaf (slides UP when unlocked) */}
                <g transform={`translate(0 ${(-shutterRetractPx).toFixed(1)})`}>
                  <rect
                    x="670"
                    y="36"
                    width="40"
                    height="107"
                    rx="4"
                    fill={pTlcScan > 0 && !tlcAllPassed ? '#1e293b' : '#271a1a'}
                    stroke={pGateOpen > 0.6 ? '#34d399' : pTlcScan > 0 ? '#38bdf8' : '#f59e0b'}
                    strokeWidth="1.4"
                  />
                  {/* Horizontal shutter ribs */}
                  <line x1="675" y1="62" x2="705" y2="62" stroke="rgba(148,163,184,0.35)" strokeWidth="1.5" />
                  <line x1="675" y1="84" x2="705" y2="84" stroke="rgba(148,163,184,0.35)" strokeWidth="1.5" />
                  <line x1="675" y1="106" x2="705" y2="106" stroke="rgba(148,163,184,0.35)" strokeWidth="1.5" />
                  <line x1="675" y1="128" x2="705" y2="128" stroke={pGateOpen > 0.4 ? '#34d399' : '#f59e0b'} strokeWidth="2.5" />
                </g>

                {/* Lower Gate Door Leaf (slides DOWN when unlocked) */}
                <g transform={`translate(0 ${shutterRetractPx.toFixed(1)})`}>
                  <rect
                    x="670"
                    y="145"
                    width="40"
                    height="109"
                    rx="4"
                    fill={pTlcScan > 0 && !tlcAllPassed ? '#1e293b' : '#271a1a'}
                    stroke={pGateOpen > 0.6 ? '#34d399' : pTlcScan > 0 ? '#38bdf8' : '#f59e0b'}
                    strokeWidth="1.4"
                  />
                  <line x1="675" y1="160" x2="705" y2="160" stroke={pGateOpen > 0.4 ? '#34d399' : '#f59e0b'} strokeWidth="2.5" />
                  <line x1="675" y1="182" x2="705" y2="182" stroke="rgba(148,163,184,0.35)" strokeWidth="1.5" />
                  <line x1="675" y1="204" x2="705" y2="204" stroke="rgba(148,163,184,0.35)" strokeWidth="1.5" />
                  <line x1="675" y1="226" x2="705" y2="226" stroke="rgba(148,163,184,0.35)" strokeWidth="1.5" />
                </g>

                {/* Active TLC Laser Scan Beam while verifying */}
                {pTlcScan > 0 && !tlcAllPassed && (
                  <rect x="669" y={scanY} width="42" height="4" rx="2" fill="#38bdf8" filter="url(#po-glow)" />
                )}
              </g>

              {/* Center Lock / Open Badge on Gate */}
              <rect
                x="668"
                y="256"
                width="44"
                height="16"
                rx="4"
                fill={pGateOpen > 0.6 ? 'rgba(16,185,129,0.28)' : pTlcScan > 0 ? 'rgba(56,189,248,0.25)' : 'rgba(245,158,11,0.22)'}
              />
              <text
                x="690"
                y="267"
                textAnchor="middle"
                fill={pGateOpen > 0.6 ? '#6ee7b7' : pTlcScan > 0 ? '#7dd3fc' : '#fcd34d'}
                fontSize="7.6"
                fontWeight="900"
                fontFamily="SF Mono,Menlo,monospace"
              >
                {pGateOpen > 0.6 ? 'OPEN ✓' : pTlcScan > 0 ? 'CHECK…' : 'LOCKED'}
              </text>
            </g>

            {/* === STEP 5: SEALED PLAN PASSES THROUGH THE OPEN TLC GATE -> SCHEDULER === */}
            {pHandoff > 0 && (
              <>
                <line
                  x1="648"
                  y1="143"
                  x2="736"
                  y2="143"
                  stroke="#34d399"
                  strokeWidth="2.8"
                  strokeDasharray="92"
                  strokeDashoffset={92 * (1 - pHandoff)}
                  markerEnd={pHandoff > 0.85 ? 'url(#po-arr-g)' : undefined}
                />
                {pHandoff < 0.96 && (
                  <circle cx={648 + 88 * pHandoff} cy={143} r="5.5" fill="#34d399" filter="url(#po-glow)" />
                )}
              </>
            )}

            {/* Scheduler Receives Sealed Plan Once Gate Opens */}
            {pHandoff > 0.35 && (
              <g transform={popTransform(progressBetween(pHandoff, 0.35, 0.95), 798, 143)} opacity={progressBetween(pHandoff, 0.35, 0.95)}>
                <rect
                  x="738"
                  y="96"
                  width="120"
                  height="94"
                  rx="10"
                  fill="#064e3b"
                  stroke="#34d399"
                  strokeWidth="2.2"
                />
                <text x="798" y="118" textAnchor="middle" fill="#f8fafc" fontSize="10.2" fontWeight="800">factory.plan/1</text>
                <text x="798" y="135" textAnchor="middle" fill="#6ee7b7" fontSize="8.8" fontFamily="SF Mono,Menlo,monospace">5 nodes · 6 edges</text>
                <text x="798" y="150" textAnchor="middle" fill="#d1fae5" fontSize="8.4">TLC 2-Pass Cleared</text>
                <rect x="750" y="160" width="96" height="18" rx="5" fill="rgba(16,185,129,0.32)" />
                <text x="798" y="172" textAnchor="middle" fill="#a7f3d0" fontSize="8.4" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">
                  READY TO SEAL ✓
                </text>
              </g>
            )}
          </svg>
        </div>

        {/* Right: TLC Gate Formal Invariants + Live Orchestration Log (NO second timestamps) */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <div
            style={{
              borderRadius: 10,
              border: `1px solid ${pGateOpen > 0.6 ? 'rgba(52, 211, 153, 0.48)' : 'rgba(245, 158, 11, 0.32)'}`,
              background: 'rgba(15, 23, 42, 0.78)',
              padding: '9px 11px',
            }}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6 }}>
              <span
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 5,
                  fontSize: 10.5,
                  fontWeight: 800,
                  color: pGateOpen > 0.6 ? '#6ee7b7' : '#fcd34d',
                }}
              >
                <ShieldCheck size={12} aria-hidden />
                <span>TLC Gate · {pGateOpen > 0.6 ? 'UNLOCKED ✓' : pTlcScan > 0 ? 'VERIFYING' : 'LOCKED'}</span>
              </span>
              <span className="ck-mono" style={{ fontSize: 9.8, color: '#34d399', fontWeight: 700 }}>
                {tlcStates > 0 ? `${tlcStates.toLocaleString()} states` : 'standby'}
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
              maxHeight: 162,
              overflowY: 'auto',
            }}
            data-testid="planner-orchestration-trace"
          >
            <div style={{ fontSize: 9.6, fontWeight: 800, color: '#94a3b8', letterSpacing: '0.05em', marginBottom: 2 }}>
              PLANNER SYNTHESIS LOG
            </div>
            {visibleLogs.slice(-6).map((entry) => (
              <div key={`${entry.at}-${entry.tag}`} style={{ display: 'flex', gap: 6, fontSize: 9.8, lineHeight: 1.35 }}>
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
