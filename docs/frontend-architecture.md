# AgentForge Frontend Architecture

## 1. Overview & Security Model

The AgentForge frontend (`frontend/`) is a React 19 + TypeScript + Vite engineering governance single-page application integrated strictly with AgentForge's existing FastAPI **Backend-for-Frontend (BFF)** and **Keycloak OIDC** architecture.

### Security & Authentication Guarantees
- **HttpOnly Session Boundary:** Authentication uses `GET /api/v1/auth/login?next=...` and `GET /api/v1/auth/callback` (OIDC Authorization Code Flow + PKCE `S256`). Access tokens, refresh tokens, and client secrets never leave the backend and are **never** stored in `localStorage`, `sessionStorage`, `IndexedDB`, or `VITE_*` variables.
- **CSRF + Origin Defense:** Mutating requests (`POST`, `PUT`, `PATCH`, `DELETE`) use `credentials: 'include'`, read the non-HttpOnly `agentforge_csrf` cookie, and transmit `X-CSRF-Token` alongside same-origin `Origin` headers.
- **Same-Origin Proxy:** In local development, Vite serves port `3000` and proxies `/api/*` to `127.0.0.1:8000` (`changeOrigin: false`, `ws: false`). In container deployments, unprivileged Nginx (`deploy/nginx/agentforge.conf`) serves static assets and proxies `/api/*` on a single origin.
- **No Auto-Merge / Human-in-the-Loop:** The UI preserves `AUTO_MERGE_ALLOWED=false`, displays cryptographic SHA-256 patch bindings, enforces separation-of-duties notices, and defaults controlled releases to `dry_run=true`.
- **XSS-Safe Unified Diff Viewer:** Patch diffs retrieved from `/api/v1/approval/requests/{id}/artifact` are parsed as structured lines and rendered exclusively as escaped React text nodes (`DiffViewer.tsx`), never via HTML injection.

---

## 2. Technology Stack

| Layer | Choice | Purpose |
| --- | --- | --- |
| UI Framework | React 19 + TypeScript (`strict: true`) | Component UI and static type safety |
| Bundler & Dev Proxy | Vite 6 (`@tailwindcss/vite`) | Fast HMR, production build, same-origin `/api` proxy |
| Server State | TanStack Query v5 | Cache management, polling, error/retry semantics |
| Routing | React Router v7 | Protected layout routes and URL-addressable entity views |
| Validation | Zod | Client-side schema validation before CSRF-protected writes |
| Styling & Theme | Tailwind CSS v4 + `light-dark()` tokens | Responsive layout and no-FOUC Light/Dark/System themes |
| Unit / Integration Tests | Vitest + React Testing Library + MSW | Component, guard, CSRF, and XSS tests |
| Browser E2E Tests | Playwright (`chromium`) | Full-page workflow, mobile viewport, and keyboard tests |

---

## 3. Application Structure

```text
frontend/
├── index.html                  # Synchronous no-FOUC color-scheme initializer script
├── vite.config.ts              # Same-origin /api proxy (changeOrigin: false, port 3000)
├── vitest.config.ts            # jsdom (http://localhost:3000) + MSW test configuration
├── playwright.config.ts        # Playwright Chromium suite against Vite preview
├── Dockerfile                  # Multi-stage Node 24 -> unprivileged nginx:1.27-alpine
├── src/
│   ├── main.tsx                # QueryClient, ThemeProvider, BrowserRouter, AuthProvider
│   ├── index.css               # Tailwind v4 + light-dark() design tokens + modal/a11y rules
│   ├── types/api.ts            # TypeScript contracts and Zod form schemas
│   ├── lib/
│   │   ├── api/                # Single fetch wrapper (CSRF/timeout/401) + domain clients
│   │   ├── auth/               # BFF session bootstrap, ACL helper, RequireAuth, RequireAdmin
│   │   ├── theme/              # Light/Dark/System state & cross-tab storage synchronization
│   │   └── format.ts           # Timestamp, digest truncation, duration formatters
│   ├── components/
│   │   ├── layout/AppShell.tsx # Skip link, navigation rail, session expiry alert, theme switcher
│   │   └── ui/                 # Native <dialog> ConfirmDialog, DiffViewer, StatusBadge, StateViews
│   └── features/
│       ├── auth/LoginPage.tsx
│       ├── dashboard/DashboardPage.tsx
│       ├── repositories/RepositoriesPage.tsx
│       ├── workflows/          # WorkflowsPage, WorkflowDetailPage
│       ├── approvals/          # ApprovalsListPage, CreateApprovalPage, ApprovalDetailPage
│       ├── executions/ExecutionsPage.tsx
│       ├── settings/SettingsProfilePage.tsx
│       ├── admin/AdminPage.tsx
│       └── errors/ErrorPages.tsx
└── e2e/governance.spec.ts      # Playwright end-to-end verification suite
```

---

## 4. Accessibility & Theme Design

- **Skip Navigation & Landmarks:** `<AppShell />` exposes a keyboard-accessible `#main-content` skip link, single `<header>`, `<nav aria-label="Primary">`, `<main>`, and live announcements (`role="status"` / `role="alert"`).
- **Native `<dialog>` Confirmations:** Destructive actions (workflow cancellation, approval revocation, account disablement) open native top-layer modals via `showModal()` with `overscroll-behavior: contain` and initial focus placed on the safe Cancel action.
- **No-FOUC Theme Switching:** `<head>` synchronously sets `<meta name="color-scheme">` and `.dark` before first paint using `localStorage['agentforge-color-scheme']` (default `system`), synchronized across browser tabs via `storage` events.
