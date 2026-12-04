import { useEffect, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { plannerApi, type PlanDetail } from './planner/plannerApi';
import {
  intentApi, schedulerApi, type IntentDetail, type ScheduledRunSummary,
} from './softwareFactoryApi';
import { factoryTaskHref, type FactoryTaskTab } from './softwareFactoryNav';
import { GraphViewer } from './views/GraphViewer';
import { detectGraph } from './views/graphModel';

const tabs = ['intent', 'plan', 'scheduler', 'results'] as const;

export function SoftwareFactoryTaskView({ intentId, tab, renderScheduler }: {
  intentId: string;
  tab: FactoryTaskTab;
  renderScheduler: (runId: string, tab: 'scheduler' | 'results') => ReactNode;
}) {
  const { t } = useTranslation();
  const k = 'softwareFactory.taskView';
  const [intent, setIntent] = useState<IntentDetail>();
  const [plan, setPlan] = useState<PlanDetail>();
  const [run, setRun] = useState<ScheduledRunSummary>();
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    const refresh = async () => {
      try {
        const [upstream, plans, runs] = await Promise.all([
          intentApi.detail(intentId),
          plannerApi.runs(),
          schedulerApi.runs(),
        ]);
        const scheduler = runs.runs.find((row) => row.source_intent_id === intentId);
        const planId = scheduler?.source_plan_id ?? plans.runs.find((row) => row.intent_run_id === intentId)?.id;
        const matchingPlan = planId ? await plannerApi.detail(planId) : undefined;
        if (!active) return;
        setIntent(upstream);
        setPlan(matchingPlan);
        setRun(scheduler);
        setError('');
      } catch (err) {
        if (active) setError(String(err instanceof Error ? err.message : err));
      }
    };
    void refresh();
    const timer = window.setInterval(() => { void refresh(); }, 4000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, [intentId]);

  const graph = tab === 'plan' && plan?.graph && detectGraph(plan.graph);

  return (
    <div className="sf-studio" data-testid="sf-task-view">
      <header className="sf-task-view-header">
        <h1>{intent?.status.request_id || intentId}</h1>
        <nav aria-label={t(`${k}.tabs`)}>
          {tabs.map((name) => (
            <a key={name} href={factoryTaskHref(intentId, name)} className="planner-btn"
              aria-current={tab === name ? 'page' : undefined} data-testid={`sf-task-tab-${name}`}>
              {t(`${k}.${name}`)}
            </a>
          ))}
        </nav>
      </header>
      {error && <p className="factory-error" role="alert">{error}</p>}
      {tab === 'intent' && (
        <section className="sf-card sf-task-view-panel" data-testid="sf-task-intent">
          <h2>{t(`${k}.intent`)}</h2>
          <p>{intent?.status.state ?? t(`${k}.loading`)}</p>
          {intent?.status.error && <p role="alert">{intent.status.error}</p>}
          {typeof intent?.request?.description === 'string' && (
            <p className="sf-task-intent-description">{intent.request.description}</p>
          )}
          {intent?.contract_yaml && <>
            <a className="planner-btn" href={intentApi.contractYamlUrl(intentId)}>{t(`${k}.contract`)}</a>
            <pre className="sf-code-block">{intent.contract_yaml}</pre>
          </>}
        </section>
      )}
      {tab === 'plan' && (
        <section className="sf-card sf-task-view-panel" data-testid="sf-task-plan">
          <h2>{t(`${k}.plan`)}</h2>
          <p>{plan?.status.state ?? t(`${k}.waitingPlan`)}</p>
          {plan?.status.error && <p role="alert">{plan.status.error}</p>}
          {plan?.verification?.passed && <p>{t(`${k}.planVerified`)}</p>}
          {graph && <div className="factory-planner-graph"><GraphViewer graph={graph} /></div>}
          {plan?.node_contracts && <details>
            <summary>{t(`${k}.contract`)}</summary>
            <pre className="sf-code-block">{JSON.stringify(plan.node_contracts, null, 2)}</pre>
          </details>}
        </section>
      )}
      {(tab === 'scheduler' || tab === 'results') && (run ? renderScheduler(run.run_id, tab) : (
        <section className="sf-card sf-task-view-panel">
          <h2>{t(`${k}.${tab}`)}</h2>
          <p>{t(`${k}.${tab === 'scheduler' ? 'waitingScheduler' : 'waitingResults'}`)}</p>
        </section>
      ))}
    </div>
  );
}
