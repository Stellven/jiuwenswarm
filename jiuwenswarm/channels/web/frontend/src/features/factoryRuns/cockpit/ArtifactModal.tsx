import { useEffect, useMemo, useState } from 'react';
import { Check, Copy, Download, X } from 'lucide-react';
import type { CockpitArtifactPayload } from './cockpitModel';

interface ArtifactModalProps {
  artifact: CockpitArtifactPayload | null;
  onClose: () => void;
  onNotify?: (message: string) => void;
}

export function ArtifactModal({ artifact, onClose, onNotify }: ArtifactModalProps) {
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!artifact) return;
    setCopied(false);
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [artifact, onClose]);

  const lines = useMemo(() => (artifact ? artifact.content.split('\n') : []), [artifact]);

  if (!artifact) return null;

  const handleCopy = () => {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      void navigator.clipboard.writeText(artifact.content).catch(() => {});
    }
    setCopied(true);
    onNotify?.(`Copied ${artifact.filename} source to clipboard`);
    window.setTimeout(() => setCopied(false), 1800);
  };

  const handleDownload = () => {
    const blob = new Blob([artifact.content], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = artifact.filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.setTimeout(() => URL.revokeObjectURL(url), 500);
    onNotify?.(`Downloaded ${artifact.filename}`);
  };

  return (
    <div
      className="ck-modal-backdrop"
      data-testid="cockpit-artifact-modal"
      role="dialog"
      aria-modal="true"
      aria-label={artifact.filename}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="ck-modal-card">
        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'flex-start',
            gap: 12,
            marginBottom: 10,
          }}
        >
          <div style={{ minWidth: 0 }}>
            <div
              style={{
                fontSize: 10.5,
                fontWeight: 800,
                color: artifact.accentColor,
                letterSpacing: '0.08em',
                textTransform: 'uppercase',
              }}
            >
              {artifact.loopLabel} · SOURCE ARTIFACT
            </div>
            <h2
              className="ck-mono"
              style={{ fontSize: 17, marginTop: 2, marginBottom: 0, wordBreak: 'break-all' }}
            >
              {artifact.filename}
            </h2>
            <div className="ck-mono" style={{ fontSize: 10.5, color: '#64748b', marginTop: 2 }}>
              {artifact.path}
            </div>
          </div>
          <button
            type="button"
            className="ck-btn ck-btn-ghost"
            onClick={onClose}
            data-testid="cockpit-artifact-close"
          >
            <X size={13} aria-hidden />
            <span>Close</span>
          </button>
        </div>

        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center', marginBottom: 10 }}>
          <span className="ck-pill ck-pill-muted">
            schema: <span className="ck-mono">{artifact.schema}</span>
          </span>
          <span className="ck-pill ck-pill-l2">
            SHA-256: <span className="ck-mono">{artifact.sha256}</span>
          </span>
          <span className="ck-pill ck-pill-l1">{lines.length} lines · Read-Only Snapshot</span>
        </div>

        <div className="ck-source-pre">
          {lines.map((line, idx) => (
            <div className="ck-source-line" key={idx}>
              <span className="ck-source-ln">{idx + 1}</span>
              <span className="ck-source-txt">{line || ' '}</span>
            </div>
          ))}
        </div>

        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            gap: 8,
            marginTop: 12,
            flexWrap: 'wrap',
          }}
        >
          <span style={{ fontSize: 11, color: '#64748b' }}>
            Sanitized cryptographic snapshot · zero secrets or host paths exposed
          </span>
          <div style={{ display: 'flex', gap: 8 }}>
            <button type="button" className="ck-btn ck-btn-ghost" onClick={handleCopy}>
              {copied ? <Check size={13} aria-hidden /> : <Copy size={13} aria-hidden />}
              <span>{copied ? 'Copied' : 'Copy Source'}</span>
            </button>
            <button
              type="button"
              className="ck-btn ck-btn-l1"
              style={{ background: artifact.accentColor }}
              onClick={handleDownload}
            >
              <Download size={13} aria-hidden />
              <span>Download {artifact.filename}</span>
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
