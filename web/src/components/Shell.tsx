import React, { useState } from 'react';
import {
  Activity,
  BookMarked,
  Compass,
  GitBranch,
  KeyRound,
  Menu,
  Scale,
  Timer,
  X,
  type LucideIcon,
} from 'lucide-react';
import { useConnection, type AppViewId } from '../state/connection';
import { TestClockBar } from './TestClockBar';
import { ThemeToggle } from './ThemeToggle';

interface NavEntry {
  id: AppViewId;
  label: string;
  section: 'Research' | 'Operations';
  icon: LucideIcon;
}

const NAV_ITEMS: readonly NavEntry[] = [
  { id: 'directions', label: 'Directions', section: 'Research', icon: Compass },
  { id: 'graph', label: 'Graph & frontier', section: 'Research', icon: GitBranch },
  { id: 'leases', label: 'Leases & friction', section: 'Operations', icon: Timer },
  { id: 'disputes', label: 'Dispute pool', section: 'Operations', icon: Scale },
  { id: 'external-refs', label: 'External refs', section: 'Operations', icon: BookMarked },
  { id: 'activity', label: 'Activity & audit', section: 'Operations', icon: Activity },
  { id: 'tokens', label: 'Tokens', section: 'Operations', icon: KeyRound },
] as const;

const VIEW_TITLES: Record<AppViewId, string> = {
  directions: 'Directions',
  graph: 'Graph & frontier',
  leases: 'Leases & friction',
  disputes: 'Dispute pool',
  'external-refs': 'External refs',
  activity: 'Activity & audit',
  tokens: 'Tokens',
};

function BrandGlyph() {
  return (
    <svg
      className="brand-mark"
      viewBox="0 0 24 24"
      fill="none"
      aria-hidden="true"
    >
      <path
        d="M5 6.5L12 12M5 17.5L12 12M12 12L19 12"
        stroke="currentColor"
        strokeWidth="1.6"
        strokeLinecap="round"
      />
      <circle cx="5" cy="6.5" r="2.25" fill="currentColor" />
      <circle cx="5" cy="17.5" r="2.25" fill="currentColor" />
      <circle cx="12" cy="12" r="2.5" stroke="currentColor" strokeWidth="1.6" fill="var(--bg-elevated)" />
      <circle cx="19" cy="12" r="2.25" fill="currentColor" />
    </svg>
  );
}

