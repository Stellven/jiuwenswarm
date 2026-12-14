import { useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, CheckCircle2, FileText, Lock, Play, RotateCcw, Sparkles } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import {
  MAX_UPLOAD_FILE_BYTES,
  MAX_UPLOAD_TOTAL_BYTES,
  isPdfFile,
  uploadFile,
} from './softwareFactoryApi';
import {
  extractOverlayFromError,
  readPlanDocs,
  stage0Api,
  type Stage0AdvisorOption,
  type Stage0OverlayCheck,
  type Stage0Session,
  type Stage0State,
  type Stage0TargetsResponse,
} from './stage0Api';
import {
  canCompileStage0,
  canLockStage0,
  computeMemoryFeasibility,
  extractOptionAnchors,
  formatStage0Cell,
  isStage0InputsDirty,
  remainingBlockingCount,
  sortStage0Questions,
  stage0InputsSignature,
} from './stage0Model';
import {
  DRAWER_TABS,
  Stage0AdvisorBody,
  Stage0ConflictTables,
  Stage0DefaultsTable,
  Stage0MemoryBarBody,
  Stage0OntologyTabBody,
  Stage0TargetBadges,
  type DrawerTab,
} from './Stage0DrawerContent';

const ALLOWED_DOC_RE = /\.(md|txt|pdf)$/i;
type BusyKind = '' | 'plan' | 'update' | 'lock' | 'compile';

const stateTone = (s: Stage0State) =>
  s === 'HANDOFF_TO_STAGE1_COMPILER' ? 'is-good' : s === 'AWAIT_CONFIRMATION' ? 'is-warn' : 'is-info';
const errMsg = (e: unknown) => String(e instanceof Error ? e.message : e);

