import { Navigate, Outlet, Route, Routes } from 'react-router-dom';
import { AppShell } from '@/components/layout/AppShell';
import { AdminPage } from '@/features/admin/AdminPage';
import { ApprovalDetailPage } from '@/features/approvals/ApprovalDetailPage';
import { ApprovalsListPage } from '@/features/approvals/ApprovalsListPage';
import { CreateApprovalPage } from '@/features/approvals/CreateApprovalPage';
import { LoginPage } from '@/features/auth/LoginPage';
import { DashboardPage } from '@/features/dashboard/DashboardPage';
import { ForbiddenPage, NotFoundPage } from '@/features/errors/ErrorPages';
import { ExecutionsPage } from '@/features/executions/ExecutionsPage';
import { RepositoriesPage } from '@/features/repositories/RepositoriesPage';
import { SettingsProfilePage } from '@/features/settings/SettingsProfilePage';
import { WorkflowDetailPage } from '@/features/workflows/WorkflowDetailPage';
import { WorkflowsPage } from '@/features/workflows/WorkflowsPage';
import { RequireAdmin, RequireAuth } from '@/lib/auth/guards';

function AuthenticatedLayout() {
  return (
    <RequireAuth>
      <AppShell>
        <Outlet />
      </AppShell>
    </RequireAuth>
  );
}

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route element={<AuthenticatedLayout />}>
        <Route path="/" element={<Navigate to="/dashboard" replace />} />
        <Route path="/dashboard" element={<DashboardPage />} />
        <Route path="/repositories" element={<RepositoriesPage />} />
        <Route path="/workflows" element={<WorkflowsPage />} />
        <Route path="/workflows/:workflowId" element={<WorkflowDetailPage />} />
        <Route path="/approvals" element={<ApprovalsListPage />} />
        <Route path="/approvals/new" element={<CreateApprovalPage />} />
        <Route path="/approvals/:approvalId" element={<ApprovalDetailPage />} />
        <Route path="/executions" element={<ExecutionsPage />} />
        <Route path="/settings" element={<SettingsProfilePage />} />
        <Route
          path="/admin"
          element={
            <RequireAdmin>
              <AdminPage />
            </RequireAdmin>
          }
        />
        <Route path="/forbidden" element={<ForbiddenPage />} />
        <Route path="*" element={<NotFoundPage />} />
      </Route>
    </Routes>
  );
}
