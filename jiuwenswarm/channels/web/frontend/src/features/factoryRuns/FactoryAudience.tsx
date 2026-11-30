import { useEffect, useState } from 'react';
import { AppShell } from '../../components/AppShell';
import { FactoryRunsPage } from './FactoryRunsPage';
import { CapsulesPage } from './cc/CapsulesPage';
import { capsuleHref, readFactoryEntry, runHref } from './cc/navigation';
import { hasStaticRun, staticBuild, staticCaption } from './staticData';

function readAudienceEntry() {
  const entry = readFactoryEntry(window.location.hash);
  if (staticBuild && entry?.view === 'factoryRuns' && entry.run && !hasStaticRun(entry.run)) {
    window.history.replaceState(window.history.state, '', runHref());
    return undefined;
  }
  return entry;
}

export function FactoryAudience() {
  const [entry, setEntry] = useState(() => readAudienceEntry());
  useEffect(() => {
    const sync = () => setEntry(readAudienceEntry());
    window.addEventListener('hashchange', sync);
    return () => window.removeEventListener('hashchange', sync);
  }, []);
  const activeNav = 'softwareFactory';
  return (
    <AppShell
      sidebar={{
        activeNav,
        showNewSession: false,
        hideUnavailableNavItems: staticBuild,
        hiddenNavItems: ['personalContext'],
        availableNavItems: ['softwareFactory'],
        onNavigate(nav) {
          if (nav === 'softwareFactory') {
            window.location.hash = entry?.view === 'capabilityCapsules' ? runHref() : capsuleHref();
          }
        },
      }}
    >
      <main className="content" data-testid="app-audience-content">
        {staticBuild && (
          <p className="factory-static-copy" data-testid="factory-runs-static-copy">
            {['Static copy', staticCaption()].filter(Boolean).join(' · ')}
          </p>
        )}
        {entry?.view === 'capabilityCapsules' ? (
          <div className="app-section min-h-0" data-testid="app-capability-capsules">
            <CapsulesPage name={entry.capsule} />
          </div>
        ) : (
          <div className="app-section min-h-0" data-testid="app-factory-runs">
            <FactoryRunsPage entry={entry?.view === 'factoryRuns' ? entry : undefined} engineViewer />
          </div>
        )}
      </main>
    </AppShell>
  );
}
