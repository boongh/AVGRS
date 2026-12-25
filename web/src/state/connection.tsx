import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { ApiError, AvgrsApiClient } from '../api/client';
import { AvgrsSseClient, type SseConnectionState } from '../api/sse';
import type {
  DirectionResponse,
  HealthResponse,
  MeResponse,
  ReputationResponse,
  SseEvent,
} from '../api/types';

export type AppViewId =
  | 'directions'
  | 'graph'
  | 'leases'
  | 'disputes'
  | 'external-refs'
  | 'activity'
  | 'economy'
  | 'tokens';

export interface DevTokenPreset {
  label: string;
  roleHint: string;
  token: string;
}

export const DEV_TOKEN_PRESETS: readonly DevTokenPreset[] = [
  {
    label: 'System admin',
    roleHint: 'SYSTEM_ADMIN',
    token: 'avgrs-admin-token',
  },
  {
    label: 'Proposer',
    roleHint: 'CONTRIBUTOR',
    token: 'avgrs-proposer-token',
  },
  {
    label: 'Auditor',
    roleHint: 'AUDITOR / REVIEWER',
    token: 'avgrs-auditor-token',
  },
  {
    label: 'Evidencer 1',
    roleHint: 'EVIDENCER',
    token: 'avgrs-evidencer-1-token',
  },
  {
    label: 'Reviewer',
    roleHint: 'REVIEWER',
    token: 'avgrs-reviewer-token',
  },
  {
    label: 'Arbiter',
    roleHint: 'DISPUTE_ARBITER',
    token: 'avgrs-arbiter-token',
  },
] as const;

const SESSION_BASE_URL_KEY = 'avgrs.observatory.baseUrl';
const SESSION_TOKEN_KEY = 'avgrs.observatory.token';
const SESSION_PRIVACY_BLIND_MODE_KEY = 'avgrs.privacy_blind_mode';
const DEFAULT_BASE_URL = ['localhost', '127.0.0.1', '[::1]'].includes(window.location.hostname)
  ? 'http://127.0.0.1:8000'
  : window.location.origin;

function readSession(key: string, fallback: string): string {
  try {
    return window.sessionStorage.getItem(key) ?? fallback;
  } catch {
    return fallback;
  }
}

function writeSession(key: string, value: string): void {
  try {
    if (value) {
      window.sessionStorage.setItem(key, value);
    } else {
      window.sessionStorage.removeItem(key);
    }
  } catch {
    // Ignore storage unavailability in restricted contexts
  }
}

export function isLoopbackUrl(urlString: string): boolean {
  try {
    const parsed = new URL(urlString);
    return (
      parsed.hostname === '127.0.0.1' ||
      parsed.hostname === 'localhost' ||
      parsed.hostname === '::1' ||
      parsed.hostname === '[::1]'
    );
  } catch {
    return false;
  }
}

export interface ConnectionContextValue {
  baseUrl: string;
  token: string;
  client: AvgrsApiClient;
  health: HealthResponse | null;
  me: MeResponse | null;
  myReputation: ReputationResponse | null;
  refreshMyReputation: () => Promise<void>;
  privacyBlindMode: boolean;
  setPrivacyBlindMode: (enabled: boolean) => void;
  isConnected: boolean;
  isAuthenticated: boolean;
  isConnecting: boolean;
  connectionError: string | null;
  authModalOpen: boolean;
  setAuthModalOpen: (open: boolean) => void;
  connect: (nextBaseUrl: string, nextToken: string) => Promise<boolean>;
  disconnect: () => void;
  reconnect: () => Promise<boolean>;

  // Live SSE transport
  sseStatus: SseConnectionState;
  sseError: string | null;
  subscribeSse: (listener: (event: SseEvent) => void) => () => void;

  // Deterministic dev/test clock (strictly gated on health.test_clock_enabled)
  testClockNow: number | null;
  clockVersion: number;
  refreshClock: () => Promise<number | null>;
  advanceClock: (seconds: number) => Promise<number | null>;
  effectiveNow: () => number;

