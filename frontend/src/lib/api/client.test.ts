import { http, HttpResponse } from 'msw';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { sanitizeNextPath } from '@/lib/api/auth';
import { ApiError, apiRequest, setSessionExpiredListener } from '@/lib/api/client';
import { server } from '@/test/handlers';

describe('API client security & CSRF behavior', () => {
  afterEach(() => {
    setSessionExpiredListener(null);
  });

  it('attaches X-CSRF-Token only on mutating requests and sends credentials include', async () => {
    document.cookie = 'agentforge_csrf=csrf-abc-123; path=/';
    let capturedGetCsrf: string | null = 'unset';
    let capturedPostCsrf: string | null = null;
    let capturedCreds: RequestCredentials | undefined;

    const originalFetch = globalThis.fetch;
    const spyFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      capturedCreds = init?.credentials;
      return originalFetch(input, init);
    });
    vi.stubGlobal('fetch', spyFetch);

    server.use(
      http.get('/api/v1/test-get', ({ request }) => {
        capturedGetCsrf = request.headers.get('X-CSRF-Token');
        return HttpResponse.json({ ok: true });
      }),
      http.post('/api/v1/test-post', ({ request }) => {
        capturedPostCsrf = request.headers.get('X-CSRF-Token');
        return HttpResponse.json({ created: true });
      }),
    );

    try {
      await apiRequest('/api/v1/test-get');
      expect(capturedGetCsrf).toBeNull();
      expect(capturedCreds).toBe('include');

      await apiRequest('/api/v1/test-post', { method: 'POST', body: { a: 1 } });
      expect(capturedPostCsrf).toBe('csrf-abc-123');
      expect(capturedCreds).toBe('include');
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('notifies sessionExpiredListener on 401 unless skipSessionExpiryCallback is true', async () => {
    const expiredSpy = vi.fn();
    setSessionExpiredListener(expiredSpy);

    server.use(
      http.get('/api/v1/protected-resource', () =>
        HttpResponse.json({ detail: 'Session expired' }, { status: 401 }),
      ),
    );

    await expect(
      apiRequest('/api/v1/protected-resource', { skipSessionExpiryCallback: true }),
    ).rejects.toMatchObject({ status: 401 });
    expect(expiredSpy).not.toHaveBeenCalled();

    await expect(apiRequest('/api/v1/protected-resource')).rejects.toBeInstanceOf(ApiError);
    expect(expiredSpy).toHaveBeenCalledTimes(1);
  });

  it('sanitizes next redirect paths against open redirects', () => {
    expect(sanitizeNextPath('/approvals/apr-1')).toBe('/approvals/apr-1');
    expect(sanitizeNextPath('//evil.example/steal')).toBe('/dashboard');
    expect(sanitizeNextPath('/\\evil.example')).toBe('/dashboard');
    expect(sanitizeNextPath('https://evil.example')).toBe('/dashboard');
    expect(sanitizeNextPath('')).toBe('/dashboard');
  });
});
