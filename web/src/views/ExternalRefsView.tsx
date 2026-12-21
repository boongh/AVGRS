import { Fragment, useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  BookOpen,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  RefreshCw,
  Search,
} from 'lucide-react';
import { useConnection } from '../state/connection';
import { StageBadge } from '../components/StageBadge';
import { AuthRequiredState } from '../components/ops/AuthRequiredState';
import {
  describeExternalRef,
  extractErrorMessage,
  formatTimestamp,
  shortId,
} from '../components/ops/format';
import type { ExternalRefNodeHit, ExternalRefSummary } from '../api/types';
import '../components/ops/ops.css';

interface ExpandedRefState {
  loading: boolean;
  loadingMore: boolean;
  error: string | null;
  items: ExternalRefNodeHit[];
  nextCursor: string | null;
}

export function ExternalRefsView() {
  const {
    client,
    isAuthenticated,
    directions,
    subscribeSse,
    clockVersion,
    openNodeInspector,
    selectDirection,
  } = useConnection();

  const [searchInput, setSearchInput] = useState<string>('');
  const [debouncedQuery, setDebouncedQuery] = useState<string>('');
  const [directionFilter, setDirectionFilter] = useState<string>('');

  const [refs, setRefs] = useState<ExternalRefSummary[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [loadingMore, setLoadingMore] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);

  const [expandedUris, setExpandedUris] = useState<Record<string, boolean>>({});
  const [citingMap, setCitingMap] = useState<Record<string, ExpandedRefState>>({});

  // Debounce search query cleanly
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(searchInput.trim());
    }, 240);
    return () => window.clearTimeout(timer);
  }, [searchInput]);

  const loadRefs = useCallback(
    async (cursor?: string, append = false) => {
      if (!isAuthenticated) return;
      if (append) {
        setLoadingMore(true);
      } else {
        setLoading(true);
        setError(null);
      }
      try {
        const res = await client.listExternalRefs({
          direction_id: directionFilter || undefined,
          q: debouncedQuery || undefined,
          cursor,
          limit: 50,
        });
        setRefs((prev) => (append ? [...prev, ...res.items] : res.items));
        setNextCursor(res.next_cursor);
      } catch (err) {
        setError(extractErrorMessage(err));
      } finally {
        setLoading(false);
        setLoadingMore(false);
      }
    },
    [client, debouncedQuery, directionFilter, isAuthenticated],
  );

  useEffect(() => {
    void loadRefs();
  }, [loadRefs, clockVersion]);

  useEffect(() => {
    if (!isAuthenticated) return;
    let refreshTimer: number | null = null;
    const unsubscribe = subscribeSse((evt) => {
      if (evt.type === 'domain') {
        if (refreshTimer !== null) window.clearTimeout(refreshTimer);
        refreshTimer = window.setTimeout(() => {
          refreshTimer = null;
          void loadRefs();
        }, 350);
      }
    });
    return () => {
      unsubscribe();
      if (refreshTimer !== null) window.clearTimeout(refreshTimer);
    };
  }, [isAuthenticated, loadRefs, subscribeSse]);

  const loadCitingNodes = useCallback(
    async (canonicalUri: string, cursor?: string, append = false) => {
      setCitingMap((prev) => ({
        ...prev,
        [canonicalUri]: {
          loading: !append,
          loadingMore: append,
          error: null,
          items: prev[canonicalUri]?.items ?? [],
          nextCursor: prev[canonicalUri]?.nextCursor ?? null,
        },
      }));
      try {
        const res = await client.lookupExternalRef(canonicalUri, {
          cursor,
          limit: 50,
        });
        setCitingMap((prev) => ({
          ...prev,
          [canonicalUri]: {
            loading: false,
            loadingMore: false,
            error: null,
            items: append
              ? [...(prev[canonicalUri]?.items ?? []), ...res.items]
              : res.items,
            nextCursor: res.next_cursor,
          },
        }));
      } catch (err) {
        setCitingMap((prev) => ({
          ...prev,
          [canonicalUri]: {
            loading: false,
            loadingMore: false,
            error: extractErrorMessage(err),
            items: prev[canonicalUri]?.items ?? [],
            nextCursor: prev[canonicalUri]?.nextCursor ?? null,
          },
        }));
      }
    },
    [client],
  );

  const toggleRow = (canonicalUri: string) => {
    setExpandedUris((prev) => {
      const nextOpen = !prev[canonicalUri];
      if (nextOpen && !citingMap[canonicalUri]) {
        void loadCitingNodes(canonicalUri);
      }
      return { ...prev, [canonicalUri]: nextOpen };
    });
  };

  const summaryStats = useMemo(() => {
    let totalCitations = 0;
    let arxivCount = 0;
    let doiCount = 0;
    const dirSet = new Set<string>();
    for (const ref of refs) {
      totalCitations += ref.node_count;
      const lower = ref.canonical_uri.toLowerCase();
      if (lower.startsWith('arxiv:')) arxivCount += 1;
      else if (lower.startsWith('doi:')) doiCount += 1;
      for (const dirId of ref.direction_ids) {
        dirSet.add(dirId);
      }
    }
    return {
      totalCitations,
      arxivCount,
      doiCount,
      directionCount: dirSet.size,
    };
  }, [refs]);

  if (!isAuthenticated) {
    return (
      <>
        <div className="view-header">
          <div>
            <h1 className="view-title">External references directory</h1>
            <p className="view-description">
              Canonical scholarly URIs indexed across Research Directions with citing node
              drill-down
            </p>
          </div>
        </div>
        <AuthRequiredState
          title="Authentication required for external references directory"
          description="Sign in with any valid AVGRS bearer token to browse and search all indexed canonical URIs across Directions."
        />
      </>
    );
  }

  return (
    <>
      <div className="view-header">
        <div>
          <h1 className="view-title">External references directory</h1>
          <p className="view-description">
            Canonical arXiv, DOI, and HTTP references cited by proposal nodes across
            Research Directions
          </p>
        </div>
        <div className="view-actions">
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => void loadRefs()}
            disabled={loading}
          >
            <RefreshCw size={16} strokeWidth={1.5} aria-hidden="true" />
            Refresh
          </button>
        </div>
      </div>

      <div className="stat-row">
        <div className="stat-tile">
          <span className="stat-label">Indexed URIs</span>
          <span className="stat-value">{refs.length}</span>
          <span className="stat-meta">
            {summaryStats.arxivCount} arXiv, {summaryStats.doiCount} DOI
          </span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Total node citations</span>
          <span className="stat-value">{summaryStats.totalCitations}</span>
          <span className="stat-meta">Across loaded references</span>
        </div>
        <div className="stat-tile">
          <span className="stat-label">Directions referencing</span>
          <span className="stat-value">{summaryStats.directionCount}</span>
          <span className="stat-meta">Distinct Directions in view</span>
        </div>
      </div>

      <section className="panel" aria-label="Canonical external references table">
        <div className="ops-filter-bar">
          <div className="ops-filter-group" style={{ flex: 1 }}>
            <label className="ops-filter-field ops-filter-field-wide">
              <span className="ops-filter-label">Search canonical URI</span>
              <div style={{ position: 'relative', display: 'flex', alignItems: 'center' }}>
                <Search
                  size={16}
                  strokeWidth={1.5}
                  className="text-muted"
                  aria-hidden="true"
                  style={{ position: 'absolute', left: 10, pointerEvents: 'none' }}
                />
                <input
                  type="search"
                  className="input input-sm mono"
                  style={{ paddingLeft: 32 }}
                  value={searchInput}
                  onChange={(e) => setSearchInput(e.target.value)}
                  placeholder="Filter by arxiv:, doi:, or URL"
                />
              </div>
            </label>

            <label className="ops-filter-field">
              <span className="ops-filter-label">Direction</span>
              <select
                className="select select-sm"
                value={directionFilter}
                onChange={(e) => setDirectionFilter(e.target.value)}
              >
                <option value="">All directions</option>
                {directions.map((d) => (
                  <option key={d.direction_id} value={d.direction_id}>
                    {d.direction_id}
                  </option>
                ))}
              </select>
            </label>
          </div>

          {(searchInput || directionFilter) && (
            <button
              type="button"
              className="btn btn-ghost btn-sm"
              onClick={() => {
                setSearchInput('');
                setDirectionFilter('');
              }}
            >
              Clear filters
            </button>
          )}
        </div>

        {error ? (
          <div className="panel-body-compact">
            <div className="banner banner-error" role="alert">
              <AlertTriangle size={16} strokeWidth={1.5} aria-hidden="true" />
              <span>{error}</span>
            </div>
          </div>
        ) : null}

        <div className="panel-scroll" tabIndex={0} role="region" aria-label="Canonical external reference rows">
          <table className="data-table">
            <thead>
              <tr>
                <th style={{ width: 36 }} aria-label="Expand" />
                <th>Canonical URI</th>
                <th className="num">Citing nodes</th>
                <th>Directions</th>
              </tr>
            </thead>
            <tbody>
              {loading && refs.length === 0 ? (
                <tr>
                  <td colSpan={4}>
                    <div className="empty-state">
                      <p className="empty-state-body">Loading external references…</p>
                    </div>
                  </td>
                </tr>
              ) : refs.length === 0 ? (
                <tr>
                  <td colSpan={4}>
                    <div className="empty-state">
                      <BookOpen
                        size={18}
                        strokeWidth={1.5}
                        className="text-muted"
                        aria-hidden="true"
                      />
                      <p className="empty-state-title">No external references indexed</p>
                      <p className="empty-state-body">
                        When proposals cite canonical arXiv, DOI, or HTTP sources, they
                        appear here with cross-Direction node lookups.
                      </p>
                    </div>
                  </td>
                </tr>
              ) : (
                refs.map((ref) => {
                  const isExpanded = Boolean(expandedUris[ref.canonical_uri]);
                  const scheme = describeExternalRef(ref.canonical_uri);
                  const citing = citingMap[ref.canonical_uri];

                  return (
                    <Fragment key={ref.canonical_uri}>
                      <tr
                        className={`clickable ${isExpanded ? 'selected' : ''}`}
                        onClick={() => toggleRow(ref.canonical_uri)}
                      >
                        <td>
                          {isExpanded ? (
                            <ChevronDown
                              size={16}
                              strokeWidth={1.5}
                              className="text-secondary"
                              aria-hidden="true"
                            />
                          ) : (
                            <ChevronRight
                              size={16}
                              strokeWidth={1.5}
                              className="text-muted"
                              aria-hidden="true"
                            />
                          )}
                        </td>
                        <td>
                          <div className="ops-row-inline">
                            <span className="badge">{scheme.label}</span>
                            <span className="mono" style={{ fontSize: 13 }}>
                              {ref.canonical_uri}
                            </span>
                            {scheme.href ? (
                              <a
                                href={scheme.href}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="link-btn"
                                title={`Open ${scheme.href}`}
                                onClick={(e) => e.stopPropagation()}
                              >
                                <ExternalLink
                                  size={16}
                                  strokeWidth={1.5}
                                  aria-hidden="true"
                                />
                              </a>
                            ) : null}
                          </div>
                        </td>
                        <td className="num">{ref.node_count}</td>
                        <td>
                          <div className="ops-pill-list">
                            {ref.direction_ids.map((dirId) => (
                              <button
                                key={dirId}
                                type="button"
                                className="ops-dir-pill"
                                title={`Open direction ${dirId}`}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  selectDirection(dirId, true);
                                }}
                              >
                                {dirId}
                              </button>
                            ))}
                          </div>
                        </td>
                      </tr>

                      {isExpanded ? (
                        <tr className="ops-expand-row">
                          <td colSpan={4}>
                            <div className="ops-expand-content">
                              <div
                                className="ops-row-inline"
                                style={{ justifyContent: 'space-between' }}
                              >
                                <h3 className="ops-section-heading">
                                  Citing nodes across all Directions
                                </h3>
                                <button
                                  type="button"
                                  className="btn btn-ghost btn-xs"
                                  onClick={() =>
                                    void loadCitingNodes(ref.canonical_uri)
                                  }
                                  disabled={citing?.loading}
                                >
                                  <RefreshCw
                                    size={16}
                                    strokeWidth={1.5}
                                    aria-hidden="true"
                                  />
                                  Reload citations
                                </button>
                              </div>

                              {citing?.error ? (
                                <div className="banner banner-error" role="alert">
                                  <AlertTriangle
                                    size={16}
                                    strokeWidth={1.5}
                                    aria-hidden="true"
                                  />
                                  <span>{citing.error}</span>
                                </div>
                              ) : citing?.loading && citing.items.length === 0 ? (
                                <p
                                  className="text-muted"
                                  style={{ margin: 0, fontSize: 13 }}
                                >
                                  Loading citing nodes…
                                </p>
                              ) : citing && citing.items.length > 0 ? (
                                <>
                                  <div
                                    className="table-wrap"
                                    style={{
                                      border: '1px solid var(--border-default)',
                                      borderRadius: 'var(--radius-sm)',
                                      background: 'var(--bg-surface)',
                                    }}
                                  >
                                    <table className="data-table">
                                      <thead>
                                        <tr>
                                          <th>Node</th>
                                          <th>Direction</th>
                                          <th>Stage</th>
                                          <th className="num">Created</th>
                                        </tr>
                                      </thead>
                                      <tbody>
                                        {citing.items.map((hit) => (
                                          <tr key={`${hit.direction_id}:${hit.node_id}`}>
                                            <td>
                                              <button
                                                type="button"
                                                className="link-btn"
                                                title={`Inspect node ${hit.node_id}`}
                                                onClick={() =>
                                                  openNodeInspector(
                                                    hit.node_id,
                                                    hit.direction_id,
                                                  )
                                                }
                                              >
                                                {shortId(hit.node_id, 18)}
                                              </button>
                                            </td>
                                            <td>
                                              <button
                                                type="button"
                                                className="ops-dir-pill"
                                                onClick={() =>
                                                  selectDirection(hit.direction_id, true)
                                                }
                                              >
                                                {hit.direction_id}
                                              </button>
                                            </td>
                                            <td>
                                              <StageBadge
                                                stage={hit.effective_stage}
                                                tainted={hit.tainted}
                                              />
                                            </td>
                                            <td className="num">
                                              {formatTimestamp(hit.created_at)}
                                            </td>
                                          </tr>
                                        ))}
                                      </tbody>
                                    </table>
                                  </div>

                                  {citing.nextCursor ? (
                                    <div>
                                      <button
                                        type="button"
                                        className="btn btn-xs"
                                        disabled={citing.loadingMore}
                                        onClick={() =>
                                          void loadCitingNodes(
                                            ref.canonical_uri,
                                            citing.nextCursor ?? undefined,
                                            true,
                                          )
                                        }
                                      >
                                        {citing.loadingMore
                                          ? 'Loading…'
                                          : 'Load more citing nodes'}
                                      </button>
                                    </div>
                                  ) : null}
                                </>
                              ) : (
                                <p
                                  className="text-muted"
                                  style={{ margin: 0, fontSize: 13 }}
                                >
                                  No citing nodes returned for this canonical URI.
                                </p>
                              )}
                            </div>
                          </td>
                        </tr>
                      ) : null}
                    </Fragment>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

        <div className="ops-table-footer">
          <span className="tabular">
            Showing {refs.length} canonical reference{refs.length === 1 ? '' : 's'}
          </span>
          {nextCursor ? (
            <button
              type="button"
              className="btn btn-sm"
              disabled={loadingMore}
              onClick={() => void loadRefs(nextCursor, true)}
            >
              {loadingMore ? 'Loading…' : 'Load more'}
            </button>
          ) : null}
        </div>
      </section>
    </>
  );
}
