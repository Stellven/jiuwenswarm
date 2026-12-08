import { AlertTriangle } from 'lucide-react';
import type { TFunction } from 'i18next';
import type {
  Stage0AdvisorOption,
  Stage0Conflict,
  Stage0OverlayCheck,
  Stage0Plan,
  Stage0Session,
  Stage0TargetSummary,
} from './stage0Api';
import { formatStage0Cell, type MemoryFeasibility } from './stage0Model';

export const DRAWER_TABS = ['fields', 'target', 'task', 'overlay', 'digests'] as const;
export type DrawerTab = (typeof DRAWER_TABS)[number];

export function Stage0TargetBadges({
  target,
  supportedProfiles,
  t,
}: {
  target: Stage0TargetSummary;
  supportedProfiles: string[];
  t: TFunction;
}) {
  return (
    <>
      {target.model_weight_gib != null && (
        <span className="planner-badge">
          {t('softwareFactory.stage0.weightBadge', { gib: target.model_weight_gib })}
          {target.model_weight_dec_gb != null ? ` (${target.model_weight_dec_gb} decGB)` : ''}
        </span>
      )}
      <span className="planner-badge">
        {target.allocatable_gib != null
          ? t('softwareFactory.stage0.allocatableBadge', { gib: target.allocatable_gib, pool: target.default_pool })
          : `${target.default_pool}: UNSET`}
      </span>
      <span className={`planner-badge ${target.spills_to_storage ? 'is-bad' : 'is-good'}`}>
        {target.spills_to_storage ? t('softwareFactory.stage0.spillsYes') : t('softwareFactory.stage0.spillsNo')}
      </span>
      <span className={`planner-badge ${target.planner_compatible ? 'is-good' : 'is-warn'}`}>
        {target.planner_compatible
          ? t('softwareFactory.stage0.plannerCompatYes', { profile: target.profile ?? 'verified' })
          : t('softwareFactory.stage0.plannerCompatNo', { profile: target.profile ?? 'unknown', supported: supportedProfiles.join(', ') || 'none' })}
      </span>
    </>
  );
}

export function Stage0MemoryBarBody({ memory, t }: { memory: MemoryFeasibility; t: TFunction }) {
  return (
    <>
      <div className="sf-stage0-memory-head">
        <strong>{t('softwareFactory.stage0.memoryTitle', { pool: memory.pool })}</strong>
        <span>
          {memory.weightGib !== null && memory.capacityGib !== null
            ? `${memory.weightGib} GiB / ${memory.capacityGib} GiB (${memory.capacityIsAllocatable ? t('softwareFactory.stage0.allocatable') : t('softwareFactory.stage0.nominal')})`
            : t('softwareFactory.stage0.memoryUnknown')}
        </span>
      </div>
      <div className="sf-stage0-bar-track" aria-label={t('softwareFactory.stage0.memoryTitle', { pool: memory.pool })}>
        {memory.spills ? (
          <>
            <div className="sf-stage0-bar-fill is-warn" style={{ width: `${memory.capacityMarkerPercent}%` }} />
            <div className="sf-stage0-bar-spill" style={{ left: `${memory.capacityMarkerPercent}%`, width: `${Math.max(0, 100 - memory.capacityMarkerPercent)}%` }} />
            <div className="sf-stage0-bar-marker" style={{ left: `${memory.capacityMarkerPercent}%` }} title={`${memory.capacityGib} GiB`} />
          </>
        ) : (
          <div className={`sf-stage0-bar-fill is-${memory.tone}`} style={{ width: `${memory.fillPercent}%` }} />
        )}
      </div>
      {memory.spills && (
        <div className="sf-stage0-memory-foot">
          <span className="planner-badge is-bad">
            <AlertTriangle size={11} aria-hidden /> {t('softwareFactory.stage0.memorySpill', { deficit: memory.deficitGib })}
          </span>
        </div>
      )}
    </>
  );
}

export function Stage0AdvisorBody({ advisor, t }: { advisor: Stage0AdvisorOption; t: TFunction }) {
  return (
    <div className="sf-stage0-adv-body">
      <p>{advisor.summary}</p>
      <small className="factory-muted">{advisor.memory_tradeoff}</small>
      {advisor.speed_expectation && (
        <small className="factory-muted">{advisor.speed_expectation}</small>
      )}
      <div className="sf-stage0-pros-cons">
        <span><strong>+</strong> {advisor.pros.join('; ')}</span>
        <span><strong>-</strong> {advisor.cons.join('; ')}</span>
      </div>
      {advisor.fact_refs.length > 0 && (
        <div className="sf-stage0-anchors">
          <small className="factory-muted">{t('softwareFactory.stage0.factsLabel')}:</small>
          {advisor.fact_refs.map((ref) => (
            <code key={ref} className="sf-stage0-anchor">{ref}</code>
          ))}
        </div>
      )}
    </div>
  );
}

