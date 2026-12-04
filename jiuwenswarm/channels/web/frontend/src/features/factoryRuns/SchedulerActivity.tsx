import { Fragment, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  schedulerApi,
  type ScheduledNodeView,
  type ScheduledRunActivity,
} from './softwareFactoryApi';
import { InlineJsonEvidence } from './views/InlineJsonEvidence';

function duration(seconds?: number | null) {
  if (seconds == null) return '—';
  const whole = Math.floor(seconds);
  if (whole >= 60) return `${Math.floor(whole / 60)}m ${whole % 60}s`;
  return `${seconds.toFixed(seconds < 10 ? 2 : 1)}s`;
}

export function useSchedulerActivity(runId: string | undefined, running: boolean) {
  const [data, setData] = useState<ScheduledRunActivity>();
  const [loadError, setLoadError] = useState(false);

  useEffect(() => {
    setData(undefined);
    setLoadError(false);
    if (!runId) return undefined;
    let cancelled = false;
    const refresh = async () => {
      try {
        const record = await schedulerApi.activity(runId);
        if (!cancelled) {
          setData(record);
          setLoadError(false);
        }
      } catch {
        if (!cancelled) setLoadError(true);
      }
    };
    void refresh();
    const timer = running ? window.setInterval(() => { void refresh(); }, 4000) : undefined;
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [runId, running]);

  return { data, loadError };
}

export function SchedulerActivity({ runId, nodes, selectedId, running, data, loadError }: {
  runId: string;
  nodes: ScheduledNodeView[];
  selectedId: string;
  running: boolean;
  data?: ScheduledRunActivity;
  loadError: boolean;
}) {
  const { t } = useTranslation();
  const [allScope, setAllScope] = useState<string>();
  const all = allScope === selectedId;

  const selected = nodes.find((node) => node.node_id === selectedId);
  const names = new Map(nodes.map((node) => [node.node_id, node.title || node.node_id]));
  const rows = (data?.events ?? []).filter((event) => all || event.node_id === selectedId);
  const actual = [...new Set(rows.filter(({ kind }) => kind === 'cc_call').map(({ label }) => label))];
  const last = data?.events.at(-1)?.time ?? data?.started;
  const end = data?.ended ?? (running ? Date.now() / 1000 : last);
  const k = 'softwareFactory.scheduler.activity';

  return (
    <section data-testid="sf-run-activity" className="sf-card">
      <div className="sf-run-activity-header">
        <h3 className="sf-taskgraph-title">{t(`${k}.title`)}</h3>

      </div>
      <InlineJsonEvidence key={runId} label={t('softwareFactory.taskView.viewRecord')}
        load={() => schedulerApi.runRecord(runId)} download={schedulerApi.runRecordUrl(runId)}
        testId="sf-inline-run-record" />
      {loadError && <p role="alert">{t(`${k}.unavailable`)}</p>}
      {data && (
        <>
          <p className="factory-muted" data-testid="sf-run-elapsed">
            {t(`${k}.elapsed`)} {duration(end == null ? null : Math.max(0, end - data.started))}
          </p>
          <div className="planner-btn-row">
            <button className="planner-btn" type="button" aria-pressed={!all} disabled={!selected}
              onClick={() => setAllScope(undefined)} data-testid="sf-activity-node">
              {selected?.node_id.replace(/[_-]/g, ' ') || t(`${k}.node`)}
            </button>
            <button className="planner-btn" type="button" aria-pressed={all}
              onClick={() => setAllScope(selectedId)} data-testid="sf-activity-all">{t(`${k}.all`)}</button>
          </div>
          {actual.length > 0 && (
            <div className="sf-activity-calls" data-testid="sf-actual-ccs">
              <strong>{t(`${k}.called`)}</strong>
              {actual.map((label) => <code className="planner-badge" key={label}>{label}</code>)}
            </div>
          )}
          {!rows.length ? <p className="factory-muted">{t(`${k}.empty`)}</p> : (
            <div className="sf-activity-table">
              <table className="sf-diff-table">
                <thead><tr>
                  <th>{t(`${k}.time`)}</th>
                  {all && <th>{t(`${k}.node`)}</th>}
                  <th>{t(`${k}.event`)}</th>
                  <th>{t(`${k}.state`)}</th>
                  <th>{t(`${k}.duration`)}</th>
                </tr></thead>
                <tbody>{rows.map((event) => (
                  <Fragment key={event.id}>
                    <tr>
                      <td title={new Date(event.time * 1000).toLocaleString()}>
                        +{duration(Math.max(0, event.time - data.started))}
                      </td>
                      {all && <td>{event.node_id ? names.get(event.node_id) || event.node_id : '—'}</td>}
                      <td>
                        <strong>{t(`${k}.events.${event.label}`, {
                          defaultValue: event.kind === 'cc_call' ? event.label : event.label.replace(/_/g, ' '),
                        })}</strong>
                        {event.subject && <div><code>{event.subject}</code></div>}
                        {event.reason && <div className="factory-muted">
                          {Array.isArray(event.reason) ? event.reason.join(' · ') : event.reason}
                        </div>}
                        {event.receipt && <small className="factory-muted" title={event.receipt}>
                          {t(`${k}.receipt`)} {event.receipt.slice(0, 12)}
                        </small>}
                      </td>
                      <td>{event.state || '—'}</td>
                      <td>{duration(event.seconds)}</td>
                    </tr>
                    {event.patch && <tr data-testid="sf-source-diff">
                      <td colSpan={all ? 5 : 4}><pre className="sf-activity-diff">{event.patch}</pre></td>
                    </tr>}
                    {event.change?.replacements?.length && event.state === 'succeeded' ? (
                      <tr data-testid="sf-source-diff">
                        <td colSpan={all ? 5 : 4}>
                          <code>{event.change.path}</code>
                          <pre className="sf-activity-diff">{event.change.replacements.map(({ old, new: next }, index) => (
                            <Fragment key={index}>
                              <span className="sf-removed">{old.split('\n').map((line) => `- ${line}\n`).join('')}</span>
                              <span className="sf-added">{next.split('\n').map((line) => `+ ${line}\n`).join('')}</span>
                            </Fragment>
                          ))}</pre>
                        </td>
                      </tr>
                    ) : null}
                  </Fragment>
                ))}</tbody>
              </table>
            </div>
          )}
        </>
      )}
    </section>
  );
}
