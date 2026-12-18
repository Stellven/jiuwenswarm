import { useState, type MouseEvent } from 'react';
import { Check, Copy } from 'lucide-react';

interface CopyableIdBadgeProps {
  value?: string | null;
  prefix?: string;
  maxChars?: number;
  testId?: string;
  stopPropagation?: boolean;
}

function compactRawId(raw: string, maxChars: number): string {
  if (raw.length <= maxChars) return raw;
  const head = Math.max(6, Math.floor((maxChars - 1) * 0.58));
  const tail = Math.max(4, maxChars - head - 1);
  return `${raw.slice(0, head)}…${raw.slice(-tail)}`;
}

export function CopyableIdBadge({
  value,
  prefix,
  maxChars = 18,
  testId,
  stopPropagation = false,
}: CopyableIdBadgeProps) {
  const [copied, setCopied] = useState(false);
  const raw = (value ?? '').trim();
  if (!raw || raw === '—' || raw === 'pending' || raw === 'unassigned') return null;

  const handleCopy = (event: MouseEvent<HTMLButtonElement>) => {
    if (stopPropagation) event.stopPropagation();
    if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(raw).catch(() => {});
    }
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1400);
  };

  return (
    <button
      type="button"
      onClick={handleCopy}
      title={`Copy full ID: ${raw}`}
      data-testid={testId ?? 'cockpit-copyable-id-badge'}
      data-raw-id={raw}
      className="ck-mono"
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        gap: 4,
        padding: '1px 6px',
        borderRadius: 999,
        border: '1px solid #cbd5e1',
        background: copied ? '#ecfdf5' : '#f8fafc',
        color: copied ? '#047857' : '#64748b',
        fontSize: 10,
        fontWeight: 600,
        lineHeight: 1.4,
        cursor: 'pointer',
        verticalAlign: 'middle',
        maxWidth: '100%',
      }}
    >
      <span>{copied ? 'Copied' : `${prefix ? `${prefix} ` : ''}${compactRawId(raw, maxChars)}`}</span>
      {copied ? <Check size={9} aria-hidden /> : <Copy size={9} aria-hidden />}
    </button>
  );
}
