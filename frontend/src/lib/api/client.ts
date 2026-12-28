export const CSRF_COOKIE_NAME = 'agentforge_csrf';

export interface ApiErrorOptions {
  status: number;
  detail: string;
  code?: string;
  isNetworkError?: boolean;
  isTimeout?: boolean;
}

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly code?: string;
  readonly isNetworkError: boolean;
  readonly isTimeout: boolean;

  constructor(options: ApiErrorOptions) {
    super(options.detail);
    this.name = 'ApiError';
    this.status = options.status;
    this.detail = options.detail;
    this.code = options.code;
    this.isNetworkError = Boolean(options.isNetworkError);
    this.isTimeout = Boolean(options.isTimeout);
  }

  get isUnauthorized(): boolean {
    return this.status === 401;
  }

  get isForbidden(): boolean {
    return this.status === 403;
  }

  get isNotFound(): boolean {
    return this.status === 404;
  }

  get isConflict(): boolean {
    return this.status === 409;
  }

  get isValidation(): boolean {
    return this.status === 422 || this.status === 400;
  }
}

export function getCookieValue(name: string): string | null {
  if (typeof document === 'undefined') {
    return null;
  }
  const cookies = document.cookie ? document.cookie.split(';') : [];
  const prefix = `${name}=`;
  for (const part of cookies) {
    const trimmed = part.trim();
    if (trimmed.startsWith(prefix)) {
      return decodeURIComponent(trimmed.slice(prefix.length));
    }
  }
  return null;
}

type SessionExpiredListener = () => void;
let sessionExpiredListener: SessionExpiredListener | null = null;

export function setSessionExpiredListener(listener: SessionExpiredListener | null): void {
  sessionExpiredListener = listener;
}

export interface ApiRequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  body?: unknown;
  query?: Record<string, string | number | boolean | undefined | null>;
  headers?: Record<string, string>;
  timeoutMs?: number;
  signal?: AbortSignal;
  skipSessionExpiryCallback?: boolean;
}

function buildUrl(
  path: string,
  query?: Record<string, string | number | boolean | undefined | null>,
): string {
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  let target = normalizedPath;
  if (query) {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined && value !== null && value !== '') {
        params.set(key, String(value));
      }
    }
    const qs = params.toString();
    if (qs) {
      target = `${normalizedPath}?${qs}`;
    }
  }
  if (
    typeof window !== 'undefined' &&
    window.location?.origin &&
    window.location.origin !== 'null'
  ) {
    return `${window.location.origin}${target}`;
  }
  return target;
}

function extractErrorDetail(payload: unknown, fallbackStatus: number): string {
  if (typeof payload === 'string' && payload.trim()) {
    return payload.trim();
  }
  if (payload && typeof payload === 'object') {
    const record = payload as Record<string, unknown>;
    if (typeof record.detail === 'string' && record.detail.trim()) {
      return record.detail.trim();
    }
    if (Array.isArray(record.detail)) {
      const messages = record.detail
        .map((item) => {
          if (item && typeof item === 'object') {
            const itemRec = item as Record<string, unknown>;
            const msg = typeof itemRec.msg === 'string' ? itemRec.msg : '';
            const loc = Array.isArray(itemRec.loc) ? itemRec.loc.join('.') : '';
            return loc && msg ? `${loc}: ${msg}` : msg;
          }
          return '';
        })
        .filter(Boolean);
      if (messages.length > 0) {
        return messages.join('; ');
      }
    }
    if (typeof record.message === 'string' && record.message.trim()) {
      return record.message.trim();
    }
  }
  return `Request failed with HTTP status ${fallbackStatus}.`;
}

export async function apiRequest<T>(path: string, options: ApiRequestOptions = {}): Promise<T> {
  const method = options.method ?? 'GET';
  const url = buildUrl(path, options.query);
  const timeoutMs = options.timeoutMs ?? 20_000;

  const headers: Record<string, string> = {
    Accept: 'application/json',
    ...options.headers,
  };

  let requestBody: BodyInit | undefined;
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    requestBody = JSON.stringify(options.body);
  }

  const isMutating = method !== 'GET';
  if (isMutating) {
    const csrfToken = getCookieValue(CSRF_COOKIE_NAME);
    if (csrfToken) {
      headers['X-CSRF-Token'] = csrfToken;
    }
  }

  const controller = new AbortController();
  const timeoutId = setTimeout(() => {
    controller.abort();
  }, timeoutMs);

  const onExternalAbort = () => controller.abort();
  if (options.signal) {
    if (options.signal.aborted) {
      clearTimeout(timeoutId);
      throw new ApiError({ status: 0, detail: 'Request was cancelled.', isNetworkError: true });
    }
    options.signal.addEventListener('abort', onExternalAbort, { once: true });
  }

  try {
    const response = await fetch(url, {
      method,
      headers,
      body: requestBody,
      credentials: 'include',
      signal: controller.signal,
    });

    if (response.status === 204) {
      return undefined as T;
    }

    const contentType = response.headers.get('content-type') ?? '';
    let parsedPayload: unknown = null;
    if (contentType.includes('application/json')) {
      parsedPayload = await response.json().catch(() => null);
    } else {
      const text = await response.text().catch(() => '');
      parsedPayload = text || null;
    }

    if (!response.ok) {
      const detail = extractErrorDetail(parsedPayload, response.status);
      if (response.status === 401 && !options.skipSessionExpiryCallback) {
        sessionExpiredListener?.();
      }
      throw new ApiError({
        status: response.status,
        detail,
      });
    }

    return parsedPayload as T;
  } catch (err) {
    if (err instanceof ApiError) {
      throw err;
    }
    if (err instanceof DOMException && err.name === 'AbortError') {
      const isTimeout = !options.signal?.aborted;
      throw new ApiError({
        status: 0,
        detail: isTimeout ? 'The request timed out. Please try again.' : 'Request was cancelled.',
        isNetworkError: true,
        isTimeout,
      });
    }
    throw new ApiError({
      status: 0,
      detail: 'Network error communicating with AgentForge backend.',
      isNetworkError: true,
    });
  } finally {
    clearTimeout(timeoutId);
    if (options.signal) {
      options.signal.removeEventListener('abort', onExternalAbort);
    }
  }
}
