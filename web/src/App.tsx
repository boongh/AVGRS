import { Suspense, lazy } from 'react';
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

function ViewRouter() {
  const { activeView, isConnected, isConnecting, setAuthModalOpen } =
    useConnection();

  if (!isConnected && !isConnecting) {
    return (
      <div className="panel">
        <div className="empty-state">
          <h2 className="empty-state-title">No AVGRS server connected</h2>
          <p className="empty-state-body">
            Configure a server base URL and bearer token to inspect directions,
            swarm graphs, leases, disputes, and audit trails.
          </p>
          <button
            type="button"
            className="btn btn-primary"
            style={{ marginTop: 8 }}
            onClick={() => setAuthModalOpen(true)}
          >
            Open connection settings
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
    </Suspense>
  );
}

export function App() {
  if (window.location.pathname === '/join') {
    return <ConnectionProvider><JoinView /></ConnectionProvider>;
  }
  return (
    <ConnectionProvider>
      <Shell>
        <ViewRouter />
      </Shell>
      <AuthModal />
    </ConnectionProvider>
  );
}