export function Stage0ConflictTables({ conflicts, t }: { conflicts: Stage0Conflict[]; t: TFunction }) {
  return (
    <>
      {conflicts.map((cf) => (
        <div key={cf.id} style={{ marginTop: 6 }}>
          <div className="factory-muted" style={{ fontSize: 12, marginBottom: 4 }}>
            <code>{cf.harness_config}</code> vs <code>{cf.catalog_target}</code>
          </div>
          <table className="sf-diff-table">
            <thead>
              <tr>
                <th>{t('softwareFactory.stage0.dimensionCol')}</th>
                <th>{t('softwareFactory.stage0.harnessCol')}</th>
                <th>{t('softwareFactory.stage0.catalogCol')}</th>
              </tr>
            </thead>
            <tbody>
              {cf.dimensions.map((d) => (
                <tr key={d.dimension}>
                  <td><code>{d.dimension}</code></td>
                  <td>{d.harness_value}</td>
                  <td>{d.catalog_value}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ))}
    </>
  );
}

export function Stage0DefaultsTable({ plan, t }: { plan: Stage0Plan; t: TFunction }) {
  return (
    <>
      <table className="sf-diff-table">
        <thead>
          <tr>
            <th>{t('softwareFactory.stage0.fieldCol')}</th>
            <th>{t('softwareFactory.stage0.valueCol')}</th>
            <th>{t('softwareFactory.stage0.provenanceCol')}</th>
            <th>{t('softwareFactory.stage0.reasonCol')}</th>
          </tr>
        </thead>
        <tbody>
          {plan.folded_defaults.map((item) => (
            <tr key={item.field}>
              <td><code>{item.field}</code></td>
              <td><code>{formatStage0Cell(item.value)}</code></td>
              <td><code>{item.provenance_class}</code></td>
              <td>{item.reason}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {plan.rejected_extractions.length > 0 && (
        <div style={{ marginTop: 10 }}>
          <strong style={{ fontSize: 12 }}>{t('softwareFactory.stage0.rejectedTitle')}</strong>
          <table className="sf-diff-table" style={{ marginTop: 4 }}>
            <tbody>
              {plan.rejected_extractions.map((r, i) => (
                <tr key={`${r.field}-${i}`}>
                  <td><code>{r.field}</code></td>
                  <td><code>{r.reason}</code></td>
                  <td>{r.quote ?? '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

export function Stage0OntologyTabBody({
  tab,
  session,
  plan,
  activeOverlay,
  t,
}: {
  tab: DrawerTab;
  session: Stage0Session;
  plan: Stage0Plan;
  activeOverlay: Stage0OverlayCheck | null;
  t: TFunction;
}) {
  if (tab === 'fields') {
    return (
      <table className="sf-diff-table">
        <thead>
          <tr>
            <th>{t('softwareFactory.stage0.fieldCol')}</th>
            <th>{t('softwareFactory.stage0.valueCol')}</th>
            <th>{t('softwareFactory.stage0.provenanceCol')}</th>
            <th>{t('softwareFactory.stage0.sourceCol')}</th>
            <th>{t('softwareFactory.stage0.quoteCol')}</th>
          </tr>
        </thead>
        <tbody>
          {Object.entries(plan.fields).map(([k, f]) => (
            <tr key={k}>
              <td><code>{k}</code></td>
              <td><code>{formatStage0Cell(f.value)}</code></td>
              <td><code>{f.provenance_class}</code></td>
              <td><code>{f.source_ref}</code></td>
              <td>{f.quote ? `"${f.quote}"` : '—'}</td>
            </tr>
          ))}
        </tbody>
      </table>
    );
  }
  if (tab === 'target') {
    return <pre className="sf-code-block">{session.target_yaml ?? t('softwareFactory.stage0.preLockTargetPlaceholder')}</pre>;
  }
  if (tab === 'task') {
    return <pre className="sf-code-block">{session.task_input ? JSON.stringify(session.task_input, null, 2) : t('softwareFactory.stage0.preLockTaskPlaceholder')}</pre>;
  }
  if (tab === 'overlay') {
    return <pre className="sf-code-block">{activeOverlay ? JSON.stringify(activeOverlay, null, 2) : t('softwareFactory.stage0.preLockOverlayPlaceholder')}</pre>;
  }
  return session.digests ? (
    <dl className="sf-kv-list">
      <dt>spec_id</dt><dd><code>{session.digests.spec_id}</code></dd>
      <dt>plan_sha256</dt><dd><code>{session.digests.plan_sha256}</code></dd>
      <dt>target_sha256</dt><dd><code>{session.digests.target_sha256}</code></dd>
      <dt>task_input_sha256</dt><dd><code>{session.digests.task_input_sha256}</code></dd>
      {session.digests.overlay_sha256 && (<><dt>overlay_sha256</dt><dd><code>{session.digests.overlay_sha256}</code></dd></>)}
    </dl>
  ) : (
    <p className="factory-muted" style={{ margin: 0, fontSize: 12 }}>{t('softwareFactory.stage0.preLockDigestsPlaceholder')}</p>
  );
}
