import { useCallback, useMemo, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Empty } from "antd";
import { Bot, Notebook, Puzzle, Sparkles, Wrench } from "lucide-react";
import PageShell, { pageShellStyles } from "../../../layouts/PageShell";
import { useAgent } from "../../../context/AgentContext";
import { useIsMobile } from "../../../hooks/useIsMobile";
import { usePathTabs } from "../../../hooks/usePathTabs";
import { useCurrentUser } from "../../../hooks/useCurrentUser";
import { userCan } from "../../../utils/permissions";
import { isTeamAgent } from "../../../utils/teamAgent";
import SkillsTabs from "../Skills/components/SkillsTabs";
import ToolsTabs from "../Tools/ToolsTabs";
import SubagentManager from "../../Experts/components/SubagentManager";
import AgentPluginsPanel from "./components/AgentPluginsPanel";
import MemoryPanel from "../Memory/MemoryPanel";
import styles from "./index.module.less";

export type PersonalizationTab =
  | "skills"
  | "subagents"
  | "tools"
  | "plugins"
  | "memory";

const PERSONALIZATION_TABS = [
  "skills",
  "subagents",
  "tools",
  "plugins",
  "memory",
] as const satisfies readonly PersonalizationTab[];

const MANAGER_TABS = new Set<PersonalizationTab>([
  "skills",
  "subagents",
  "tools",
  "plugins",
]);

const TAB_ICONS = {
  skills: Sparkles,
  subagents: Bot,
  tools: Wrench,
  plugins: Puzzle,
  memory: Notebook,
} as const;

export default function PersonalizationPage() {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const user = useCurrentUser();
  const { activeAgentId, agents } = useAgent();
  const activeAgent = agents.find((a) => a.agent_id === activeAgentId);
  const canManagePersonalization =
    user?.role === "admin" || userCan(user, "experts");
  const isAllowed = useCallback(
    (tab: PersonalizationTab) => {
      if (MANAGER_TABS.has(tab)) return canManagePersonalization;
      return true;
    },
    [canManagePersonalization],
  );

  const { activeTab, handleTabChange, isMounted } = usePathTabs({
    basePath: "/personalization",
    tabs: PERSONALIZATION_TABS,
    storageKey: "octop:personalization:tab",
    defaultTab: canManagePersonalization ? "skills" : "memory",
    isAllowed,
  });

  const pathTabs = useMemo(
    () => ({
      value: activeTab,
      onChange: handleTabChange,
      options: PERSONALIZATION_TABS.filter((value) => isAllowed(value)).map(
        (value) => {
          const Icon = TAB_ICONS[value];
          return {
            value,
            label: t(`personalization.tabs.${value}`),
            icon: <Icon size={14} strokeWidth={2} />,
          };
        },
      ),
    }),
    [activeTab, handleTabChange, isAllowed, t],
  );

  const pageTitle = `${t("personalization.title")} / ${t(
    `personalization.tabs.${activeTab}`,
  )}`;
  const expertOnlyBlocked = isTeamAgent(activeAgent);
  const teamNeedsExpert = t("agentSelector.teamNeedsExpert", {
    name: activeAgent?.name ?? "",
    defaultValue: "当前是团队「{{name}}」，此页请选择专家",
  });
  const expertOnly = (node: ReactNode) =>
    expertOnlyBlocked ? (
      <Empty style={{ marginTop: 24 }} description={teamNeedsExpert} />
    ) : (
      node
    );

  return (
    <PageShell
      title={pageTitle}
      subtitle={t("personalization.description")}
      agentScoped
      fill={!isMobile}
      pathTabs={pathTabs}
    >
      <div className={styles.panels}>
        {isMounted("skills") && (
          <div
            className={styles.panel}
            style={{ display: activeTab === "skills" ? "flex" : "none" }}
            aria-hidden={activeTab !== "skills"}
          >
            {expertOnly(
              <div className={pageShellStyles.fillChild}>
                <SkillsTabs agentId={activeAgentId} />
              </div>,
            )}
          </div>
        )}

        {isMounted("tools") && (
          <div
            className={styles.panel}
            style={{ display: activeTab === "tools" ? "flex" : "none" }}
            aria-hidden={activeTab !== "tools"}
          >
            {expertOnly(
              <div className={pageShellStyles.fillChild}>
                <ToolsTabs agentId={activeAgentId} />
              </div>,
            )}
          </div>
        )}

        {isMounted("plugins") && (
          <div
            className={styles.panel}
            style={{ display: activeTab === "plugins" ? "flex" : "none" }}
            aria-hidden={activeTab !== "plugins"}
          >
            {expertOnly(
              <div className={pageShellStyles.fillChild}>
                <AgentPluginsPanel agentId={activeAgentId} />
              </div>,
            )}
          </div>
        )}

        {isMounted("subagents") && (
          <div
            className={styles.panel}
            style={{ display: activeTab === "subagents" ? "flex" : "none" }}
            aria-hidden={activeTab !== "subagents"}
          >
            {!activeAgentId || expertOnlyBlocked ? (
              <Empty
                style={{ marginTop: isMobile ? 48 : 24 }}
                description={
                  expertOnlyBlocked ? teamNeedsExpert : t("subagents.pickAgent")
                }
              />
            ) : (
              <SubagentManager
                key={activeAgentId}
                agentId={activeAgentId}
                agentState={activeAgent?.state ?? "stopped"}
                fillHeight={isMobile}
              />
            )}
          </div>
        )}

        {isMounted("memory") && (
          <div
            className={styles.panel}
            style={{ display: activeTab === "memory" ? "flex" : "none" }}
            aria-hidden={activeTab !== "memory"}
          >
            {isMobile ? (
              <MemoryPanel agentId={activeAgentId} fill={false} />
            ) : (
              <div className={pageShellStyles.fillChild}>
                <MemoryPanel agentId={activeAgentId} fill />
              </div>
            )}
          </div>
        )}
      </div>
    </PageShell>
  );
}