export function Stage0IntakePanel({
  targetsData,
  targetsError,
  envReady,
  compilerBusy,
  onCompiled,
}: {
  targetsData: Stage0TargetsResponse | null;
  targetsError?: string;
  envReady: boolean;
  compilerBusy: boolean;
  onCompiled: (intentId: string) => void | Promise<void>;
}) {
  const { i18n } = useTranslation();
  const t = useMemo(() => i18n.getFixedT('en'), [i18n]);
  const [targetId, setTargetId] = useState('');
  const [harnessName, setHarnessName] = useState('');
  const [prompt, setPrompt] = useState('');
  const [docFiles, setDocFiles] = useState<File[]>([]);
  const [slug, setSlug] = useState('');
  const [repo, setRepo] = useState('');
  const [revision, setRevision] = useState('');
  const [codeDir, setCodeDir] = useState('');
  const [sessionState, setSessionState] = useState<{ session: Stage0Session; inputsKey: string } | null>(null);
  const [failedOverlay, setFailedOverlay] = useState<Stage0OverlayCheck | null>(null);
  const [drawerTab, setDrawerTab] = useState<DrawerTab>('fields');
  const [busyKind, setBusyKind] = useState<BusyKind>('');
  const [error, setError] = useState('');
  const [lockError, setLockError] = useState('');
  const reqSeqRef = useRef(0);

  useEffect(() => () => { reqSeqRef.current += 1; }, []);

  const session = sessionState?.session ?? null;
  const analyzedInputsKey = sessionState?.inputsKey ?? null;
  const targets = targetsData?.targets ?? [];
  const harnesses = targetsData?.harnesses ?? [];
  const supportedProfiles = targetsData?.planner_supported_profiles ?? [];
  const selectedTarget = useMemo(() => targets.find((x) => x.id === targetId) ?? null, [targets, targetId]);
  const plan = session?.stage0_plan ?? null;
  const sortedQuestions = useMemo(() => sortStage0Questions(plan?.questions ?? []), [plan?.questions]);
  const advisorById = useMemo(
    () => new Map<string, Stage0AdvisorOption>((plan?.advisor_options ?? []).map((o) => [o.id, o])),
    [plan?.advisor_options],
  );
  const memory = useMemo(() => (plan ? computeMemoryFeasibility(plan.system_facts) : null), [plan]);
  const currentInputsKey = useMemo(
    () =>
      stage0InputsSignature({
        targetId,
        harnessName,
        prompt,
        docFiles,
        slug,
        revision,
        repo,
      }),
    [targetId, harnessName, prompt, docFiles, slug, revision, repo],
  );
  const blockingRemaining = remainingBlockingCount(session);
  const locked = Boolean(session?.locked);
  const inputsLocked = locked || busyKind === 'lock';
  const inputsDirty = isStage0InputsDirty(session, analyzedInputsKey, currentInputsKey);
  const lockAllowed = canLockStage0(session) && !inputsDirty;
  const compileAllowed = canCompileStage0(session);
  const busyAction = busyKind !== '';
  const answersDisabled = locked || busyAction || inputsDirty;
  const activeOverlay = session?.overlay_check ?? failedOverlay;
  const answerEntries = Object.entries(plan?.answers ?? {}).filter(([, v]) => v != null);
  let lockBtnLabel = t('softwareFactory.stage0.lockBtn');
  if (busyKind === 'lock') lockBtnLabel = t('softwareFactory.stage0.locking');
  else if (inputsDirty) lockBtnLabel = t('softwareFactory.stage0.lockBtnStale');
  else if (blockingRemaining > 0 && !locked) {
    lockBtnLabel = t('softwareFactory.stage0.lockBtnBlocked', { count: blockingRemaining });
  }

  const runSequenced = async (
    kind: BusyKind,
    work: (isCurrent: () => boolean) => Promise<void>,
    onErr?: (err: unknown) => void,
  ) => {
    const seq = ++reqSeqRef.current;
    const isCurrent = () => seq === reqSeqRef.current;
    setBusyKind(kind);
    setError('');
    if (kind !== 'compile') {
      setLockError('');
      setFailedOverlay(null);
    }
    try {
      await work(isCurrent);
    } catch (err) {
      if (!isCurrent()) return;
      if (onErr) onErr(err);
      else setError(errMsg(err));
    } finally {
      if (isCurrent()) setBusyKind('');
    }
  };

  const handleAddDocs = (picked: FileList | null) => {
    if (!picked || inputsLocked) return;
    const seen = new Set(docFiles.map((f) => f.name.toLowerCase()));
    const valid: File[] = [];
    const bad: string[] = [];
    for (const file of Array.from(picked)) {
      if (!ALLOWED_DOC_RE.test(file.name)) bad.push(file.name);
      else if (!seen.has(file.name.toLowerCase())) {
        seen.add(file.name.toLowerCase());
        valid.push(file);
      }
    }
    setError(bad.length ? t('softwareFactory.stage0.unsupportedDocs', { names: bad.join(', ') }) : '');
    if (valid.length) setDocFiles((prev) => [...prev, ...valid]);
  };

  const handleAnalyze = () => {
    const text = prompt.trim();
    if (!text) return;
    const requestInputsKey = currentInputsKey;
    void runSequenced('plan', async (isCurrent) => {
      const docs = docFiles.length ? await readPlanDocs(docFiles) : undefined;
      if (!isCurrent()) return;
      const next = await stage0Api.createPlan({
        text,
        ...(session && !session.locked ? { session_id: session.id } : {}),
        ...(targetId ? { target: targetId } : {}),
        ...(harnessName ? { harness: harnessName } : {}),
        ...(slug.trim() ? { slug: slug.trim() } : {}),
        ...(repo.trim() ? { repo: repo.trim() } : {}),
        ...(revision.trim() ? { revision: revision.trim() } : {}),
        ...(docs ? { docs } : {}),
      });
      if (isCurrent()) {
        setSessionState({ session: next, inputsKey: requestInputsKey });
      }
    });
  };

  const handleAnswer = (questionId: string, value: string | null) => {
    if (!session || answersDisabled) return;
    void runSequenced('update', async (isCurrent) => {
      const next = await stage0Api.confirmSession(session.id, { answers: { [questionId]: value }, lock: false });
      if (isCurrent()) setSessionState((prev) => (prev ? { ...prev, session: next } : null));
    });
  };

  const handleLock = () => {
    if (!session || !lockAllowed || busyAction) return;
    void runSequenced(
      'lock',
      async (isCurrent) => {
        const next = await stage0Api.confirmSession(session.id, { lock: true });
        if (!isCurrent()) return;
        if (next.overlay_check && !next.overlay_check.ok) {
          setFailedOverlay(next.overlay_check);
          setLockError(next.overlay_check.conclusion || t('softwareFactory.stage0.overlayFailed'));
          setSessionState((prev) => (prev ? { ...prev, session: { ...next, locked: false } } : null));
        } else {
          setSessionState((prev) => (prev ? { ...prev, session: next } : null));
        }
      },
      (err) => {
        const diag = extractOverlayFromError(err);
        if (diag) setFailedOverlay(diag);
        setLockError(errMsg(err));
      },
    );
  };

  const handleCompile = () => {
    if (!session || !canCompileStage0(session)) return;
    if (
      docFiles.some((f) => f.size > MAX_UPLOAD_FILE_BYTES) ||
      docFiles.reduce((sum, f) => sum + f.size, 0) > MAX_UPLOAD_TOTAL_BYTES
    ) {
      setError(t('softwareFactory.intent.resources.sizeLimit'));
      return;
    }
    void runSequenced('compile', async (isCurrent) => {
      const uploadedDocs = docFiles.length
        ? await Promise.all(docFiles.map((file) => uploadFile({ file, role: 'reference' })))
        : undefined;
      if (!isCurrent()) return;
      const res = await stage0Api.compileSession(session.id, {
        ...(uploadedDocs ? { docs: uploadedDocs } : {}),
        ...(codeDir.trim() ? { code_dir: { path: codeDir.trim(), role: 'local_project' } } : {}),
      });
      if (!isCurrent()) return;
      setSessionState((prev) =>
        prev ? { ...prev, session: { ...prev.session, compiled_intent_id: res.id } } : prev,
      );
      await onCompiled(res.id);
    });
  };

  const handleReset = () => {
    reqSeqRef.current += 1;
    setSessionState(null);
    setFailedOverlay(null);
    setBusyKind('');
    setError('');
    setLockError('');
    setDrawerTab('fields');
  };

  return (
    <div className="sf-stage0-wrap" data-testid="sf-stage0-panel">
      <div className="sf-card sf-stage0-step">
        <div className="sf-stage0-header">
          <div>
            <p className="factory-story-kicker" style={{ margin: 0 }}>{t('softwareFactory.stage0.step1Kicker')}</p>
            <h2 style={{ margin: '2px 0 0', fontSize: 16 }}>{t('softwareFactory.stage0.title')}</h2>
          </div>
          {session && (
            <button type="button" className="planner-btn" onClick={handleReset} data-testid="sf-stage0-reset-btn">
              <RotateCcw size={13} aria-hidden /> {t('softwareFactory.stage0.startOver')}
            </button>
          )}
        </div>
        <p className="factory-muted" style={{ margin: 0, fontSize: 12.5 }}>{t('softwareFactory.stage0.subtitle')}</p>
        {targetsError && <div className="planner-badge is-warn">{t('softwareFactory.stage0.targetsUnavailable', { error: targetsError })}</div>}

        <div className="sf-meta-grid">
          <label className="factory-planner-field">
            <span>{t('softwareFactory.stage0.targetLabel')}</span>
            <select className="sf-meta-input" value={targetId} disabled={inputsLocked} onChange={(e) => setTargetId(e.target.value)} data-testid="sf-stage0-target-select">
              <option value="">{t('softwareFactory.stage0.targetAutoDetect')}</option>
              {targets.map((tgt) => <option key={tgt.id} value={tgt.id}>{tgt.title} ({tgt.id})</option>)}
            </select>
          </label>
          <label className="factory-planner-field">
            <span>{t('softwareFactory.stage0.harnessLabel')}</span>
            <select className="sf-meta-input" value={harnessName} disabled={inputsLocked} onChange={(e) => setHarnessName(e.target.value)} data-testid="sf-stage0-harness-select">
              <option value="">{t('softwareFactory.stage0.harnessAuto')}</option>
              {harnesses.map((h) => (
                <option key={h.config_name} value={h.config_name}>
                  {h.config_name} ({h.context_length != null ? `${h.context_length} tok` : 'context UNSET'} · {h.quality_tasks.length} tasks)
                </option>
              ))}
            </select>
          </label>
        </div>

        {selectedTarget && (
          <div className="sf-stage0-anchors" data-testid="sf-stage0-target-meta">
            <Stage0TargetBadges target={selectedTarget} supportedProfiles={supportedProfiles} t={t} />
          </div>
        )}

        <label className="factory-planner-field">
          <span>{t('softwareFactory.stage0.promptLabel')}</span>
          <textarea className="planner-json-textarea" style={{ minHeight: 92 }} disabled={inputsLocked} value={prompt} onChange={(e) => setPrompt(e.target.value)} placeholder={t('softwareFactory.stage0.promptPlaceholder')} data-testid="sf-stage0-prompt" />
        </label>

        <div className="sf-stage0-doc-row">
          <label className="factory-planner-field">
            <span>{t('softwareFactory.stage0.docsLabel')}</span>
            <input type="file" multiple accept=".md,.txt,.pdf" disabled={inputsLocked} onChange={(e) => { handleAddDocs(e.target.files); e.target.value = ''; }} data-testid="sf-stage0-docs-input" />
          </label>
          <small className="factory-muted">{t('softwareFactory.stage0.docsHint')}</small>
        </div>

        {docFiles.length > 0 && (
          <div className="sf-stage0-doc-list">
            {docFiles.map((file, idx) => (
              <span key={file.name} className="sf-stage0-doc-chip">
                <FileText size={12} aria-hidden /> <code>{file.name}</code>
                <small>{isPdfFile(file) ? t('softwareFactory.stage0.pdfMetaNote') : `${file.size} B`}</small>
                {!locked && <button type="button" className="sf-stage0-chip-remove" disabled={inputsLocked} aria-label={t('softwareFactory.intent.resources.removeFile', { name: file.name })} onClick={() => setDocFiles((p) => p.filter((_, i) => i !== idx))}>x</button>}
              </span>
            ))}
          </div>
        )}

        <details className="sf-resource-panel">
          <summary>{t('softwareFactory.stage0.advancedAnchors')}</summary>
          <div className="sf-meta-grid">
            <label className="factory-planner-field"><span>{t('softwareFactory.intent.slugField')}</span><input className="sf-meta-input" disabled={inputsLocked} value={slug} onChange={(e) => setSlug(e.target.value)} data-testid="sf-stage0-slug-input" /></label>
            <label className="factory-planner-field"><span>{t('softwareFactory.intent.revisionField')}</span><input className="sf-meta-input" disabled={inputsLocked} value={revision} onChange={(e) => setRevision(e.target.value)} data-testid="sf-stage0-revision-input" /></label>
            <label className="factory-planner-field"><span>{t('softwareFactory.intent.repoField')}</span><input className="sf-meta-input" disabled={inputsLocked} value={repo} onChange={(e) => setRepo(e.target.value)} data-testid="sf-stage0-repo-input" /></label>
            <label className="factory-planner-field"><span>{t('softwareFactory.intent.resources.codeDir')}</span><input className="sf-meta-input" disabled={busyKind === 'lock'} value={codeDir} onChange={(e) => setCodeDir(e.target.value)} data-testid="sf-stage0-code-dir-input" /></label>
          </div>
        </details>

        <div className="sf-stage0-actions">
          <button type="button" className="planner-btn is-primary" disabled={!prompt.trim() || busyAction || locked} onClick={handleAnalyze} data-testid="sf-stage0-plan-btn">
            <Sparkles size={14} aria-hidden /> {busyKind === 'plan' ? t('softwareFactory.stage0.analyzing') : t('softwareFactory.stage0.analyzeBtn')}
          </button>
        </div>
        {error && <div className="factory-error" role="alert">{error}</div>}
      </div>

      {session && plan && memory && (
        <div className="sf-card sf-stage0-step">
          <div className="sf-stage0-header">
            <div>
              <p className="factory-story-kicker" style={{ margin: 0 }}>{t('softwareFactory.stage0.step2Kicker')} · {session.id}</p>
              <h3 style={{ margin: '2px 0 0', fontSize: 15 }}>
                {plan.system_facts.model_title ?? plan.slug}{plan.system_facts.hardware_title ? ` · ${plan.system_facts.hardware_title}` : ''}
              </h3>
            </div>
            <div className="sf-stage0-anchors">
              {busyKind === 'update' && <span className="planner-badge">{t('softwareFactory.stage0.updating')}</span>}
              <span className={`planner-badge ${stateTone(session.state)}`} data-testid="sf-stage0-state">{session.state}</span>
            </div>
          </div>

          {inputsDirty && (
            <div className="sf-stage0-notice" role="status" data-testid="sf-stage0-dirty-notice">
              <AlertTriangle size={14} aria-hidden />
              <span>{t('softwareFactory.stage0.inputsDirtyNotice')}</span>
            </div>
          )}

          <div className="sf-stage0-memory" data-testid="sf-stage0-memory-bar">
            <Stage0MemoryBarBody memory={memory} t={t} />
          </div>

          {plan.system_facts.planner_seam && !plan.system_facts.planner_seam.planner_compatible && (
            <div className="sf-stage0-notice">
              <AlertTriangle size={14} aria-hidden />
              <span>{plan.system_facts.planner_seam.reason || t('softwareFactory.stage0.plannerCompatNo', { profile: plan.system_facts.planner_seam.profile ?? 'unknown', supported: supportedProfiles.join(', ') })}</span>
            </div>
          )}

          {plan.open_policy_questions.length > 0 && (
            <div className="sf-stage0-notice" data-testid="sf-stage0-policy-notice">
              <AlertTriangle size={14} aria-hidden />
              <div>
                <strong>{t('softwareFactory.stage0.policyNoticeTitle')}</strong>
                {plan.open_policy_questions.map((oq) => (
                  <p key={oq.id} style={{ margin: '4px 0 0', fontSize: 12 }}><code>{oq.id}</code> — {oq.summary}</p>
                ))}
              </div>
            </div>
          )}

          {plan.conflicts.length > 0 && (
            <div className="sf-stage0-conflicts" data-testid="sf-stage0-conflicts">
              <strong>{t('softwareFactory.stage0.conflictsTitle')}</strong>
              <Stage0ConflictTables conflicts={plan.conflicts} t={t} />
            </div>
          )}

          {answerEntries.length > 0 && (
            <div className="sf-stage0-answers">
              <span className="factory-muted" style={{ fontSize: 11.5, fontWeight: 600 }}>{t('softwareFactory.stage0.confirmedAnswers')}:</span>
              {answerEntries.map(([key, val]) => (
                <span key={key} className="sf-stage0-doc-chip">
                  <code>{key}={formatStage0Cell(val)}</code>
                  {!locked && <button type="button" className="sf-stage0-chip-remove" disabled={answersDisabled} aria-label={t('softwareFactory.stage0.clearAnswer', { key })} onClick={() => handleAnswer(key, null)}>x</button>}
                </span>
              ))}
            </div>
          )}

          {sortedQuestions.length === 0 && !inputsDirty && (
            <div className="sf-banner-good">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12.5, fontWeight: 600 }}>
                <CheckCircle2 size={14} aria-hidden /> {locked ? t('softwareFactory.stage0.lockedReadyBanner') : t('softwareFactory.stage0.allResolvedBanner')}
              </span>
            </div>
          )}
          {sortedQuestions.length > 0 && (
            <div className="sf-stage0-questions">
              {sortedQuestions.map((q) => (
                <div key={q.id} className="sf-stage0-question" data-testid={`sf-stage0-question-${q.id}`}>
                  <div className="sf-stage0-header">
                    <strong style={{ fontSize: 13 }}>{q.prompt}</strong>
                    <span className={`planner-badge ${q.blocking ? 'is-bad' : 'is-info'}`}>
                      {q.blocking ? t('softwareFactory.stage0.blockingBadge') : t('softwareFactory.stage0.optionalBadge')}
                    </span>
                  </div>
                  {q.detail && <p className="factory-muted" style={{ margin: '2px 0 8px', fontSize: 12 }}>{q.detail}</p>}
                  {q.options.length === 0 ? (
                    <p className="factory-muted" style={{ margin: 0, fontSize: 12 }}>{t('softwareFactory.stage0.editPromptToResolve')}</p>
                  ) : (
                    <div className="sf-stage0-options">
                      {q.options.map((opt) => {
                        const adv = advisorById.get(opt.id);
                        const anchors = extractOptionAnchors(opt, advisorById, q.id);
                        const selected = plan.answers?.[q.id] !== undefined && String(plan.answers[q.id]) === opt.id;
                        const rec = Boolean(opt.recommended || q.recommended_option_id === opt.id);
                        return (
                          <button
                            key={opt.id}
                            type="button"
                            aria-pressed={selected}
                            disabled={answersDisabled}
                            className={`sf-stage0-option ${selected ? 'is-selected' : ''}`}
                            onClick={() => handleAnswer(q.id, opt.id)}
                            data-testid={`sf-stage0-option-${q.id}-${opt.id}`}
                          >
                            <div className="sf-stage0-option-head">
                              <strong>{opt.label}</strong>
                              {rec && <span className="planner-badge is-good">{t('softwareFactory.stage0.recommended')}</span>}
                            </div>
                            {anchors.length > 0 && (
                              <div className="sf-stage0-anchors">
                                {anchors.map((a) => <code key={a.key} className="sf-stage0-anchor">{a.key}={a.value}</code>)}
                              </div>
                            )}
                            {adv ? <Stage0AdvisorBody advisor={adv} t={t} /> : opt.description ? <small className="factory-muted">{opt.description}</small> : null}
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}

          <details className="sf-resource-panel">
            <summary>{t('softwareFactory.stage0.defaultsAndRejected', { defaults: plan.folded_defaults.length, rejected: plan.rejected_extractions.length })}</summary>
            <Stage0DefaultsTable plan={plan} t={t} />
          </details>

          <details className="sf-resource-panel sf-stage0-drawer" data-testid="sf-stage0-ontology-drawer">
            <summary>{t('softwareFactory.stage0.drawerTitle')}</summary>
            <div className="planner-subnav-tabs" role="tablist" style={{ flexWrap: 'wrap' }}>
              {DRAWER_TABS.map((tab) => (
                <button key={tab} type="button" role="tab" aria-selected={drawerTab === tab} className="planner-subnav-tab" onClick={() => setDrawerTab(tab)}>
                  {t(`softwareFactory.stage0.drawerTabs.${tab}`)}
                </button>
              ))}
            </div>
            <Stage0OntologyTabBody tab={drawerTab} session={session} plan={plan} activeOverlay={activeOverlay} t={t} />
          </details>

          <div className="sf-stage0-commit">
            <p className="factory-story-kicker" style={{ margin: '0 0 6px' }}>{t('softwareFactory.stage0.step3Kicker')}</p>
            {lockError && (
              <div className="factory-error" role="alert" data-testid="sf-stage0-overlay-error" style={{ marginBottom: 8 }}>
                <strong>{lockError}</strong>
                {failedOverlay && failedOverlay.blocking_issues.length > 0 && (
                  <ul style={{ margin: '6px 0 0', paddingLeft: 18, fontSize: 12 }}>
                    {failedOverlay.blocking_issues.map((iss, idx) => <li key={`${iss.path}-${idx}`}><code>{iss.path}</code>: {iss.message}</li>)}
                  </ul>
                )}
              </div>
            )}
            <div className="sf-stage0-actions">
              <button type="button" className="planner-btn" disabled={!lockAllowed || busyAction} onClick={handleLock} data-testid="sf-stage0-lock-btn">
                <Lock size={14} aria-hidden /> {lockBtnLabel}
              </button>
              <button type="button" className="planner-btn is-primary" disabled={!compileAllowed || !envReady || compilerBusy || busyAction} onClick={handleCompile} data-testid="sf-stage0-compile-btn">
                <Play size={14} aria-hidden /> {busyKind === 'compile' ? t('softwareFactory.stage0.compiling') : t('softwareFactory.stage0.compileBtn')}
              </button>
              {session.compiled_intent_id && <span className="planner-badge is-good">{t('softwareFactory.stage0.compiledRunBadge', { id: session.compiled_intent_id })}</span>}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
