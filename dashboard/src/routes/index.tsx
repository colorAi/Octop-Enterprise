import { lazy } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { isCompanyDesktop } from "../api/desktopRuntime";
import { useCurrentUser } from "../hooks/useCurrentUser";
import { buildNavSections } from "../layouts/sidebarNav";
import PageLoading from "../components/PageLoading";

const ContactsPage = lazy(() => import("../pages/Contacts"));

// Lazy-loaded pages — Common
const ExpertsPage = lazy(() => import("../pages/Experts"));
const MyExpertsPage = lazy(() => import("../pages/MyExperts"));
const CronJobsPage = lazy(() => import("../pages/Control/CronJobs"));
const ConnectorsPage = lazy(() => import("../pages/Agent/Connectors"));
const SkillPackagesPage = lazy(() => import("../pages/SkillPackages"));
const KnowledgeBasesPage = lazy(() => import("../pages/KnowledgeBases"));
const DevicesPage = lazy(() => import("../pages/Settings/Devices"));
const LocalWorkspacePage = lazy(() => import("../pages/Settings/Workspace"));
const PersonalizationPage = lazy(
  () => import("../pages/Agent/Personalization"),
);
const TokenUsagePage = lazy(() => import("../pages/Control/TokenUsage"));

// Lazy-loaded pages — Settings
const ModelsPage = lazy(() => import("../pages/Settings/Models"));

// Lazy-loaded pages — Admin
const OctopAdminUsersPage = lazy(() => import("../pages/Admin/Users"));
const AdminSecurityPage = lazy(() => import("../pages/Settings/Security"));
const AdvancedSettingsPage = lazy(
  () => import("../pages/Settings/AdvancedSettings"),
);
const AdminStoragePage = lazy(() => import("../pages/Admin/Storage"));
const AdminPluginsPage = lazy(() => import("../pages/Admin/Plugins"));
const AgentConfigPage = lazy(() => import("../pages/Agent/Config"));

// Misc
const NotFoundPage = lazy(() => import("../components/NotFoundPage"));

function DashboardHome() {
  const user = useCurrentUser();
  if (!user) return <PageLoading />;
  if (isCompanyDesktop()) return <Navigate to="/chat" replace />;
  if (user.role === "admin") return <Navigate to="/experts" replace />;
  const available = buildNavSections(user).flatMap((section) => section.items);
  const landing =
    available.find((item) => item.key !== "personalization") ?? available[0];
  return <Navigate to={landing.path} replace />;
}

function RedirectPreserveSearch({ to }: { to: string }) {
  const location = useLocation();
  return <Navigate to={`${to}${location.search}${location.hash}`} replace />;
}

export interface RouteConfig {
  path: string;
  element: React.ReactNode;
  /** When true, the route uses a wrapper component instead of a plain element */
  useWrapper?: boolean;
}

export const pathToKey: Record<string, string> = {
  "/chat": "chat",
  "/settings/workspace": "local-workspace",
  "/messages": "contacts",
  "/contacts": "contacts",
  "/admin/departments": "admin-users",
  // Common
  "/experts": "experts",
  "/my-experts": "experts",
  "/tasks": "tasks",
  "/connectors": "connectors",
  "/skill-packages": "skill-packages",
  "/knowledge-bases": "knowledge-bases",
  "/personalization": "personalization",
  "/personalization/skills": "personalization",
  "/personalization/tools": "personalization",
  "/personalization/plugins": "personalization",
  "/personalization/subagents": "personalization",
  "/personalization/memory": "personalization",
  "/skills": "personalization",
  "/token-usage": "token-usage",
  "/agent-config": "agent-config",
  // Control
  "/workbench": "workbench",
  "/workbench/browser": "workbench",
  "/remote-browser": "workbench",
  "/subagents": "personalization",
  "/memory": "personalization",
  // Admin
  "/admin/models": "models",
  // Admin
  "/admin/users": "admin-users",
  "/admin/backend": "admin-storage",
  "/admin/plugins": "admin-plugins",
  "/admin/advanced": "admin-advanced",
  "/admin/security": "admin-security",
};

/**
 * Pages that should fill the entire content area without padding/scroll wrapper.
 */
export const FULLSCREEN_PATHS = new Set([
  "/messages",
  "/contacts",
  "/workbench",
  "/workbench/browser",
  "/chat",
]);

/**
 * Pages that provide their own compact mobile header.
 */
export const SELF_HEADER_PATHS = new Set<string>([]);

/** Mobile-only fullscreen pages (custom header + no content padding). */
export const MOBILE_FULLSCREEN_PATHS = new Set<string>([]);

