import { useEffect, useState } from 'react';
import { Moon, Sun } from 'lucide-react';

type ColorScheme = 'light' | 'dark';
type StoredScheme = ColorScheme | null;

const STORAGE_KEY = 'color-scheme';
const DARK_QUERY = '(prefers-color-scheme: dark)';

function readStoredScheme(): StoredScheme {
  try {
    const val = window.localStorage.getItem(STORAGE_KEY);
    return val === 'light' || val === 'dark' ? val : null;
  } catch {
    return null;
  }
}

function writeStoredScheme(scheme: StoredScheme): void {
  try {
    if (scheme === null) {
      window.localStorage.removeItem(STORAGE_KEY);
    } else {
      window.localStorage.setItem(STORAGE_KEY, scheme);
    }
  } catch {
    // Persistence is optional when storage is blocked.
  }
}

function applyMetaScheme(scheme: StoredScheme): void {
  const meta = document.querySelector<HTMLMetaElement>('meta[name="color-scheme"]');
  if (meta) {
    meta.content = scheme ?? 'light dark';
  }
}

function getSystemScheme(): ColorScheme {
  return window.matchMedia(DARK_QUERY).matches ? 'dark' : 'light';
}

export function ThemeToggle() {
  const [stored, setStored] = useState<StoredScheme>(() => readStoredScheme());
  const [systemScheme, setSystemScheme] = useState<ColorScheme>(() => getSystemScheme());

  useEffect(() => {
    applyMetaScheme(stored);
  }, [stored]);

  useEffect(() => {
    const mql = window.matchMedia(DARK_QUERY);
    const onMediaChange = (event: MediaQueryListEvent) => {
      // Only update our view of the OS preference; never clear an explicit override.
      setSystemScheme(event.matches ? 'dark' : 'light');
    };
    const onStorage = (event: StorageEvent) => {
      if (event.key === STORAGE_KEY || event.key === null) {
        const next =
          event.newValue === 'light' || event.newValue === 'dark'
            ? event.newValue
            : null;
        setStored(next);
        applyMetaScheme(next);
      }
    };

    mql.addEventListener('change', onMediaChange);
    window.addEventListener('storage', onStorage);
    return () => {
      mql.removeEventListener('change', onMediaChange);
      window.removeEventListener('storage', onStorage);
    };
  }, []);

  const rendered: ColorScheme = stored ?? systemScheme;
  const target: ColorScheme = rendered === 'dark' ? 'light' : 'dark';
  const actionLabel =
    target === 'dark' ? 'Switch to dark mode' : 'Switch to light mode';

  const handleToggle = () => {
    const currentSystem = getSystemScheme();
    const nextStored: StoredScheme = target === currentSystem ? null : target;
    writeStoredScheme(nextStored);
    applyMetaScheme(nextStored);
    setStored(nextStored);
  };

  return (
    <button
      type="button"
      className="btn btn-sm theme-toggle"
      onClick={handleToggle}
      title={actionLabel}
    >
      <span className="theme-opt-dark">
        <Moon size={15} strokeWidth={1.5} aria-hidden="true" />
        <span className="sr-only">Switch to dark mode</span>
      </span>
      <span className="theme-opt-light">
        <Sun size={15} strokeWidth={1.5} aria-hidden="true" />
        <span className="sr-only">Switch to light mode</span>
      </span>
    </button>
  );
}