export function Shell({ children }: { children: React.ReactNode }) {
  const {
    baseUrl,
    health,
    me,
    sseStatus,
    sseError,
    directions,
    activeView,
    setActiveView,
    selectedDirectionId,
    selectDirection,
    setAuthModalOpen,
  } = useConnection();

  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  const sseLabel =
    sseStatus === 'connected'
      ? 'Stream connected'
      : sseStatus === 'reconnecting'
        ? 'Reconnecting'
        : sseStatus === 'connecting'
          ? 'Connecting'
          : sseStatus === 'unauthorized'
            ? 'Stream unauthorized'
            : 'Stream offline';

  const sseDotClass =
    sseStatus === 'connected'
      ? 'status-dot ok'
      : sseStatus === 'reconnecting' || sseStatus === 'connecting'
        ? 'status-dot warn'
        : sseStatus === 'unauthorized'
          ? 'status-dot error'
          : 'status-dot';

  const renderSection = (section: 'Research' | 'Operations') => {
    const items = NAV_ITEMS.filter((item) => item.section === section);
    return (
      <div className="nav-section" key={section}>
        <div className="nav-section-label">{section}</div>
        {items.map((item) => {
          const Icon = item.icon;
          const isActive = activeView === item.id;
          return (
            <button
              key={item.id}
              type="button"
              className={`nav-item${isActive ? ' active' : ''}`}
              aria-current={isActive ? 'page' : undefined}
              onClick={() => {
                setActiveView(item.id);
                setMobileNavOpen(false);
              }}
            >
              <Icon size={16} strokeWidth={1.5} />
              <span>{item.label}</span>
            </button>
          );
        })}
      </div>
    );
  };

  return (
    <div className="app-shell">
      {mobileNavOpen ? (
        <div
          className="modal-backdrop"
          style={{ zIndex: 19, background: 'var(--backdrop-mobile)' }}
          onClick={() => setMobileNavOpen(false)}
        />
      ) : null}

      <aside className={`app-sidebar${mobileNavOpen ? ' open' : ''}`} aria-label="Primary navigation">
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
          <div className="brand-row">
            <BrandGlyph />
            <div>
              <div className="brand-name">AVGRS</div>
              <div className="brand-sub">Swarm observatory</div>
            </div>
          </div>
          <button
            type="button"
            className="btn btn-ghost btn-xs mobile-menu-btn"
            aria-label="Close navigation"
            onClick={() => setMobileNavOpen(false)}
          >
            <X size={16} strokeWidth={1.5} />
          </button>
        </div>

        <nav style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
          {renderSection('Research')}
          {renderSection('Operations')}
        </nav>

        <div className="sidebar-footer">
          <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
            <span className="kv-label">Endpoint</span>
            <span className="mono truncate" style={{ fontSize: 12 }} title={baseUrl}>
              {baseUrl.replace(/^https?:\/\//, '')}
            </span>
          </div>

          {health ? (
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12, color: 'var(--text-muted)' }}>
              <span className="mono">api v{health.protocol_version}</span>
              {health.test_clock_enabled ? (
                <span className="badge badge-tainted">Test clock</span>
              ) : null}
            </div>
          ) : null}

          <button
            type="button"
            className="btn btn-sm"
            style={{ width: '100%', justifyContent: 'flex-start' }}
            onClick={() => setAuthModalOpen(true)}
          >
            <KeyRound size={15} strokeWidth={1.5} />
            <span className="truncate">{me ? me.actor_id : 'Connect server'}</span>
          </button>
        </div>
      </aside>

      <div className="app-column">
        <header className="app-topbar">
          <div className="topbar-left">
            <button
              type="button"
              className="btn btn-ghost btn-sm mobile-menu-btn"
              aria-label="Open navigation"
              onClick={() => setMobileNavOpen(true)}
            >
              <Menu size={16} strokeWidth={1.5} />
            </button>
            <h1 className="topbar-title">{VIEW_TITLES[activeView]}</h1>

            {directions.length > 0 ? (
              <select
                aria-label="Focused direction"
                className="select select-sm mono"
                style={{ width: 'auto', maxWidth: 260 }}
                value={selectedDirectionId ?? ''}
                onChange={(e) => selectDirection(e.target.value || null, false)}
              >
                <option value="">All directions</option>
                {directions.map((dir) => (
                  <option key={dir.direction_id} value={dir.direction_id}>
                    {dir.direction_id} ({dir.status})
                  </option>
                ))}
              </select>
            ) : null}
          </div>

          <div className="topbar-right">
            <ThemeToggle />
            <div className="sse-pill" title={sseError ?? sseLabel}>
              <span className={sseDotClass} />
              <span>{sseLabel}</span>
            </div>

            {me ? (
              <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <span className="mono" style={{ fontSize: 12.5, color: 'var(--text-primary)' }}>
                  {me.actor_id}
                </span>
                {me.roles.slice(0, 2).map((role) => (
                  <span
                    key={role}
                    className={`badge${role === 'SYSTEM_ADMIN' ? ' badge-accent' : ''}`}
                  >
                    {role}
                  </span>
                ))}
                {me.roles.length > 2 ? (
                  <span className="badge" title={me.roles.join(', ')}>
                    +{me.roles.length - 2}
                  </span>
                ) : null}
              </div>
            ) : (
              <button
                type="button"
                className="btn btn-primary btn-sm"
                onClick={() => setAuthModalOpen(true)}
              >
                <KeyRound size={15} strokeWidth={1.5} />
                Sign in
              </button>
            )}
          </div>
        </header>

        <TestClockBar />

        <main className="app-main">{children}</main>
      </div>
    </div>
  );
}
