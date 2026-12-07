import { useEffect, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { plannerApi, type PlanDetail } from './planner/plannerApi';
import {
  intentApi, schedulerApi, type IntentDetail, type ScheduledRunDetail, type SchedulerInputPlan,
} from './softwareFactoryApi';
import { factoryTaskHref, plannerHref, type FactoryTaskTab } from './softwareFactoryNav';
import { InlineJsonEvidence } from './views/InlineJsonEvidence';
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
  const [run, setRun] = useState<ScheduledRunDetail>();
  const [input, setInput] = useState<SchedulerInputPlan>();
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    const refresh = async () => {
      try {
        const runs = await schedulerApi.runs();
        const direct = runs.runs.find((row) => row.run_id === intentId);
        const sourceIntent = direct ? direct.source_intent_id : intentId;
        const scheduler = direct ?? runs.runs.find((row) => row.source_intent_id === intentId);
        const [upstream, plans, current] = await Promise.all([
          sourceIntent ? intentApi.detail(sourceIntent).catch(() => undefined) : undefined,
          sourceIntent && !scheduler?.source_plan_id ? plannerApi.runs().catch(() => undefined) : undefined,
          scheduler ? schedulerApi.detail(scheduler.run_id) : undefined,
        ]);
        const planId = scheduler?.source_plan_id ?? plans?.runs.find((row) => row.intent_run_id === sourceIntent)?.id;
        const matchingPlan = planId ? await plannerApi.detail(planId).catch(() => undefined) : undefined;
        const original = scheduler && (
          !sourceIntent || !matchingPlan?.graph || !matchingPlan.requirements?.measurement?.arms?.length
        )
          ? await schedulerApi.inputPlan(scheduler.run_id).catch(() => undefined) : undefined;
        if (!active) return;
        setIntent(upstream);
        setPlan(matchingPlan);
        setRun(current);
        setInput(original);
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

  const seedGraph = input ? { nodes: input.seed.patch.add } : null;
  const planGraph = plan?.graph ?? seedGraph;
  const graph = tab === 'plan' && planGraph && detectGraph(planGraph);
  const planId = plan?.id ?? run?.source_plan_id;
  const intentArms = plan?.requirements?.measurement?.arms ?? [];
  const storedArms: unknown[] = Array.isArray(input?.contract?.arms) ? input.contract.arms : [];
  const arms = intentArms.length
    ? intentArms.map(({ id, is, settings }) => ({ id, summary: is, settings }))
    : storedArms.flatMap((value) => {
      if (!value || typeof value !== 'object' || !('id' in value) || typeof value.id !== 'string') return [];
      const summary = 'summary' in value && typeof value.summary === 'string' ? value.summary : undefined;
      return [{ id: value.id, summary, settings: undefined }];
    });
  const originalTask = input?.contract ?? run?.task;
  const rawObjective = originalTask?.purpose ?? originalTask?.objective;
  const objective = typeof intent?.request?.description === 'string' ? intent.request.description
    : typeof rawObjective === 'string' ? rawObjective : null;
  const lab = run?.final_outputs?.lab_report;
  const inputKind = intent ? t(`${k}.compiled`) : t(`${k}.recordedInput`);
  const output = lab?.valid ? `${lab.verdict ?? lab.outcome} · ${lab.request_id}`
    : t(`${k}.waitingResults`);
  const currentStatus = run?.final_outputs?.terminal_decision.status;
  const runStatus = currentStatus
    ? t(`${k}.${currentStatus}`, { defaultValue: currentStatus })
    : t(`${k}.waitingScheduler`);

  return (
    <div className="sf-studio" data-testid="sf-task-view">
      <header className="sf-task-view-header">
        <div>
          <a href="#factory/tasks">{t(`${k}.recent`)}</a>
          <h1>{intent?.status.request_id || run?.task_id || intentId}</h1>
        </div>
        <nav aria-label={t(`${k}.tabs`)}>
          {tabs.map((name) => (
            <a key={name} href={factoryTaskHref(intentId, name)} className="planner-btn"
              aria-current={tab === name ? 'page' : undefined} data-testid={`sf-task-tab-${name}`}>
              {t(`${k}.${name}`)}
            </a>
          ))}
        </nav>
        <dl className="sf-task-io" data-testid="sf-task-input-output">
          <div><dt>{t(`${k}.input`)}</dt><dd><a href={factoryTaskHref(intentId)}>{inputKind}</a></dd></div>
          <div><dt>{t(`${k}.output`)}</dt><dd><a href={factoryTaskHref(intentId, 'results')}>{output}</a></dd></div>
          <div data-testid="sf-task-current-state">
            <dt>{t(`${k}.currentState`)}</dt>
            <dd aria-live="polite"><a href={factoryTaskHref(intentId, 'scheduler')}>{runStatus}</a></dd>
          </div>
        </dl>
      </header>
      {error && <p className="factory-error" role="alert">{error}</p>}
      {tab === 'intent' && (
        <section className="sf-card sf-task-view-panel" data-testid="sf-task-intent">
          <h2>{t(`${k}.intent`)}</h2>
          <p>{intent?.status.state ?? (originalTask ? t(`${k}.recordedInput`) : t(`${k}.loading`))}</p>
          {intent?.status.error && <p role="alert">{intent.status.error}</p>}
          {objective && <p className="sf-task-intent-description">{objective}</p>}
          {input && run && <>
            <a className="planner-btn" href={schedulerApi.inputPlanUrl(run.run_id)}>{t(`${k}.contract`)}</a>
            <pre className="sf-code-block">{JSON.stringify(input.contract, null, 2)}</pre>
          </>}
          {intent?.contract_yaml && <>
            <a className="planner-btn" href={intentApi.contractYamlUrl(intentId)}>{t(`${k}.contract`)}</a>
            <pre className="sf-code-block">{intent.contract_yaml}</pre>
          </>}
        </section>
      )}
      {tab === 'plan' && (
        <section className="sf-card sf-task-view-panel" data-testid="sf-task-plan">
          <h2>{t(`${k}.plan`)}</h2>
          <p>{plan?.status.state ?? (input ? t(`${k}.recordedPlan`) : t(`${k}.waitingPlan`))}</p>
          {plan?.status.error && <p role="alert">{plan.status.error}</p>}
          {plan?.verification?.passed && <p>{t(`${k}.planVerified`)}</p>}
          {planId && <a className="planner-btn" href={plannerHref(planId)}>{t(`${k}.viewPlan`)}</a>}
          {arms.length > 0 && (
            <section className="sf-card" aria-label={t(`${k}.experimentArms`)} data-testid="sf-experiment-arms">
              <h3>{t(`${k}.experimentArms`)}</h3>
              <dl className="sf-task-io">
                {arms.map(({ id, summary, settings }) => (
                  <div key={id}>
                    <dt>{id}</dt>
                    <dd>{summary && <p>{summary}</p>}
                      {settings && settings !== summary && <p>{settings}</p>}</dd>
                  </div>
                ))}
              </dl>
            </section>
          )}
          {graph && <div className="factory-planner-graph"><GraphViewer graph={graph} /></div>}
          {planGraph && <InlineJsonEvidence key={plan?.id ?? intentId} label={t(`${k}.plannerGraphJson`)}
            load={async () => planGraph} testId="sf-inline-planner-json" />}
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
