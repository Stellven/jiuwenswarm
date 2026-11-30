import type { RunList } from './api';

declare const __FACTORY_STATIC_BUILD__: boolean;

// The offline snapshot (data.js next to the page) assigns recorded API responses, keyed by request path with a
// sorted query string, to window.__FACTORY_STATIC__, and optionally a caption to window.__FACTORY_STATIC_META__.
// The build writes an empty snapshot when none is supplied: the page then loads with no runs.
type StaticRecord = { status: number; contentType: string; body: unknown };

declare global {
  interface Window {
    __FACTORY_STATIC__?: Record<string, StaticRecord>;
    __FACTORY_STATIC_META__?: { caption?: unknown };
  }
}

export const staticBuild = typeof __FACTORY_STATIC_BUILD__ !== 'undefined' && __FACTORY_STATIC_BUILD__;

export function staticCaption() {
  const caption = typeof window === 'undefined' ? undefined : window.__FACTORY_STATIC_META__?.caption;
  return typeof caption === 'string' && caption.trim() ? caption.trim() : undefined;
}

function staticRecord(path: string) {
  const [pathname, search] = path.split('?', 2);
  const query = new URLSearchParams(search);
  query.sort();
  const canonical = query.toString();
  const key = canonical ? `${pathname}?${canonical}` : pathname;
  const records = window.__FACTORY_STATIC__;
  return records && Object.prototype.hasOwnProperty.call(records, key) ? records[key] : undefined;
}

export function hasStaticRun(id: string) {
  const list = staticRecord('/api/factory/runs')?.body as RunList | undefined;
  const entry = staticRecord(`/api/factory/runs/${encodeURIComponent(id)}`);
  return entry?.status === 200 && Boolean(list?.runs.some((run) => run.id === id));
}

export async function staticJson<T>(path: string, init?: RequestInit): Promise<T> {
  if (init?.signal?.aborted) throw new DOMException('The request was aborted.', 'AbortError');
  if (init?.method && init.method !== 'GET') throw new Error('This static copy is read-only.');
  const entry = staticRecord(path);
  if (!entry) throw new Error('This record is unavailable in the static copy.');
  if (entry.status < 200 || entry.status >= 300) {
    const body = entry.body as { detail?: string; error?: string } | undefined;
    throw new Error(body?.detail || body?.error || `Record unavailable (${entry.status}).`);
  }
  return entry.body as T;
}
