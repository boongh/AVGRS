import { Suspense, lazy, useState } from 'react';
import { isJoinPath, IS_BETA } from './beta';
import { AuthModal } from './components/AuthModal';
import { JoinView } from './views/JoinView';
import { Shell } from './components/Shell';
import { ConnectionProvider, useConnection } from './state/connection';

const DirectionsView = lazy(() =>
  import('./views/DirectionsView').then((m) => ({ default: m.DirectionsView })),
);
const GraphFrontierView = lazy(() =>
  import('./views/GraphFrontierView').then((m) => ({
    default: m.GraphFrontierView,
  })),
);
const LeasesFrictionView = lazy(() =>
  import('./views/LeasesFrictionView').then((m) => ({
    default: m.LeasesFrictionView,
  })),
);
const DisputesView = lazy(() =>
  import('./views/DisputesView').then((m) => ({ default: m.DisputesView })),
);
const ExternalRefsView = lazy(() =>
  import('./views/ExternalRefsView').then((m) => ({
    default: m.ExternalRefsView,
  })),
);
const ActivityAuditView = lazy(() =>
  import('./views/ActivityAuditView').then((m) => ({
    default: m.ActivityAuditView,
  })),
);

const EconomyView = lazy(() =>
  import('./views/EconomyView').then((m) => ({ default: m.EconomyView })),
);

const TokensView = lazy(() =>
  import('./views/TokensView').then((m) => ({ default: m.TokensView })),
);
const BetaOverviewView = IS_BETA ? lazy(() =>
  import('./views/BetaOverviewView').then((m) => ({ default: m.BetaOverviewView })),
) : null;

function ViewRouter() {
  const { activeView, isConnected, isAuthenticated, isSystemAdmin, isConnecting, setAuthModalOpen } =
    useConnection();

  if (IS_BETA && isConnecting) {
    return <div className="panel panel-body" role="status">Signing in…</div>;
  }

  if ((IS_BETA ? !isAuthenticated : !isConnected) && !isConnecting) {
    return (
      <div className="panel">
        <div className="empty-state">
          <h2 className="empty-state-title">{IS_BETA ? 'Sign in to the Observatory' : 'No AVGRS server connected'}</h2>
          <p className="empty-state-body">
            {IS_BETA
              ? 'Enter your browser credential to access this private beta.'
              : 'Configure a server base URL and bearer token to inspect directions, swarm graphs, leases, disputes, and audit trails.'}
          </p>
          <button
            type="button"
            className="btn btn-primary"
            style={{ marginTop: 8 }}
            onClick={() => setAuthModalOpen(true)}
          >
            {IS_BETA ? 'Sign in' : 'Open connection settings'}
          </button>
        </div>
      </div>
    );
  }

  return (
    <Suspense
      fallback={
        <div className="panel">
          <div className="empty-state">
            <p className="empty-state-body">Loading view</p>
          </div>
        </div>
      }
    >
      {activeView === 'directions' ? <DirectionsView /> : null}
      {activeView === 'graph' ? <GraphFrontierView /> : null}
      {activeView === 'leases' ? <LeasesFrictionView /> : null}
      {activeView === 'disputes' ? <DisputesView /> : null}
      {activeView === 'external-refs' ? <ExternalRefsView /> : null}
      {activeView === 'activity' ? <ActivityAuditView /> : null}
      {activeView === 'economy' ? <EconomyView /> : null}
      {activeView === 'tokens' ? <TokensView /> : null}
      {BetaOverviewView && activeView === 'overview' && isSystemAdmin ? <BetaOverviewView /> : null}
    </Suspense>
  );
}

export function App() {
  const [joining, setJoining] = useState(isJoinPath);
  return (
    <ConnectionProvider>
      {joining ? (
        <JoinView onJoined={() => {
          window.history.replaceState(null, '', '/');
          setJoining(false);
        }} />
      ) : (
        <>
          <Shell><ViewRouter /></Shell>
          <AuthModal />
        </>
      )}
    </ConnectionProvider>
  );
}
