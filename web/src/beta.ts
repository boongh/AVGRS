export const IS_BETA = import.meta.env.VITE_BETA === 'true';

export function apiBaseUrl(configuredUrl: string): string {
  return IS_BETA ? window.location.origin : configuredUrl.trim().replace(/\/+$/, '');
}

// Run at module load, before React can replay renders or effects.
function captureInvite(): string | null {
  if (!IS_BETA || window.location.pathname !== '/join') return null;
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

export function currentInvite(): string | null {
  return IS_BETA ? betaInvite : new URLSearchParams(window.location.search).get('invite');
}

export function forgetInvite(): void {
  betaInvite = null;
  if (!IS_BETA) window.history.replaceState(null, '', '/join');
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
