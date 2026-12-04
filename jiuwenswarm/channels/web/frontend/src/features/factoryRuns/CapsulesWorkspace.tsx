import { useTranslation } from 'react-i18next';
import { CapsuleSwarmPage } from './CapsuleSwarmPage';
import { CapsulesPage } from './cc/CapsulesPage';
import { capsuleHref, capsuleSwarmHref, type FactoryEntry } from './softwareFactoryNav';

export function CapsulesWorkspace({ entry }: { entry?: FactoryEntry }) {
  const { t } = useTranslation();
  const swarm = entry?.view === 'capsuleSwarm';
  return (
    <section className={swarm ? 'sf-studio sf-studio--swarm' : 'sf-studio'} data-appearance="light">
      <header className="sf-header">
        <strong className="sf-brand-title">{t('nav.capsules')}</strong>
        <nav className="sf-utility-bar" aria-label={t('nav.capsules')}>
          <a className={`sf-util-btn ${!swarm ? 'is-active' : ''}`} href={capsuleHref()} aria-current={!swarm ? 'page' : undefined}>
            {t('softwareFactory.views.capsules')}
          </a>
          <a className={`sf-util-btn ${swarm ? 'is-active' : ''}`} href={capsuleSwarmHref()} aria-current={swarm ? 'page' : undefined}>
            {t('softwareFactory.views.capsuleSwarm')}
          </a>
        </nav>
      </header>
      <div className="sf-body">
        {entry?.view === 'capsuleSwarm' ? <CapsuleSwarmPage selectedRunId={entry.swarmRunId} />
          : <CapsulesPage name={entry?.view === 'capabilityCapsules' ? entry.capsule : undefined} />}
      </div>
    </section>
  );
}
