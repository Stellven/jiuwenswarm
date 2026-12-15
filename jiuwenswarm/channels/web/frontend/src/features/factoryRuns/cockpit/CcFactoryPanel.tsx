import { useCallback, useEffect, useMemo, useState } from 'react';
import { CheckCircle2, FileCode2, GitBranch, PackageCheck, RefreshCw, ShieldAlert, Wrench } from 'lucide-react';
import {
  cockpitApi,
  type CcCatalogEntry,
  type CcExternalRepoPreset,
  type CcFactoryCatalogPayload,
  type CcIngestPreviewPayload,
} from './cockpitApi';
import type { CockpitArtifactPayload, CockpitLoopTab } from './cockpitModel';

export type CcFactorySubTab = 'catalog' | 'ingest' | 'receipts';

interface CcFactoryPanelProps {
  subTab: CcFactorySubTab;
  onChangeSubTab: (next: CcFactorySubTab) => void;
  onOpenArtifactPayload: (payload: CockpitArtifactPayload) => void;
  onNavigate: (tab: CockpitLoopTab, sub?: string) => void;
  onNotify?: (message: string) => void;
}

function formatPct(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  return `${Math.round(val * 100)}%`;
}

function formatTokDelta(val: number | null | undefined): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return '—';
  const sign = val > 0 ? '+' : '';
  return `${sign}${val.toFixed(1)} tok/s`;
}

function shortDigest(hex: string | null | undefined): string {
  if (!hex) return 'unsealed';
  return hex.length > 14 ? `${hex.slice(0, 12)}…` : hex;
}

function statusPillClass(status: string): string {
  switch (status) {
    case 'active':
      return 'ck-pill ck-pill-l2';
    case 'under_repair':
      return 'ck-pill ck-pill-amber';
    case 'experimental':
      return 'ck-pill ck-pill-l1';
    default:
      return 'ck-pill ck-pill-muted';
  }
}

function roiActionPillClass(action: string): string {
  switch (action) {
    case 'promote':
      return 'ck-pill ck-pill-l2';
    case 'repair':
      return 'ck-pill ck-pill-amber';
    case 'archive':
      return 'ck-pill ck-pill-muted';
    default:
      return 'ck-pill ck-pill-l1';
  }
}

