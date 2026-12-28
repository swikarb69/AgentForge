import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';
import { server } from '@/test/handlers';
import { renderApp } from '@/test/renderWithProviders';

describe('Repositories and Workflows Pages', () => {
  it('filters authorized repositories and surfaces 403 permission failures cleanly', async () => {
    const user = userEvent.setup();
    server.use(
      http.post('/api/v1/repositories/analyze', () =>
        HttpResponse.json({ detail: 'Repository write permission required.' }, { status: 403 }),
      ),
    );

    renderApp(['/repositories']);

    expect(await screen.findByText('acme/core')).toBeInTheDocument();
    expect(screen.getByText('acme/docs')).toBeInTheDocument();

    await user.type(screen.getByPlaceholderText(/filter repositories/i), 'docs');
    expect(screen.queryByText('acme/core')).not.toBeInTheDocument();
    expect(screen.getByText('acme/docs')).toBeInTheDocument();

    await user.type(screen.getByLabelText(/workspace repository path/i), '/workspace/forbidden');
    await user.click(screen.getByRole('button', { name: /run analysis/i }));

    expect(await screen.findByText(/repository write permission required/i)).toBeInTheDocument();
    expect(screen.getByText('HTTP 403')).toBeInTheDocument();
  });

  it('creates a new workflow and cancels via accessible native confirmation dialog', async () => {
    const user = userEvent.setup();
    document.cookie = 'agentforge_csrf=wf-csrf-token; path=/';

    renderApp(['/workflows']);
    expect(await screen.findByText('ISSUE-42')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /new workflow/i }));
    await user.type(screen.getByLabelText(/issue reference/i), 'ISSUE-99');
    await user.click(screen.getByRole('button', { name: /^create workflow$/i }));

    expect(await screen.findByText(/workflow wf-created created/i)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /cancel/i }));
    expect(
      await screen.findByRole('heading', { name: /cancel workflow run/i }),
    ).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /confirm cancellation/i }));
    await waitFor(() => {
      expect(
        screen.queryByRole('heading', { name: /cancel workflow run/i }),
      ).not.toBeInTheDocument();
    });
  });
});
