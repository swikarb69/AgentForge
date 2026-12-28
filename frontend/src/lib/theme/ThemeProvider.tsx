import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import type { ThemePreference } from '@/types/api';

const STORAGE_KEY = 'agentforge-color-scheme';

interface ThemeContextValue {
  preference: ThemePreference;
  resolvedTheme: 'light' | 'dark';
  setPreference: (next: ThemePreference) => void;
  cycleTheme: () => void;
}

const ThemeContext = createContext<ThemeContextValue | null>(null);

function preferenceToMetaContent(pref: ThemePreference): 'light' | 'dark' | 'light dark' {
  if (pref === 'light') return 'light';
  if (pref === 'dark') return 'dark';
  return 'light dark';
}

function metaContentToPreference(value: string | null): ThemePreference {
  if (value === 'light') return 'light';
  if (value === 'dark') return 'dark';
  return 'system';
}

function readStoredPreference(): ThemePreference {
  try {
    return metaContentToPreference(localStorage.getItem(STORAGE_KEY));
  } catch {
    return 'system';
  }
}

function resolveEffectiveTheme(pref: ThemePreference): 'light' | 'dark' {
  if (pref === 'light') return 'light';
  if (pref === 'dark') return 'dark';
  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  }
  return 'light';
}

function applyThemeToDocument(pref: ThemePreference): 'light' | 'dark' {
  const metaContent = preferenceToMetaContent(pref);
  const resolved = resolveEffectiveTheme(pref);
  if (typeof document !== 'undefined') {
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) {
      meta.setAttribute('content', metaContent);
    }
    document.documentElement.classList.toggle('dark', resolved === 'dark');
    document.documentElement.dataset.theme = metaContent;
  }
  return resolved;
}

export function ThemeProvider({ children }: { children: ReactNode }) {
  const [preference, setPreferenceState] = useState<ThemePreference>(() => readStoredPreference());
  const [resolvedTheme, setResolvedTheme] = useState<'light' | 'dark'>(() =>
    resolveEffectiveTheme(readStoredPreference()),
  );

  const setPreference = useCallback((next: ThemePreference) => {
    const metaContent = preferenceToMetaContent(next);
    try {
      if (next === 'system') {
        localStorage.removeItem(STORAGE_KEY);
      } else {
        localStorage.setItem(STORAGE_KEY, metaContent);
      }
    } catch {
      // Ignore storage quota or disabled storage errors; in-memory theme still updates.
    }
    setPreferenceState(next);
    setResolvedTheme(applyThemeToDocument(next));
  }, []);

  const cycleTheme = useCallback(() => {
    setPreference(preference === 'system' ? 'dark' : preference === 'dark' ? 'light' : 'system');
  }, [preference, setPreference]);

  useEffect(() => {
    setResolvedTheme(applyThemeToDocument(preference));
  }, [preference]);

  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return;
    }
    const mq = window.matchMedia('(prefers-color-scheme: dark)');
    const handleMediaChange = () => {
      if (preference === 'system') {
        setResolvedTheme(applyThemeToDocument('system'));
      }
    };
    mq.addEventListener('change', handleMediaChange);
    return () => mq.removeEventListener('change', handleMediaChange);
  }, [preference]);

  useEffect(() => {
    if (typeof window === 'undefined') {
      return;
    }
    const handleStorage = (event: StorageEvent) => {
      if (event.key === STORAGE_KEY) {
        const nextPref = metaContentToPreference(event.newValue);
        setPreferenceState(nextPref);
        setResolvedTheme(applyThemeToDocument(nextPref));
      }
    };
    window.addEventListener('storage', handleStorage);
    return () => window.removeEventListener('storage', handleStorage);
  }, []);

  const value = useMemo<ThemeContextValue>(
    () => ({ preference, resolvedTheme, setPreference, cycleTheme }),
    [preference, resolvedTheme, setPreference, cycleTheme],
  );

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
}

export function useTheme(): ThemeContextValue {
  const ctx = useContext(ThemeContext);
  if (!ctx) {
    throw new Error('useTheme must be used within a ThemeProvider.');
  }
  return ctx;
}