  // Shared Directions index & navigation
  directions: DirectionResponse[];
  refreshDirections: () => Promise<DirectionResponse[]>;
  activeView: AppViewId;
  setActiveView: (view: AppViewId) => void;
  selectedDirectionId: string | null;
  selectDirection: (directionId: string | null, switchToGraph?: boolean) => void;
  focusedNodeId: string | null;
  openNodeInspector: (nodeId: string, directionId?: string | null) => void;
  clearFocusedNode: () => void;

  // Role capability helpers derived from GET /api/v1/me
  isSystemAdmin: boolean;
  canAdminDirection: (directionId?: string | null) => boolean;
  canAdjudicateDispute: (directionId?: string | null) => boolean;
}

const ConnectionContext = createContext<ConnectionContextValue | null>(null);

export function ConnectionProvider({ children }: { children: React.ReactNode }) {
  const [baseUrl, setBaseUrl] = useState<string>(() =>
    readSession(SESSION_BASE_URL_KEY, DEFAULT_BASE_URL),
  );
  const [token, setToken] = useState<string>(() =>
    readSession(SESSION_TOKEN_KEY, ''),
  );
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [me, setMe] = useState<MeResponse | null>(null);
  const [myReputation, setMyReputation] = useState<ReputationResponse | null>(null);
  const [privacyBlindMode, setPrivacyBlindModeState] = useState<boolean>(
    () => readSession(SESSION_PRIVACY_BLIND_MODE_KEY, '') === 'true',
  );
  const [isConnecting, setIsConnecting] = useState<boolean>(false);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const [authModalOpen, setAuthModalOpen] = useState<boolean>(false);

  const [sseStatus, setSseStatus] = useState<SseConnectionState>('disconnected');
  const [sseError, setSseError] = useState<string | null>(null);
  const sseListenersRef = useRef<Set<(event: SseEvent) => void>>(new Set());

  const [testClockNow, setTestClockNow] = useState<number | null>(null);
  const [clockVersion, setClockVersion] = useState<number>(0);

  const [directions, setDirections] = useState<DirectionResponse[]>([]);
  const [activeView, setActiveView] = useState<AppViewId>('directions');
  const [selectedDirectionId, setSelectedDirectionId] = useState<string | null>(null);
  const [focusedNodeId, setFocusedNodeId] = useState<string | null>(null);

  const client = useMemo(() => new AvgrsApiClient(baseUrl, token), [baseUrl, token]);

  const setPrivacyBlindMode = useCallback((enabled: boolean) => {
    setPrivacyBlindModeState(enabled);
    writeSession(SESSION_PRIVACY_BLIND_MODE_KEY, enabled ? 'true' : '');
  }, []);

  const refreshMyReputationWith = useCallback(async (api: AvgrsApiClient) => {
    try {
      const rep = await api.getMyReputation();
      setMyReputation(rep);
    } catch {
      setMyReputation(null);
    }
  }, []);

  const refreshMyReputation = useCallback(async () => {
    if (!me) {
      setMyReputation(null);
      return;
    }
    await refreshMyReputationWith(client);
  }, [client, me, refreshMyReputationWith]);

  const subscribeSse = useCallback((listener: (event: SseEvent) => void) => {
    sseListenersRef.current.add(listener);
    return () => {
      sseListenersRef.current.delete(listener);
    };
  }, []);

  const refreshDirectionsWith = useCallback(async (api: AvgrsApiClient) => {
    try {
      const page = await api.listDirections({ limit: 200 });
      setDirections(page.items);
      setSelectedDirectionId((prev) => {
        if (prev && page.items.some((d) => d.direction_id === prev)) {
          return prev;
        }
        const firstActive = page.items.find((d) => d.status === 'ACTIVE');
        return firstActive?.direction_id ?? page.items[0]?.direction_id ?? null;
      });
      return page.items;
    } catch {
      return [];
    }
  }, []);

  const refreshDirections = useCallback(
    () => refreshDirectionsWith(client),
    [client, refreshDirectionsWith],
  );

  const refreshClockWith = useCallback(async (api: AvgrsApiClient, enabled: boolean) => {
    if (!enabled) {
      setTestClockNow(null);
      return null;
    }
    try {
      const res = await api.getTestClock();
      setTestClockNow(res.now);
      return res.now;
    } catch {
      return null;
    }
  }, []);

  const refreshClock = useCallback(
    () => refreshClockWith(client, health?.test_clock_enabled === true),
    [client, health?.test_clock_enabled, refreshClockWith],
  );

  const advanceClock = useCallback(
    async (seconds: number): Promise<number | null> => {
      if (health?.test_clock_enabled !== true) {
        return null;
      }
      const res = await client.advanceTestClock(seconds);
      setTestClockNow(res.now);
      setClockVersion((v) => v + 1);
      return res.now;
    },
    [client, health?.test_clock_enabled],
  );

  const effectiveNow = useCallback((): number => {
    if (health?.test_clock_enabled === true && testClockNow !== null) {
      return testClockNow;
    }
    return Date.now() / 1000;
  }, [health?.test_clock_enabled, testClockNow]);

  const bootstrap = useCallback(
    async (targetBaseUrl: string, targetToken: string): Promise<boolean> => {
      const cleanBaseUrl = targetBaseUrl.trim().replace(/\/+$/, '') || DEFAULT_BASE_URL;
      const cleanToken = targetToken.trim();
      setIsConnecting(true);
      setConnectionError(null);

      const api = new AvgrsApiClient(cleanBaseUrl, cleanToken);
      try {
        const nextHealth = await api.getHealth();
        setBaseUrl(cleanBaseUrl);
        setToken(cleanToken);
        writeSession(SESSION_BASE_URL_KEY, cleanBaseUrl);
        writeSession(SESSION_TOKEN_KEY, cleanToken);
        setHealth(nextHealth);

        if (nextHealth.test_clock_enabled) {
          await refreshClockWith(api, true);
        } else {
          setTestClockNow(null);
        }

        try {
          const nextMe = await api.getMe();
          setMe(nextMe);
        } catch (err) {
          setMe(null);
          setMyReputation(null);
          if (err instanceof ApiError && err.status === 401) {
            setConnectionError(
              cleanToken
                ? 'Bearer token rejected by server (401 Unauthorized)'
                : 'Connected to server; enter a bearer token to unlock observability and admin views',
            );
          } else if (err instanceof Error) {
            setConnectionError(err.message);
          }
          await refreshDirectionsWith(api);
          return false;
        }

        await Promise.all([
          refreshDirectionsWith(api),
          refreshMyReputationWith(api),
        ]);
        return true;
      } catch (err) {
        setHealth(null);
        setMe(null);
        setMyReputation(null);
        setTestClockNow(null);
        const msg =
          err instanceof ApiError
            ? `${err.code}: ${err.message}`
            : err instanceof Error
              ? err.message
              : 'Unable to reach AVGRS server';
        setConnectionError(msg);
        return false;
      } finally {
        setIsConnecting(false);
      }
    },
    [refreshClockWith, refreshDirectionsWith, refreshMyReputationWith],
  );

  const connect = useCallback(
    async (nextBaseUrl: string, nextToken: string): Promise<boolean> => {
      const ok = await bootstrap(nextBaseUrl, nextToken);
      if (ok) {
        setAuthModalOpen(false);
      }
      return ok;
    },
    [bootstrap],
  );

  const reconnect = useCallback(
    () => bootstrap(baseUrl, token),
    [baseUrl, bootstrap, token],
  );

  const disconnect = useCallback(() => {
    setToken('');
    writeSession(SESSION_TOKEN_KEY, '');
    setMe(null);
    setMyReputation(null);
    setActiveView((prev) => (prev === 'economy' ? 'directions' : prev));
    setSseStatus('disconnected');
    setSseError(null);
    setConnectionError(null);
    setAuthModalOpen(true);
  }, []);

  // Auto-bootstrap once on mount if a session token is present, otherwise probe health & open modal
  const initializedRef = useRef(false);
  useEffect(() => {
    if (initializedRef.current) return;
    initializedRef.current = true;
    if (window.location.pathname === '/join') return;
    const savedUrl = readSession(SESSION_BASE_URL_KEY, DEFAULT_BASE_URL);
    const savedToken = readSession(SESSION_TOKEN_KEY, '');
    void bootstrap(savedUrl, savedToken).then((ok) => {
      if (!ok) {
        setAuthModalOpen(true);
      }
    });
  }, [bootstrap]);

  // Manage live SSE subscription whenever authenticated
  useEffect(() => {
    if (!health || !me) {
      setSseStatus('disconnected');
      setSseError(null);
      return;
    }

    const sse = new AvgrsSseClient({
      baseUrl,
      token,
      onEvent: (evt) => {
        if (evt.type === 'domain' && evt.data.event_type.startsWith('direction.')) {
          void refreshDirections();
        }
        for (const listener of sseListenersRef.current) {
          try {
            listener(evt);
          } catch {
            // Isolate listener errors
          }
        }
      },
      onStateChange: (state, errMsg) => {
        setSseStatus(state);
        setSseError(errMsg ?? null);
      },
    });
    sse.start();
    return () => {
      sse.stop();
    };
  }, [baseUrl, health, me, refreshDirections, token]);

  const selectDirection = useCallback(
    (directionId: string | null, switchToGraph = false) => {
      setSelectedDirectionId(directionId);
      if (switchToGraph) {
        setActiveView('graph');
      }
    },
    [],
  );

  const openNodeInspector = useCallback(
    (nodeId: string, directionId?: string | null) => {
      if (directionId) {
        setSelectedDirectionId(directionId);
      }
      setFocusedNodeId(nodeId);
      setActiveView('graph');
    },
    [],
  );

  const clearFocusedNode = useCallback(() => {
    setFocusedNodeId(null);
  }, []);

  const isSystemAdmin = useMemo(
    () => me?.roles.includes('SYSTEM_ADMIN') ?? false,
    [me],
  );

  const canAdminDirection = useCallback(
    (directionId?: string | null): boolean => {
      if (!me) return false;
      if (me.roles.includes('SYSTEM_ADMIN')) return true;
      if (directionId && me.admin_direction_ids.includes(directionId)) {
        return true;
      }
      return false;
    },
    [me],
  );

  const canAdjudicateDispute = useCallback(
    (directionId?: string | null): boolean => {
      if (!me) return false;
      if (me.roles.includes('SYSTEM_ADMIN')) return true;
      if (me.roles.includes('DISPUTE_ARBITER')) return true;
      if (directionId && me.admin_direction_ids.includes(directionId)) {
        return true;
      }
      return false;
    },
    [me],
  );

  const value = useMemo<ConnectionContextValue>(
    () => ({
      baseUrl,
      token,
      client,
      health,
      me,
      myReputation,
      refreshMyReputation,
      privacyBlindMode,
      setPrivacyBlindMode,
      isConnected: health !== null,
      isAuthenticated: me !== null,
      isConnecting,
      connectionError,
      authModalOpen,
      setAuthModalOpen,
      connect,
      disconnect,
      reconnect,
      sseStatus,
      sseError,
      subscribeSse,
      testClockNow,
      clockVersion,
      refreshClock,
      advanceClock,
      effectiveNow,
      directions,
      refreshDirections,
      activeView,
      setActiveView,
      selectedDirectionId,
      selectDirection,
      focusedNodeId,
      openNodeInspector,
      clearFocusedNode,
      isSystemAdmin,
      canAdminDirection,
      canAdjudicateDispute,
    }),
    [
      activeView,
      advanceClock,
      authModalOpen,
      baseUrl,
      canAdjudicateDispute,
      canAdminDirection,
      clearFocusedNode,
      client,
      clockVersion,
      connect,
      connectionError,
      directions,
      disconnect,
      effectiveNow,
      focusedNodeId,
      health,
      isConnecting,
      isSystemAdmin,
      me,
      myReputation,
      openNodeInspector,
      privacyBlindMode,
      reconnect,
      refreshClock,
      refreshDirections,
      refreshMyReputation,
      selectDirection,
      selectedDirectionId,
      setPrivacyBlindMode,
      sseError,
      sseStatus,
      subscribeSse,
      testClockNow,
      token,
    ],
  );

  return (
    <ConnectionContext.Provider value={value}>
      {children}
    </ConnectionContext.Provider>
  );
}

export function useConnection(): ConnectionContextValue {
  const ctx = useContext(ConnectionContext);
  if (!ctx) {
    throw new Error('useConnection must be used within a ConnectionProvider');
  }
  return ctx;
}
