import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { DataViewer } from './DataViewer';

export function InlineJsonEvidence({ label, load, download, testId }: {
  label: string;
  load: () => Promise<unknown>;
  download?: string;
  testId: string;
}) {
  const { t } = useTranslation();
  const [value, setValue] = useState<unknown>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const k = 'softwareFactory.taskView';
  return (
    <details data-testid={testId} onToggle={(event) => {
      if (!event.currentTarget.open || busy || value !== undefined) return;
      setBusy(true);
      setError(false);
      void load().then(setValue).catch(() => setError(true)).finally(() => setBusy(false));
    }}>
      <summary className="planner-btn">{label}</summary>
      {busy && <p>{t(`${k}.jsonLoading`)}</p>}
      {error && <p role="alert">{t(`${k}.jsonError`)}</p>}
      {value !== undefined && <>
        <DataViewer name={label} value={value} initialMode="tree" showMetadata={false} />
        {download && <a className="planner-btn" href={download}>{t(`${k}.download`)}</a>}
      </>}
    </details>
  );
}