export function isWorkbenchPath(pathname: string): boolean {
  return pathname === "/workbench" || pathname === "/workbench/browser";
}

export function isPersonalizationPath(pathname: string): boolean {
  return (
    pathname === "/personalization" || pathname.startsWith("/personalization/")
  );
}

export function resolveSelectedKey(pathname: string): string {
  if (pathToKey[pathname]) return pathToKey[pathname];
  if (pathname.startsWith("/messages/") || pathname.startsWith("/contacts/"))
    return "contacts";
  if (pathname.startsWith("/chat/")) return "chat";
  if (isWorkbenchPath(pathname)) return "workbench";
  if (pathname.startsWith("/personalization/")) return "personalization";
  return "";
}

export const routeConfigs: RouteConfig[] = [
  { path: "/settings/workspace", element: <LocalWorkspacePage /> },
  { path: "/devices", element: <DevicesPage /> },
  { path: "/messages", element: <ContactsPage /> },
  { path: "/messages/:conversationId", element: <ContactsPage /> },
  { path: "/contacts", element: <ContactsPage /> },
  { path: "/contacts/:personId", element: <ContactsPage /> },
  {
    path: "/admin/departments",
    element: <Navigate to="/admin/users?tab=departments" replace />,
  },
  // Chat (handled via ChatWithKey wrapper in MainLayout)
  { path: "/chat", element: null, useWrapper: true },
  { path: "/chat/:agentId", element: null, useWrapper: true },
  { path: "/chat/:agentId/:threadId", element: null, useWrapper: true },

  // Common
  { path: "/experts", element: <ExpertsPage /> },
  { path: "/my-experts", element: <MyExpertsPage /> },
  { path: "/tasks", element: <CronJobsPage /> },
  { path: "/connectors", element: <ConnectorsPage /> },
  { path: "/skill-packages", element: <SkillPackagesPage /> },
  { path: "/knowledge-bases", element: <KnowledgeBasesPage /> },
  { path: "/personalization/*", element: <PersonalizationPage /> },
  {
    path: "/skills",
    element: <RedirectPreserveSearch to="/personalization/skills" />,
  },
  { path: "/token-usage", element: <TokenUsagePage /> },

  // Control (RequirePermission via pathPermissionKeys in MainLayout)
  // Browser workbench is keep-alive mounted in MainLayout.
  { path: "/workbench", element: null },
  { path: "/workbench/browser", element: null },
  {
    path: "/remote-browser",
    element: <RedirectPreserveSearch to="/workbench/browser" />,
  },
  {
    path: "/subagents",
    element: <RedirectPreserveSearch to="/personalization/subagents" />,
  },
  {
    path: "/memory",
    element: <RedirectPreserveSearch to="/personalization/memory" />,
  },
  { path: "/workspace", element: <Navigate to="/experts" replace /> },

  // Settings
  { path: "/admin/models", element: <ModelsPage /> },

  // Admin (RequirePermission wrapper applied in MainLayout)
  { path: "/admin/users", element: <OctopAdminUsersPage /> },
  {
    path: "/admin/sso",
    element: <Navigate to="/admin/users?tab=oidc" replace />,
  },
  {
    path: "/admin/shared-models",
    element: <Navigate to="/admin/models" replace />,
  },
  { path: "/models", element: <Navigate to="/admin/models" replace /> },
  { path: "/admin/backend", element: <AdminStoragePage /> },
  {
    path: "/admin/audit",
    element: <Navigate to="/admin/security?tab=audit" replace />,
  },
  { path: "/admin/agents", element: <Navigate to="/admin/users" replace /> },
  { path: "/admin/plugins", element: <AdminPluginsPage /> },
  { path: "/admin/advanced", element: <AdvancedSettingsPage /> },
  { path: "/admin/security", element: <AdminSecurityPage /> },
  {
    path: "/admin/voice",
    element: <Navigate to="/admin/models?tab=voice" replace />,
  },

  // Legacy redirects — keeps old bookmarks working
  { path: "/admin/storage", element: <Navigate to="/admin/backend" replace /> },
  {
    path: "/advanced-settings",
    element: <Navigate to="/admin/advanced" replace />,
  },
  { path: "/environments", element: <Navigate to="/admin/advanced" replace /> },
  { path: "/agent-config", element: <AgentConfigPage /> },
  {
    path: "/plugins",
    element: <Navigate to="/admin/plugins" replace />,
  },
  { path: "/sessions", element: <Navigate to="/chat" replace /> },
  { path: "/cron-jobs", element: <Navigate to="/tasks" replace /> },

  // Misc
  { path: "/", element: <DashboardHome /> },
  { path: "*", element: <NotFoundPage /> },
];
