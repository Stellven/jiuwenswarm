import { useEffect, useState, type FormEvent } from 'react';
import { ArrowRight, Box, CircleAlert, ExternalLink, GitFork, GitPullRequest, Network, Radio } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import {
  capsuleSwarmApi,
  type DiscoveryBuildJob,
  type CapsuleSwarmResult,
  type CapsuleSwarmRun,
  type SwarmManufactureJob,
  type SwarmManufactureTarget,
} from './softwareFactoryApi';
import { capsuleSwarmHref, recordHref } from './softwareFactoryNav';
import './capsuleSwarm.css';

const ACTIVE = new Set(['queued', 'running', 'selecting', 'extracting', 'reviewing']);
const POSITIVE = new Set(['completed', 'passed', 'succeeded', 'admitted', 'experimental_admitted']);
const NEGATIVE = new Set(['failed', 'interrupted', 'rejected', 'expired', 'timed_out',
  'capability_gap_unfilled', 'repair_rejected']);
const COMPLETE = new Set([...POSITIVE, ...NEGATIVE, 'partial']);

function repositoryName(repo: string): string {
  try {
    return new URL(repo).pathname.replace(/^\/|\/$|\.git$/g, '') || repo;
  } catch {
    return repo;
  }
}

function runDate(timestamp: CapsuleSwarmRun['created_at'], language: string): string {
  const date = new Date(typeof timestamp === 'number' && timestamp < 1e12 ? timestamp * 1000 : timestamp);
  if (Number.isNaN(date.getTime())) return '';
  return date.toLocaleString(language, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

function SwarmStatus({ status }: { status: string }) {
  const { t } = useTranslation();
  const tone = POSITIVE.has(status)
    ? 'success'
    : status === 'partial' || status === 'launch_unconfirmed'
      ? 'warning'
      : NEGATIVE.has(status)
        ? 'error'
        : ACTIVE.has(status)
          ? 'active'
          : 'idle';
  return (
    <span
      className="swarm-status"
      data-tone={tone}
      data-testid="factory-runs-capsule-swarm-status"
      data-variant={status}
    >
      <span aria-hidden="true" />
      {t(`softwareFactory.swarm.status.${status}`, { defaultValue: status.replace(/[_-]/g, ' ') })}
    </span>
  );
}

function citationHref(run: CapsuleSwarmRun, proposal: CapsuleSwarmResult['proposal']): string | undefined {
  if (!/^https:\/\/github\.com\/[\w-]+\/[\w.-]+$/.test(run.repo)) return;
  if (!run.revision || !/^[\da-f]{40}$/i.test(run.revision)) return;
  const parts = proposal.source_path.split('/');
  if (parts.some((part) => !part || part === '.' || part === '..')) return;
  return `${run.repo}/blob/${run.revision}/${parts.map(encodeURIComponent).join('/')}#L${proposal.line}`;
}

const MANUFACTURING = new Set(['queued', 'running', 'awaiting_rsi']);
const manufactureKey = (option: SwarmManufactureTarget) => `${option.factory_run_id}:${option.request_id}`;

function BuildCapsule({ runId, lane }: { runId: string; lane: string }) {
  const { t } = useTranslation();
  const key = 'softwareFactory.swarm.build';
  const [job, setJob] = useState<DiscoveryBuildJob | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    const poll = async () => {
      try {
        const result = await capsuleSwarmApi.buildStatus(runId, lane, controller.signal);
        if (controller.signal.aborted) return;
        setJob(result.job);
        setError('');
        if (result.job?.status === 'queued' || result.job?.status === 'running') {
          timer = window.setTimeout(() => void poll(), 3000);
        }
      } catch (problem) {
        if (!controller.signal.aborted) setError(problem instanceof Error ? problem.message : String(problem));
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    };
    void poll();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [runId, lane, refresh]);

  async function build() {
    if (loading) return;
    setLoading(true);
    setError('');
    try {
      setJob(await capsuleSwarmApi.build(runId, lane));
      setRefresh((n) => n + 1);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : String(problem));
    } finally {
      setLoading(false);
    }
  }

  const retry = job?.status === 'failed' || job?.status === 'interrupted';
  return (
    <div className="swarm-build" data-testid="factory-runs-capsule-swarm-build">
      {(!job || retry) && (
        <button type="button" className="swarm-launch" disabled={loading} onClick={() => void build()}
                data-testid="factory-runs-capsule-swarm-build-submit">
          {t(`${key}.${retry ? 'retry' : 'start'}`)}
        </button>
      )}
      {job && <div role="status" data-testid="factory-runs-capsule-swarm-build-status">
        <strong>{t(`${key}.${job.status}`)}</strong>
        {job.stage && job.status === 'running' && <span> · {job.stage.replace(/_/g, ' ')}</span>}
        {job.qualification && <p>{t(`${key}.checks`, {
          passed: job.qualification.checks.filter((check) => check.passed).length,
          total: job.qualification.checks.length,
        })}</p>}
        {job.error && <p className="swarm-error">{job.error}</p>}
        {(['bundle.zip', 'records.json'] as const).filter((name) => job.artifacts?.includes(name)).map((name) =>
          <a key={name} href={capsuleSwarmApi.buildArtifact(runId, lane, name)}
             data-testid={`factory-runs-capsule-swarm-build-${name === 'bundle.zip' ? 'bundle' : 'records'}`}>
            {t(`${key}.${name === 'bundle.zip' ? 'bundle' : 'records'}`)}
          </a>)}
      </div>}
      {error && <p role="alert" className="swarm-error">{error}{' '}
        <button type="button" onClick={() => setRefresh((n) => n + 1)}>{t('softwareFactory.swarm.retry')}</button>
      </p>}
    </div>
  );
}

function SwarmManufacture({ runId, lane }: { runId: string; lane: string }) {
  const { t } = useTranslation();
  const key = 'softwareFactory.swarm.manufacture';
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [options, setOptions] = useState<SwarmManufactureTarget[]>([]);
  const [jobs, setJobs] = useState<SwarmManufactureJob[]>([]);
  const [choice, setChoice] = useState('');
  const [error, setError] = useState('');
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    let timer: number;
    const poll = async () => {
      try {
        const result = await capsuleSwarmApi.manufactures(runId, lane, controller.signal);
        if (controller.signal.aborted) return;
        setOptions(result.options);
        setJobs(result.jobs);
        setError('');
        if (result.jobs.some((job) => MANUFACTURING.has(job.status))) {
          timer = window.setTimeout(() => void poll(), 2_000);
        }
      } catch (problem) {
        if (!controller.signal.aborted) setError(problem instanceof Error ? problem.message : String(problem));
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    };
    setLoading(true);
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [open, refresh, runId, lane]);

  const target = options.find((option) => manufactureKey(option) === choice)
    ?? (options.length === 1 ? options[0] : undefined);

  async function manufacture(candidate: SwarmManufactureTarget) {
    if (submitting) return;
    setSubmitting(true);
    setError('');
    try {
      const job = await capsuleSwarmApi.manufacture(runId, lane, candidate);
      setJobs((previous) => [job, ...previous.filter((item) => manufactureKey(item) !== manufactureKey(job))]);
      setOptions((previous) => previous.filter((option) => manufactureKey(option) !== manufactureKey(job)));
      setRefresh((current) => current + 1);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : String(problem));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <details className="swarm-manufacture" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary data-testid="factory-runs-capsule-swarm-manufacture-toggle">{t(`${key}.label`)}</summary>
      {loading && options.length === 0 && jobs.length === 0 && <p role="status">{t(`${key}.loading`)}</p>}
      {error && <p role="alert" className="swarm-error">{error}</p>}
      {!loading && !error && options.length === 0 && jobs.length === 0 && <p>{t(`${key}.noIntake`)}</p>}
      {options.length > 0 && (
        <form className="swarm-manufacture-form" onSubmit={(event) => {
          event.preventDefault();
          if (target) void manufacture(target);
        }}>
          <label>
            {t(`${key}.request`)}
            <select
              value={target ? manufactureKey(target) : ''}
              onChange={(event) => setChoice(event.target.value)}
              disabled={submitting}
              data-testid="factory-runs-capsule-swarm-manufacture-target"
            >
              <option value="" disabled>{t(`${key}.choose`)}</option>
              {options.map((option) => (
                <option key={manufactureKey(option)} value={manufactureKey(option)}>
                  {option.task_id} / {option.node_id} · {option.cc} · {option.request_id.slice(0, 8)}
                </option>
              ))}
            </select>
          </label>
          <button className="swarm-launch" type="submit" disabled={submitting || !target}
                  data-testid="factory-runs-capsule-swarm-manufacture-submit">
            {t(`${key}.${submitting ? 'starting' : 'start'}`)}
          </button>
        </form>
      )}
      {jobs.length > 0 && (
        <ul className="swarm-manufacture-jobs">
          {jobs.map((job) => (
            <li key={manufactureKey(job)} data-testid="factory-runs-capsule-swarm-manufacture-job">
              <SwarmStatus status={job.status} />
              <strong>{job.cc}</strong>
              {job.release && <code>{job.release}</code>}
              {job.reason && <p>{job.reason}</p>}
              <a href={recordHref(job.factory_run_id, job.request_id)}>{t(`${key}.requestLink`)}</a>
              {job.record_id && job.record_id !== job.request_id && (
                <a href={recordHref(job.factory_run_id, job.record_id)}>{t(`${key}.traceLink`)}</a>
              )}
              {job.status === 'launch_unconfirmed' && (
                <button type="button" className="swarm-launch" disabled={submitting}
                        data-testid="factory-runs-capsule-swarm-manufacture-retry"
                        onClick={() => void manufacture(job)}>
                  {t(`${key}.retryLaunch`)}
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {error && <button className="swarm-launch" onClick={() => setRefresh((current) => current + 1)}>{t('softwareFactory.swarm.retry')}</button>}
    </details>
  );
}

function SwarmLaneResult({ result, run, lane }: { result: CapsuleSwarmResult; run: CapsuleSwarmRun; lane: string }) {
  const { t } = useTranslation();
  const { proposal, review } = result;
  const citation = `${proposal.source_path}:${proposal.line}`;
  const href = citationHref(run, proposal);

  return (
    <div className="swarm-lane-result" data-testid="factory-runs-capsule-swarm-lane-result">
      <div className="swarm-lane-disposition">
        <span className="swarm-status" data-tone="active" data-testid="factory-runs-capsule-swarm-lane-decision">
          {t(`softwareFactory.swarm.decision.${review.decision}`)}
        </span>
        {typeof review.existing_cc === 'string' && review.existing_cc && <code>{review.existing_cc}{review.existing_operation ? `.${review.existing_operation}` : ''}</code>}
      </div>
      {typeof proposal.mechanism === 'string' && (
        <p>
          <strong>{proposal.mechanism}</strong>
        </p>
      )}
      {typeof review.reason === 'string' && <p>{review.reason}</p>}
      {href ? (
        <a href={href} target="_blank" rel="noreferrer" data-testid="factory-runs-capsule-swarm-lane-source">
          <code>{citation}</code>
          <ExternalLink size={13} aria-hidden="true" />
        </a>
      ) : (
        <code>{citation}</code>
      )}
      <details data-testid="factory-runs-capsule-swarm-lane-evidence">
        <summary data-testid="factory-runs-capsule-swarm-lane-evidence-toggle">
          {t('softwareFactory.swarm.evidence')}
        </summary>
        <dl>
          {(
            [
              ['gap', review.gap],
              ['evidenceIds', review.evidence_ids?.join(', ')],
              ['actorJob', proposal.actor_job],
              ['positiveCase', proposal.positive_case],
              ['negativeCase', proposal.negative_case],
              ['limits', proposal.limits],
              ['nextTest', review.next_test],
            ] as const
          )
            .filter(([, value]) => typeof value === 'string' && value)
            .map(([label, value]) => (
              <div key={label} data-testid="factory-runs-capsule-swarm-lane-evidence-field" data-variant={label}>
                <dt>{t(`softwareFactory.swarm.${label}`)}</dt>
                <dd>{value}</dd>
              </div>
            ))}
        </dl>
        {Boolean(result.related_findings?.length) && (
          <div>
            <strong>{t('softwareFactory.swarm.relatedFindings')}</strong>
            <ul>
              {result.related_findings?.map((finding) => (
                <li key={finding.run_id}>
                  <a href={capsuleSwarmHref(finding.run_id)}>{repositoryName(finding.repo)} · {finding.mechanism}</a>
                </li>
              ))}
            </ul>
          </div>
        )}
        {result.proof === 'source inspection' && <p className="swarm-proof">{t('softwareFactory.swarm.proof')}</p>}
      </details>
      {['new', 'upgrade', 'extend'].includes(review.decision) && (
        <div key={`${run.id}:${lane}`}>
          <BuildCapsule runId={run.id} lane={lane} />
          <SwarmManufacture runId={run.id} lane={lane} />
        </div>
      )}
    </div>
  );
}

export function CapsuleSwarmPage({ selectedRunId }: { selectedRunId?: string }) {
  const { t, i18n } = useTranslation();
  const [runs, setRuns] = useState<CapsuleSwarmRun[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [repo, setRepo] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState('');
  const [loadError, setLoadError] = useState('');
  const [refresh, setRefresh] = useState(0);
  const [retrying, setRetrying] = useState(false);
  const [retryError, setRetryError] = useState<{ id: string; message: string }>();

  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    const poll = async () => {
      let nextPoll = 8_000;
      try {
        const { runs: latest } = await capsuleSwarmApi.runs(controller.signal);
        if (controller.signal.aborted) return;
        setRuns(latest);
        setLoaded(true);
        setLoadError('');
        if (latest.some((run) => ACTIVE.has(run.status) || run.lanes.some((lane) => ACTIVE.has(lane.status)))) {
          nextPoll = 2_000;
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        setLoadError(String(error instanceof Error ? error.message : error));
      }
      timer = window.setTimeout(() => void poll(), nextPoll);
    };
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [refresh]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting || !repo.trim()) return;
    setSubmitError('');
    setSubmitting(true);
    try {
      const run = await capsuleSwarmApi.start(repo.trim());
      setRuns((current) => [run, ...current.filter(({ id }) => id !== run.id)]);
      window.location.hash = capsuleSwarmHref(run.id);
      setRepo('');
      setRefresh((current) => current + 1);
    } catch (error) {
      setSubmitError(String(error instanceof Error ? error.message : error));
    } finally {
      setSubmitting(false);
    }
  }

  const selected = selectedRunId ? runs.find(({ id }) => id === selectedRunId) : runs[0];
  const activeCount = runs.filter(({ status }) => ACTIVE.has(status)).length;
  const settledCount = selected?.lanes.filter(({ status }) => COMPLETE.has(status)).length ?? 0;
  const laneCount = selected?.lanes.length ?? 0;
  const canRetry = selected && (selected.status === 'partial' || NEGATIVE.has(selected.status));

  async function retryRun(id: string) {
    if (retrying) return;
    setRetrying(true);
    setRetryError(undefined);
    try {
      const run = await capsuleSwarmApi.retry(id);
      setRuns((current) => current.map((previous) => (previous.id === id ? run : previous)));
      setRefresh((current) => current + 1);
    } catch (error) {
      setRetryError({ id, message: error instanceof Error ? error.message : String(error) });
    } finally {
      setRetrying(false);
    }
  }

  return (
    <main className="capsule-swarm" data-testid="factory-runs-capsule-swarm">
      <div className="swarm-shell">
        <header className="swarm-hero" data-testid="factory-runs-capsule-swarm-header">
          <div>
            <div className="swarm-context">
              <Network size={16} aria-hidden="true" />
              {t('softwareFactory.title')}
            </div>
            <h1 data-testid="factory-runs-capsule-swarm-title">{t('softwareFactory.views.capsuleSwarm')}</h1>
            <p data-testid="factory-runs-capsule-swarm-description">{t('softwareFactory.swarm.description')}</p>
          </div>
          <div className="swarm-hero-diagram" aria-hidden="true">
            <GitFork size={33} />
            <span className="swarm-diagram-branch" />
            <div className="swarm-diagram-capsules">
              <Box size={25} />
              <Box size={25} />
              <Box size={25} />
            </div>
          </div>
        </header>

        <form
          className="swarm-form"
          onSubmit={(event) => void submit(event)}
          data-testid="factory-runs-capsule-swarm-form"
        >
          <label htmlFor="swarm-repository" data-testid="factory-runs-capsule-swarm-repository-label">
            {t('softwareFactory.swarm.repository')}
          </label>
          <div className="swarm-form-controls">
            <div className="swarm-input-wrap">
              <GitPullRequest size={18} aria-hidden="true" />
              <input
                id="swarm-repository"
                type="url"
                required
                autoComplete="off"
                spellCheck={false}
                maxLength={512}
                placeholder="https://github.com/owner/repository"
                aria-describedby="swarm-repository-hint"
                data-testid="factory-runs-capsule-swarm-repository-input"
                value={repo}
                onChange={(event) => setRepo(event.target.value)}
                disabled={submitting}
              />
            </div>
            <button
              className="swarm-launch"
              type="submit"
              disabled={submitting || !repo.trim()}
              data-testid="factory-runs-capsule-swarm-submit"
              data-variant={submitting ? 'submitting' : 'idle'}
            >
              {t(submitting ? 'softwareFactory.swarm.submitting' : 'softwareFactory.swarm.launch')}
              <ArrowRight size={16} aria-hidden="true" />
            </button>
          </div>
          <p id="swarm-repository-hint" data-testid="factory-runs-capsule-swarm-repository-hint">
            {t('softwareFactory.swarm.repositoryHint')}
          </p>
          {submitError && (
            <p role="alert" className="swarm-error" data-testid="factory-runs-capsule-swarm-submit-error">
              {submitError}
            </p>
          )}
        </form>

        {loadError && (
          <div className="swarm-load-error" data-testid="factory-runs-capsule-swarm-connection-error">
            <p role="status" className="swarm-error">
              <CircleAlert size={16} aria-hidden="true" />
              {t('softwareFactory.swarm.loadError', { error: loadError })}
            </p>
            <button
              type="button"
              data-testid="factory-runs-capsule-swarm-retry"
              onClick={() => setRefresh((current) => current + 1)}
            >
              {t('softwareFactory.swarm.retry')}
            </button>
          </div>
        )}

        <div className="swarm-workspace">
          <aside className="swarm-history" data-testid="factory-runs-capsule-swarm-history">
            <header className="swarm-panel-heading">
              <h2 data-testid="factory-runs-capsule-swarm-history-title">{t('softwareFactory.swarm.runs')}</h2>
              {activeCount > 0 && (
                <span className="swarm-active-count" data-testid="factory-runs-capsule-swarm-active-count">
                  <Radio size={15} aria-hidden="true" />
                  {t('softwareFactory.swarm.activeCount', { count: activeCount })}
                </span>
              )}
            </header>
            {runs.length > 0 ? (
              <ul className="swarm-run-list" data-testid="factory-runs-capsule-swarm-run-list">
                {runs.map((run) => (
                  <li key={run.id}>
                    <a
                      href={capsuleSwarmHref(run.id)}
                      aria-current={selected?.id === run.id ? 'true' : undefined}
                      data-testid="factory-runs-capsule-swarm-run-link"
                      data-variant={run.id}
                    >
                      <strong>{repositoryName(run.repo)}</strong>
                      <div>
                        <time>{runDate(run.created_at, i18n.language)}</time>
                        <SwarmStatus status={run.status} />
                      </div>
                    </a>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="swarm-history-empty" data-testid="factory-runs-capsule-swarm-history-empty">
                {t(
                  loaded
                    ? 'softwareFactory.swarm.noRuns'
                    : loadError
                      ? 'softwareFactory.swarm.unavailable'
                      : 'softwareFactory.swarm.loading',
                )}
              </p>
            )}
          </aside>

          <section
            className="swarm-detail"
            data-testid="factory-runs-capsule-swarm-detail"
            aria-label={t('softwareFactory.swarm.detail')}
          >
            {selected ? (
              <>
                <div className="swarm-detail-heading">
                  <div>
                    <h2>{repositoryName(selected.repo)}</h2>
                    <p data-testid="factory-runs-capsule-swarm-revision">
                      {selected.revision ? (
                        <code title={selected.revision}>{selected.revision}</code>
                      ) : (
                        t('softwareFactory.swarm.waitingForRevision')
                      )}
                    </p>
                  </div>
                  <div className="swarm-run-actions">
                    <SwarmStatus status={selected.status} />
                    {canRetry && (
                      <button
                        type="button"
                        disabled={retrying}
                        onClick={() => void retryRun(selected.id)}
                        data-testid="factory-runs-capsule-swarm-retry-lanes"
                        data-variant={retrying ? 'retrying' : 'idle'}
                      >
                        {t(retrying ? 'softwareFactory.swarm.retryingLanes' : 'softwareFactory.swarm.retryLanes')}
                      </button>
                    )}
                  </div>
                </div>
                {retryError?.id === selected.id && (
                  <p className="swarm-error" role="alert" data-testid="factory-runs-capsule-swarm-retry-lanes-error">
                    {retryError.message}
                  </p>
                )}
                {selected.error && (
                  <p className="swarm-error" role="status" data-testid="factory-runs-capsule-swarm-run-error">
                    {selected.error}
                  </p>
                )}
                {!!selected.evidence?.length && (
                  <section className="swarm-experiments" data-testid="factory-runs-capsule-swarm-experiments">
                    <h3 data-testid="factory-runs-capsule-swarm-experiments-title">
                      {t('softwareFactory.swarm.experiments')}
                    </h3>
                    <p className="swarm-experiments-intro">{t('softwareFactory.swarm.experimentsIntro')}</p>
                    <ul className="swarm-lanes" data-testid="factory-runs-capsule-swarm-experiment-list">
                      {selected.evidence.map((item) => {
                        const download = capsuleSwarmApi.evidenceUrl(item.download);
                        return (
                          <li
                            key={item.download ?? item.name}
                            data-testid="factory-runs-capsule-swarm-experiment"
                            data-variant={item.name}
                          >
                            <div className="swarm-lane-heading">
                              <h4>{item.name}</h4>
                              <SwarmStatus status={item.status} />
                            </div>
                            <p className="swarm-experiment-kind">
                              {t(`softwareFactory.swarm.kind.${item.kind}`, {
                                defaultValue: item.kind.replace(/[_-]/g, ' '),
                              })}
                            </p>
                            <p>{item.detail}</p>
                            {item.artifact && (
                              <code data-testid="factory-runs-capsule-swarm-experiment-artifact">{item.artifact}</code>
                            )}
                            {download && (
                              <a
                                className="swarm-evidence-download"
                                href={download}
                                download
                                data-testid="factory-runs-capsule-swarm-experiment-download"
                              >
                                {t('softwareFactory.swarm.downloadEvidence')}
                              </a>
                            )}
                          </li>
                        );
                      })}
                    </ul>
                  </section>
                )}
                <div className="swarm-lanes-heading">
                  <h3 data-testid="factory-runs-capsule-swarm-lanes-title">{t('softwareFactory.swarm.lanes')}</h3>
                  {laneCount > 0 && (
                    <div className="swarm-progress">
                      <progress max={laneCount} value={settledCount} aria-label={t('softwareFactory.swarm.progress')} />
                      <span data-testid="factory-runs-capsule-swarm-progress" aria-live="polite">
                        {t('softwareFactory.swarm.progressCount', { settled: settledCount, total: laneCount })}
                      </span>
                    </div>
                  )}
                </div>
                {laneCount === 0 ? (
                  <p className="swarm-history-empty" data-testid="factory-runs-capsule-swarm-no-lanes">
                    {t(
                      ACTIVE.has(selected.status)
                        ? 'softwareFactory.swarm.waitingForLanes'
                        : 'softwareFactory.swarm.noLanes',
                    )}
                  </p>
                ) : (
                  <ul className="swarm-lanes" data-testid="factory-runs-capsule-swarm-lane-list">
                    {selected.lanes.map((lane) => (
                      <li key={lane.name} data-testid="factory-runs-capsule-swarm-lane" data-variant={lane.name}>
                        <div className="swarm-lane-heading">
                          <Box size={18} aria-hidden="true" />
                          <h4>{lane.name}</h4>
                          <SwarmStatus status={lane.status} />
                        </div>
                        {lane.error && (
                          <p className="swarm-error" data-testid="factory-runs-capsule-swarm-lane-error">
                            {lane.error}
                          </p>
                        )}
                        {lane.result && <SwarmLaneResult result={lane.result} run={selected} lane={lane.name} />}
                      </li>
                    ))}
                  </ul>
                )}
              </>
            ) : (
              <div className="swarm-detail-empty" data-testid="factory-runs-capsule-swarm-detail-empty">
                <Network size={30} aria-hidden="true" />
                <h2>
                  {t(selectedRunId && loaded ? 'softwareFactory.swarm.runMissing' : 'softwareFactory.swarm.detail')}
                </h2>
                <p>
                  {t(selectedRunId && loaded ? 'softwareFactory.swarm.chooseRun' : 'softwareFactory.swarm.detailEmpty')}
                </p>
              </div>
            )}
          </section>
        </div>
      </div>
    </main>
  );
}
