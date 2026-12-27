export const IS_BETA = import.meta.env.VITE_BETA === 'true';

export function apiBaseUrl(configuredUrl: string): string {
  return IS_BETA ? window.location.origin : configuredUrl.trim().replace(/\/+$/, '');
}

export function isJoinPath(): boolean {
  return window.location.pathname === '/join' || (IS_BETA && window.location.pathname === '/join/');
}

// Run at module load, before React can replay renders or effects.
function captureInvite(): string | null {
  if (!IS_BETA || !isJoinPath()) return null;
  const url = new URL(window.location.href);
  const fragment = new URLSearchParams(url.hash.slice(1));
  const invite = fragment.get('invite') || url.searchParams.get('invite');
  if (fragment.has('invite') || url.searchParams.has('invite')) {
    fragment.delete('invite');
    url.searchParams.delete('invite');
    url.hash = fragment.toString();
    window.history.replaceState(window.history.state, '', url);
  }
  return invite;
}

let betaInvite = captureInvite();
const inviteListeners = new Set<() => void>();

if (IS_BETA) {
  window.addEventListener('hashchange', () => {
    const invite = captureInvite();
    if (!invite) return;
    betaInvite = invite;
    inviteListeners.forEach((listener) => listener());
  });
}

export function subscribeInvite(listener: () => void): () => void {
  inviteListeners.add(listener);
  return () => inviteListeners.delete(listener);
}

export function currentInvite(): string | null {
  return IS_BETA ? betaInvite : new URLSearchParams(window.location.search).get('invite');
}

export function forgetInvite(): void {
  betaInvite = null;
  if (!IS_BETA) window.history.replaceState(null, '', '/join');
  inviteListeners.forEach((listener) => listener());
}

export function inviteLink(baseUrl: string, code: string): string {
  const url = new URL('/join', apiBaseUrl(baseUrl));
  if (IS_BETA) {
    url.hash = new URLSearchParams({ invite: code }).toString();
  } else {
    url.searchParams.set('invite', code);
  }
  return url.href;
}

export async function getAgentBaseUrl(signal: AbortSignal): Promise<string> {
  const response = await fetch('/beta-config.json', {
    cache: 'no-store',
    credentials: 'same-origin',
    mode: 'same-origin',
    redirect: 'error',
    signal,
  });
  if (!response.ok) throw new Error('Agent endpoint configuration is unavailable.');
  const config = await response.json() as { agentBaseUrl?: unknown };
  if (typeof config?.agentBaseUrl !== 'string') throw new Error('Missing agent endpoint.');
  const url = new URL(config.agentBaseUrl);
  const local = ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
  if ((url.protocol !== 'https:' && !(local && url.protocol === 'http:'))
    || url.username || url.password || url.search || url.hash || url.pathname !== '/') {
    throw new Error('Invalid agent endpoint.');
  }
  return url.origin;
}