export function CcFactoryPanel({
  subTab,
  onChangeSubTab,
  onOpenArtifactPayload,
  onNavigate,
  onNotify,
}: CcFactoryPanelProps) {
  const [catalog, setCatalog] = useState<CcFactoryCatalogPayload | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<'all' | 'active' | 'archived' | 'under_repair' | 'experimental'>('all');
  const [search, setSearch] = useState<string>('');

  // External-repo ingestion intake form state
  const [selectedPresetId, setSelectedPresetId] = useState<string>('llamacpp_kv_budget');
  const [locator, setLocator] = useState<string>('https://github.com/ggml-org/llama.cpp');
  const [localPath, setLocalPath] = useState<string>('');
  const [revision, setRevision] = useState<string>('');
  const [relFile, setRelFile] = useState<string>('src/llama-kv-cache.cpp');
  const [licenseName, setLicenseName] = useState<string>('MIT');
  const [ccId, setCcId] = useState<string>('runtime.kv_slot_accounting');
  const [targetComp, setTargetComp] = useState<string>('serving.kv_slot_accounting');
  const [version, setVersion] = useState<string>('1.0.0');
  const [symbolName, setSymbolName] = useState<string>('llama_kv_cell_budget');
  const [profileBindingsText, setProfileBindingsText] = useState<string>('bluezone-sm89, spark-gb10');
  const [changesText, setChangesText] = useState<string>('Clamp positive KV cell reservations and compute complete page-aligned blocks.');
  const [preservesText, setPreservesText] = useState<string>('Preserve exact greedy token parity and non-negative KV allocation bounds.');
  const [reuseApproved, setReuseApproved] = useState<boolean>(true);
  const [ingesting, setIngesting] = useState<boolean>(false);
  const [ingestNotice, setIngestNotice] = useState<{ tone: 'ok' | 'err' | 'info'; message: string } | null>(null);
  const [preview, setPreview] = useState<CcIngestPreviewPayload | null>(null);

  const loadCatalog = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await cockpitApi.getCcFactoryCatalog();
      setCatalog(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadCatalog();
  }, [loadCatalog]);

  const applyPreset = useCallback((preset: CcExternalRepoPreset) => {
    setSelectedPresetId(preset.id);
    setLocator(preset.locator);
    setRelFile(preset.file);
    setLicenseName(preset.license);
    setCcId(preset.cc_id);
    setTargetComp(preset.target);
    setVersion(preset.version);
    setSymbolName(preset.symbol);
    setProfileBindingsText(preset.profile_bindings.join(', '));
    setChangesText(preset.changes);
    setPreservesText(preset.preserves);
    setIngestNotice(null);
  }, []);

  const filteredEntries = useMemo(() => {
    const entries = catalog?.entries ?? [];
    const q = search.trim().toLowerCase();
    return entries.filter((entry) => {
      if (statusFilter !== 'all' && entry.status !== statusFilter) return false;
      if (!q) return true;
      const hay = `${entry.id} ${entry.dir_name} ${entry.description} ${entry.profile_bindings.join(' ')} ${entry.sealed_sha256}`.toLowerCase();
      return hay.includes(q);
    });
  }, [catalog?.entries, search, statusFilter]);

  const activePreset = useMemo(() => {
    const presets = catalog?.presets ?? [];
    return presets.find((p) => p.id === selectedPresetId) ?? presets[0] ?? null;
  }, [catalog?.presets, selectedPresetId]);

  const handleInspectEntry = (entry: CcCatalogEntry) => {
    onOpenArtifactPayload({
      kind: 'release_manifest',
      filename: `${entry.id.replace(/[^A-Za-z0-9_.-]/g, '_')}-catalog-receipt.json`,
      path: `${entry.root_kind}/${entry.dir_name}/cc.yaml`,
      loopLabel: 'CC Factory Catalog',
      accentColor: entry.rsi_repair ? '#d97706' : '#2563eb',
      schema: 'cockpit.cc_factory.catalog_entry/1',
      sha256: entry.sealed_sha256,
      content: JSON.stringify(entry, null, 2),
    });
  };

  const handleInspectReceipt = (rec: CcIngestPreviewPayload) => {
    onOpenArtifactPayload({
      kind: 'release_manifest',
      filename: `${rec.receipt_id}.json`,
      path: `cc_factory_receipts/${rec.receipt_id}.json`,
      loopLabel: 'CC Factory Qualification',
      accentColor: rec.ok ? '#059669' : '#d97706',
      schema: rec.schema,
      sha256: rec.sealed_sha256,
      content: JSON.stringify(rec, null, 2),
    });
  };

  const handleSubmitIngest = async () => {
    if (!locator.trim() || !localPath.trim() || !revision.trim() || !relFile.trim() || !ccId.trim()) {
      setIngestNotice({
        tone: 'err',
        message: 'Fill in locator, local checkout path, full commit SHA, relative source file, and CC ID before qualifying.',
      });
      return;
    }
    setIngesting(true);
    setIngestNotice({ tone: 'info', message: `Running bounded cc_factory qualification + held-out parity microbench for ${ccId}…` });
    try {
      const bindings = profileBindingsText
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);
      const res = await cockpitApi.ingestExternalCcRecipe({
        locator: locator.trim(),
        local_path: localPath.trim(),
        revision: revision.trim(),
        file: relFile.trim(),
        license: licenseName.trim() || 'MIT',
        reuse_approved: reuseApproved,
        cc_id: ccId.trim(),
        target: targetComp.trim() || ccId.trim(),
        version: version.trim() || '1.0.0',
        symbol: symbolName.trim() || 'entry',
        profile_bindings: bindings.length ? bindings : ['bluezone-sm89'],
        changes: changesText.trim(),
        preserves: preservesText.trim(),
        operations: activePreset?.operations ?? {
          reserve_cells: 'Clamp capacity at zero.',
        },
        reference_programs: activePreset?.reference_programs ?? {
          reserve_cells: { max: [{ get: ['tokens'] }, { value: 0 }] },
        },
        training: activePreset?.training ?? [
          { id: 'train-1', operation: 'reserve_cells', argument: { tokens: 16 }, expected: 16 },
          { id: 'train-2', operation: 'reserve_cells', argument: { tokens: 0 }, expected: 0 },
        ],
        held_out: activePreset?.held_out ?? [
          { id: 'held-1', operation: 'reserve_cells', argument: { tokens: -4 }, expected: 0 },
          { id: 'held-2', operation: 'reserve_cells', argument: { tokens: 64 }, expected: 64 },
        ],
      });
      if (res.ok && res.preview) {
        setPreview(res.preview);
        setIngestNotice({
          tone: res.preview.ok ? 'ok' : 'err',
          message: res.preview.ok
            ? `Qualified & sealed draft CCv2 package ${res.preview.cc_id} (${shortDigest(res.preview.sealed_sha256)}) — preview ready before admission.`
            : `Qualification rejected (${res.preview.outcome}): ${res.preview.reasons.join('; ') || 'see preview details'}`,
        });
        onNotify?.(`CC Factory qualification finished: ${res.preview.outcome}`);
        void loadCatalog();
      } else {
        setIngestNotice({
          tone: res.status === 403 ? 'info' : 'err',
          message:
            res.status === 403
              ? 'Read-only preview mode: POST /api/factory/cockpit/cc-factory/ingest requires operator mode.'
              : `Ingestion failed (${res.status}): ${res.detail ?? 'Unknown error'}`,
        });
      }
    } catch (err) {
      setIngestNotice({
        tone: 'err',
        message: err instanceof Error ? err.message : String(err),
      });
    } finally {
      setIngesting(false);
    }
  };

  const summary = catalog?.summary;

  return (
    <div data-testid="cockpit-cc-factory-panel" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      {/* ==================== SUMMARY KPI STRIP ==================== */}
      <div
        style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))',
          gap: 12,
        }}
      >
        <div className="ck-card" style={{ padding: '12px 14px' }}>
          <div className="ck-mono" style={{ fontSize: 10.5, color: '#64748b', textTransform: 'uppercase' }}>
            Active / Total Capsules
          </div>
          <div style={{ fontSize: 22, fontWeight: 700, color: '#0f172a', marginTop: 4 }}>
            {summary ? `${summary.active_count} / ${summary.total_count}` : '…'}
          </div>
          <div style={{ fontSize: 11.5, color: '#475569', marginTop: 2 }}>
            {summary ? `${summary.archived_count} archived · ${summary.experimental_count} experimental` : 'Scanning ccs/ + capability_capsules/'}
          </div>
        </div>

        <div className="ck-card" style={{ padding: '12px 14px' }}>
          <div className="ck-mono" style={{ fontSize: 10.5, color: '#64748b', textTransform: 'uppercase' }}>
            Qualification Receipts
          </div>
          <div style={{ fontSize: 22, fontWeight: 700, color: '#059669', marginTop: 4 }}>
            {summary?.qualified_receipt_count ?? 0}
          </div>
          <div style={{ fontSize: 11.5, color: '#475569', marginTop: 2 }}>
            Bounded <code>cc_factory.py</code> parity + sealed CCv2 proofs
          </div>
        </div>

        <div className="ck-card" style={{ padding: '12px 14px' }}>
          <div className="ck-mono" style={{ fontSize: 10.5, color: '#64748b', textTransform: 'uppercase' }}>
            Under RSI Repair
          </div>
          <div style={{ fontSize: 22, fontWeight: 700, color: (summary?.under_repair_count ?? 0) > 0 ? '#d97706' : '#0f172a', marginTop: 4 }}>
            {summary?.under_repair_count ?? 0}
          </div>
          <div style={{ fontSize: 11.5, color: '#475569', marginTop: 2 }}>
            {summary ? `${summary.rsi_repair_link_count} linked to RSI diagnosis/patch receipts` : 'Cross-linked read-only'}
          </div>
        </div>

        <div className="ck-card" style={{ padding: '12px 14px', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}>
          <div className="ck-mono" style={{ fontSize: 10.5, color: '#64748b', textTransform: 'uppercase' }}>
            External-Repo Intake
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 6, flexWrap: 'wrap' }}>
            <button
              type="button"
              className="ck-btn ck-btn-l1"
              style={{ padding: '5px 10px', fontSize: 11.5 }}
              onClick={() => onChangeSubTab('ingest')}
              data-testid="cc-factory-open-ingest-btn"
            >
              <GitBranch size={12} aria-hidden />
              <span>Ingest Repo / PR Recipe</span>
            </button>
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ padding: '5px 8px', fontSize: 11.5 }}
              onClick={() => void loadCatalog()}
              disabled={loading}
              data-testid="cc-factory-refresh-btn"
            >
              <RefreshCw size={12} aria-hidden />
            </button>
          </div>
        </div>
      </div>

      {error && (
        <div className="ck-banner-notice" role="alert">
          <span>
            <strong>CC Factory Catalog Notice:</strong> {error}
          </span>
          <button type="button" className="ck-btn ck-btn-ghost" onClick={() => void loadCatalog()}>
            Retry
          </button>
        </div>
      )}

      {/* ==================== TAB 1: UNIFIED CC CATALOG & ROI SCORECARD ==================== */}
      {subTab === 'catalog' && (
        <section className="ck-card" data-testid="cc-factory-catalog-table-card">
          <div className="ck-card-title" style={{ flexWrap: 'wrap', gap: 8 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <PackageCheck size={15} color="#2563eb" aria-hidden />
              <span>Unified CC Catalog &amp; Per-CC ROI Scorecard</span>
              <span className="ck-pill ck-pill-muted ck-mono">{filteredEntries.length} shown</span>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
              {(
                [
                  ['all', 'All'],
                  ['active', 'Active'],
                  ['under_repair', 'Under Repair'],
                  ['experimental', 'Experimental'],
                  ['archived', 'Archived'],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className={`ck-btn ${statusFilter === key ? 'ck-btn-l1' : 'ck-btn-ghost'}`}
                  style={{ padding: '3px 9px', fontSize: 11 }}
                  onClick={() => setStatusFilter(key)}
                  data-testid={`cc-filter-${key}`}
                >
                  {label}
                </button>
              ))}
              <input
                type="search"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Filter CC ID, profile, SHA…"
                style={{
                  border: '1px solid #cbd5e1',
                  borderRadius: 7,
                  padding: '4px 9px',
                  fontSize: 11.5,
                  width: 195,
                  background: '#ffffff',
                  color: '#0f172a',
                }}
                data-testid="cc-catalog-search"
              />
            </div>
          </div>

          <div style={{ overflowX: 'auto' }}>
            <table className="ck-table" data-testid="cc-factory-catalog-table">
              <thead>
                <tr>
                  <th>CC ID &amp; Version</th>
                  <th>Status</th>
                  <th>Profile Bindings</th>
                  <th>Sealed SHA-256</th>
                  <th>ROI Scorecard (Build / Parity / Δtok/s)</th>
                  <th>Qualification &amp; RSI Repair</th>
                </tr>
              </thead>
              <tbody>
                {loading && !catalog ? (
                  <tr>
                    <td colSpan={6} style={{ textAlign: 'center', color: '#64748b', padding: 24 }}>
                      Scanning unified CC catalog &amp; ROI telemetry…
                    </td>
                  </tr>
                ) : filteredEntries.length === 0 ? (
                  <tr>
                    <td colSpan={6} style={{ textAlign: 'center', color: '#64748b', padding: 24 }}>
                      No capability capsules match the current filter.
                    </td>
                  </tr>
                ) : (
                  filteredEntries.slice(0, 60).map((entry) => (
                    <tr key={`${entry.root_kind}:${entry.id}`} data-testid={`cc-row-${entry.dir_name}`}>
                      <td>
                        <div className="ck-mono" style={{ fontWeight: 600, color: '#0f172a', fontSize: 12 }}>
                          {entry.id}
                        </div>
                        <div style={{ fontSize: 11, color: '#64748b', marginTop: 2 }}>
                          v{entry.version} · {entry.root_kind}
                          {entry.is_symlink_bridge ? ' (bridge)' : ''}
                        </div>
                      </td>
                      <td>
                        <span className={statusPillClass(entry.status)}>{entry.status.replace('_', ' ')}</span>
                      </td>
                      <td>
                        <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                          {entry.profile_bindings.map((binding) => (
                            <span key={binding} className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 10 }}>
                              {binding}
                            </span>
                          ))}
                        </div>
                      </td>
                      <td>
                        <button
                          type="button"
                          className="ck-src-btn"
                          onClick={() => handleInspectEntry(entry)}
                          title={`Inspect full catalog & qualification receipt (${entry.sealed_sha256})`}
                        >
                          <FileCode2 size={11} aria-hidden />
                          <span className="ck-mono">{shortDigest(entry.sealed_sha256)}</span>
                        </button>
                      </td>
                      <td>
                        <div className="ck-mono" style={{ fontSize: 11.5, color: '#0f172a' }}>
                          Build: <strong>{formatPct(entry.roi.build_pass_rate)}</strong> · Parity:{' '}
                          <strong>{formatPct(entry.roi.parity_pass_rate)}</strong>
                        </div>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginTop: 3, flexWrap: 'wrap' }}>
                          <span className="ck-mono" style={{ fontSize: 11, color: '#0369a1' }}>
                            Δ {formatTokDelta(entry.roi.median_tok_s_delta)}
                          </span>
                          <span className="ck-mono" style={{ fontSize: 10.5, color: '#64748b' }}>
                            ({entry.roi.dispatches} dispatches)
                          </span>
                          <span className={roiActionPillClass(entry.roi.recommended_action)} style={{ fontSize: 9.5 }}>
                            {entry.roi.recommended_action}
                          </span>
                        </div>
                      </td>
                      <td>
                        <div style={{ display: 'flex', flexDirection: 'column', gap: 4, alignItems: 'flex-start' }}>
                          <span
                            className={`ck-pill ${
                              entry.qualification.verdict === 'passed' ? 'ck-pill-l2' : 'ck-pill-muted'
                            } ck-mono`}
                            style={{ fontSize: 10 }}
                          >
                            {entry.qualification.outcome} · {entry.qualification.verdict}
                          </span>
                          {entry.rsi_repair && (
                            <button
                              type="button"
                              className="ck-btn ck-btn-ghost"
                              style={{ padding: '2px 7px', fontSize: 10.5, color: '#b45309', borderColor: '#fde68a' }}
                              onClick={() => onNavigate('rsi', 'orchestrator')}
                              title={entry.rsi_repair.summary}
                              data-testid={`cc-rsi-link-${entry.dir_name}`}
                            >
                              <Wrench size={10} aria-hidden />
                              <span>RSI Repair: {entry.rsi_repair.diagnosis_id}</span>
                            </button>
                          )}
                        </div>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {/* ==================== TAB 2: EXTERNAL-REPO CC INGESTION INTAKE ==================== */}
      {subTab === 'ingest' && (
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(460px, 1fr))', gap: 14 }}>
          <section className="ck-card" data-testid="cc-factory-ingest-form">
            <div className="ck-card-title">
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <GitBranch size={15} color="#2563eb" aria-hidden />
                <span>External-Repo CC Ingestion Intake (<code>cc_factory.py</code>)</span>
              </div>
              <span className="ck-pill ck-pill-l1 ck-mono">Operator-Gated</span>
            </div>

            <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginBottom: 12 }}>
              {(catalog?.presets ?? []).map((preset) => (
                <button
                  key={preset.id}
                  type="button"
                  className={`ck-btn ${selectedPresetId === preset.id ? 'ck-btn-l1' : 'ck-btn-ghost'}`}
                  style={{ padding: '4px 10px', fontSize: 11 }}
                  onClick={() => applyPreset(preset)}
                  data-testid={`cc-preset-${preset.id}`}
                >
                  {preset.label}
                </button>
              ))}
            </div>

            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: 10 }}>
              <label style={{ gridColumn: '1 / -1', display: 'flex', flexDirection: 'column', gap: 4, fontSize: 11.5, color: '#334155', minWidth: 0 }}>
                <span>Repository Locator URL</span>
                <input
                  type="text"
                  value={locator}
                  title={locator}
                  onChange={(e) => setLocator(e.target.value)}
                  className="ck-mono"
                  style={{ width: '100%', minWidth: 0, border: '1px solid #cbd5e1', borderRadius: 7, padding: '6px 9px', fontSize: 11.5 }}
                  data-testid="cc-ingest-locator"
                />
              </label>
              <label style={{ gridColumn: '1 / -1', display: 'flex', flexDirection: 'column', gap: 4, fontSize: 11.5, color: '#334155', minWidth: 0 }}>
                <span>Pinned Commit SHA (40-hex)</span>
                <input
                  type="text"
                  value={revision}
                  title={revision}
                  onChange={(e) => setRevision(e.target.value)}
                  placeholder="40-character git commit SHA"
                  className="ck-mono"
                  style={{ width: '100%', minWidth: 0, border: '1px solid #cbd5e1', borderRadius: 7, padding: '6px 9px', fontSize: 11.5 }}
                  data-testid="cc-ingest-revision"
                />
              </label>
              <label style={{ gridColumn: '1 / -1', display: 'flex', flexDirection: 'column', gap: 4, fontSize: 11.5, color: '#334155', minWidth: 0 }}>
                <span>Local Checkout Path (pinned git repo)</span>
                <input
                  type="text"
                  value={localPath}
                  title={localPath}
                  onChange={(e) => setLocalPath(e.target.value)}
                  placeholder="/path/to/pinned/checkout"
                  className="ck-mono"
                  style={{ width: '100%', minWidth: 0, border: '1px solid #cbd5e1', borderRadius: 7, padding: '6px 9px', fontSize: 11.5 }}
                  data-testid="cc-ingest-local-path"
                />
              </label>
              <label style={{ gridColumn: '1 / -1', display: 'flex', flexDirection: 'column', gap: 4, fontSize: 11.5, color: '#334155', minWidth: 0 }}>
                <span>Source File (relative)</span>
                <input
                  type="text"
                  value={relFile}
                  title={relFile}
                  onChange={(e) => setRelFile(e.target.value)}
                  className="ck-mono"
                  style={{ width: '100%', minWidth: 0, border: '1px solid #cbd5e1', borderRadius: 7, padding: '6px 9px', fontSize: 11.5 }}
                  data-testid="cc-ingest-file"
                />
              </label>
              <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 11.5, color: '#334155', minWidth: 0 }}>
                <span>Target CCv2 ID</span>
                <input
                  type="text"
                  value={ccId}
                  title={ccId}
                  onChange={(e) => setCcId(e.target.value)}
                  className="ck-mono"
                  style={{ width: '100%', minWidth: 0, border: '1px solid #cbd5e1', borderRadius: 7, padding: '6px 9px', fontSize: 11.5 }}
                  data-testid="cc-ingest-cc-id"
                />
              </label>
              <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 11.5, color: '#334155', minWidth: 0 }}>
                <span>Profile Bindings (comma-separated)</span>
                <input
                  type="text"
                  value={profileBindingsText}
                  title={profileBindingsText}
                  onChange={(e) => setProfileBindingsText(e.target.value)}
                  className="ck-mono"
                  style={{ width: '100%', minWidth: 0, border: '1px solid #cbd5e1', borderRadius: 7, padding: '6px 9px', fontSize: 11.5 }}
                  data-testid="cc-ingest-profiles"
                />
              </label>
              <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 11.5, color: '#334155', minWidth: 0 }}>
                <span>License</span>
                <input
                  type="text"
                  value={licenseName}
                  onChange={(e) => setLicenseName(e.target.value)}
                  className="ck-mono"
                  style={{ width: '100%', minWidth: 0, border: '1px solid #cbd5e1', borderRadius: 7, padding: '6px 9px', fontSize: 11.5 }}
                />
              </label>
              <label style={{ display: 'flex', flexDirection: 'column', gap: 4, fontSize: 11.5, color: '#334155' }}>
                <span>Version</span>
                <input
                  type="text"
                  value={version}
                  onChange={(e) => setVersion(e.target.value)}
                  className="ck-mono"
                  style={{ border: '1px solid #cbd5e1', borderRadius: 7, padding: '6px 9px', fontSize: 11.5 }}
                />
              </label>
            </div>

            <label
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 8,
                marginTop: 12,
                fontSize: 12,
                color: '#334155',
                cursor: 'pointer',
              }}
            >
              <input
                type="checkbox"
                checked={reuseApproved}
                onChange={(e) => setReuseApproved(e.target.checked)}
                data-testid="cc-ingest-reuse-approved"
              />
              <span>Upstream license &amp; provenance reuse approved for bounded CCv2 qualification</span>
            </label>

            <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 14 }}>
              <button
                type="button"
                className="ck-btn ck-btn-l2"
                onClick={() => void handleSubmitIngest()}
                disabled={ingesting}
                data-testid="cc-ingest-submit-btn"
              >
                <PackageCheck size={13} aria-hidden />
                <span>{ingesting ? 'Qualifying & Sealing…' : 'Run Qualification & Preview Draft CCv2'}</span>
              </button>
            </div>

            {ingestNotice && (
              <div
                style={{
                  marginTop: 12,
                  padding: '9px 12px',
                  borderRadius: 8,
                  fontSize: 12,
                  background:
                    ingestNotice.tone === 'ok'
                      ? '#ecfdf5'
                      : ingestNotice.tone === 'err'
                        ? '#fef2f2'
                        : '#eff6ff',
                  border:
                    ingestNotice.tone === 'ok'
                      ? '1px solid #a7f3d0'
                      : ingestNotice.tone === 'err'
                        ? '1px solid #fecaca'
                        : '1px solid #bfdbfe',
                  color:
                    ingestNotice.tone === 'ok'
                      ? '#065f46'
                      : ingestNotice.tone === 'err'
                        ? '#991b1b'
                        : '#1e40af',
                }}
                data-testid="cc-ingest-notice"
              >
                {ingestNotice.message}
              </div>
            )}
          </section>

          {/* Draft CCv2 Package Preview */}
          <section className="ck-card" data-testid="cc-factory-draft-preview">
            <div className="ck-card-title">
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                {preview?.ok ? (
                  <CheckCircle2 size={15} color="#059669" aria-hidden />
                ) : (
                  <ShieldAlert size={15} color="#64748b" aria-hidden />
                )}
                <span>Draft CCv2 Package Preview (Pre-Admission)</span>
              </div>
              {preview && (
                <span className={`ck-pill ${preview.ok ? 'ck-pill-l2' : 'ck-pill-amber'} ck-mono`}>
                  {preview.outcome}
                </span>
              )}
            </div>

            {!preview ? (
              <div style={{ color: '#64748b', fontSize: 12.5, lineHeight: 1.6, padding: '12px 4px' }}>
                Submit an external repository recipe on the left to invoke <code>cc_factory.py</code> bounded
                qualification and held-out parity checks. The sealed CCv2 manifest, cryptographic digest, and
                provenance receipt will appear here for inspection before catalog admission.
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <div className="ck-kv-row">
                  <span>CC ID &amp; Version</span>
                  <strong className="ck-mono">
                    {preview.cc_id} v{preview.version}
                  </strong>
                </div>
                <div className="ck-kv-row">
                  <span>Sealed CCv2 Digest</span>
                  <strong className="ck-mono">{shortDigest(preview.sealed_sha256)}</strong>
                </div>
                <div className="ck-kv-row">
                  <span>Held-Out Parity Checks</span>
                  <strong className="ck-mono" style={{ color: '#059669' }}>
                    {preview.parity_summary.held_out_passed}/{preview.parity_summary.held_out_total} held-out ·{' '}
                    {preview.parity_summary.fault_controls_passed}/{preview.parity_summary.fault_controls_total} fault controls
                  </strong>
                </div>
                <div className="ck-kv-row">
                  <span>Bundle Files</span>
                  <span className="ck-mono" style={{ fontSize: 11 }}>
                    {preview.bundle_files.join(', ') || 'none'}
                  </span>
                </div>
                <button
                  type="button"
                  className="ck-btn ck-btn-ghost"
                  style={{ alignSelf: 'flex-start' }}
                  onClick={() => handleInspectReceipt(preview)}
                >
                  <FileCode2 size={12} aria-hidden />
                  <span>Inspect Full Draft CCv2 JSON</span>
                </button>
              </div>
            )}
          </section>
        </div>
      )}

      {/* ==================== TAB 3: QUALIFICATION RECEIPTS ==================== */}
      {subTab === 'receipts' && (
        <section className="ck-card" data-testid="cc-factory-receipts-card">
          <div className="ck-card-title">
            <span>Qualification &amp; Sealing Receipts (<code>cc_factory.py</code>)</span>
            <span className="ck-pill ck-pill-muted ck-mono">{catalog?.receipts.length ?? 0} receipts</span>
          </div>
          {(catalog?.receipts.length ?? 0) === 0 ? (
            <div style={{ color: '#64748b', fontSize: 12.5, padding: 18, textAlign: 'center' }}>
              No external-repo qualification receipts recorded yet. Use <strong>External-Repo Intake</strong> to
              qualify and preview a draft CCv2 package.
            </div>
          ) : (
            <table className="ck-table">
              <thead>
                <tr>
                  <th>Receipt ID</th>
                  <th>CC ID &amp; Version</th>
                  <th>Outcome</th>
                  <th>Held-Out Parity</th>
                  <th>Sealed SHA-256</th>
                  <th>Recorded</th>
                </tr>
              </thead>
              <tbody>
                {(catalog?.receipts ?? []).map((rec) => (
                  <tr key={rec.receipt_id}>
                    <td className="ck-mono">{rec.receipt_id}</td>
                    <td className="ck-mono">
                      {rec.cc_id} v{rec.version}
                    </td>
                    <td>
                      <span className={`ck-pill ${rec.ok ? 'ck-pill-l2' : 'ck-pill-amber'} ck-mono`}>
                        {rec.outcome}
                      </span>
                    </td>
                    <td className="ck-mono">
                      {rec.parity_summary.held_out_passed}/{rec.parity_summary.held_out_total}
                    </td>
                    <td>
                      <button type="button" className="ck-src-btn" onClick={() => handleInspectReceipt(rec)}>
                        <FileCode2 size={11} aria-hidden />
                        <span className="ck-mono">{shortDigest(rec.sealed_sha256)}</span>
                      </button>
                    </td>
                    <td className="ck-mono" style={{ fontSize: 11, color: '#64748b' }}>
                      {rec.recorded_at}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </section>
      )}
    </div>
  );
}
