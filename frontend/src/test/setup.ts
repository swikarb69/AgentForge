import '@testing-library/jest-dom/vitest';
import { cleanup } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, vi } from 'vitest';
import { server } from './handlers';

if (typeof HTMLDialogElement !== 'undefined') {
  HTMLDialogElement.prototype.showModal = function showModal() {
    this.setAttribute('open', '');
    Object.defineProperty(this, 'open', { value: true, configurable: true });
  };
  HTMLDialogElement.prototype.close = function close() {
    this.removeAttribute('open');
    Object.defineProperty(this, 'open', { value: false, configurable: true });
  };
}

if (typeof window !== 'undefined' && !window.matchMedia) {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
}

let wrappedFetchInstalled = false;

beforeAll(() => {
  server.listen({ onUnhandledRequest: 'error' });
  if (!wrappedFetchInstalled && typeof globalThis.fetch === 'function') {
    wrappedFetchInstalled = true;
    const mswFetch = globalThis.fetch.bind(globalThis);
    globalThis.fetch = (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      if (init?.signal) {
        if (init.signal.aborted) {
          return Promise.reject(new DOMException('The operation was aborted.', 'AbortError'));
        }
        try {
          new Request('http://localhost:3000/', { signal: init.signal });
        } catch {
          const { signal: _crossRealmSignal, ...safeInit } = init;
          return mswFetch(input, safeInit);
        }
      }
      return mswFetch(input, init);
    };
  }
});

afterEach(() => {
  cleanup();
  server.resetHandlers();
  document.cookie = 'agentforge_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/';
  localStorage.clear();
  sessionStorage.clear();
});

afterAll(() => {
  server.close();
});
