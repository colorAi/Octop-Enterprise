import { useState } from "react";
import { Puzzle, Wrench } from "lucide-react";
import TabBar, { type TabBarItem } from "../../../components/TabLabel/TabBar";
import ToolsPanel from "./ToolsPanel";
import styles from "./ToolsTabs.module.less";

type ToolsTab = "builtin" | "plugin";

const TOOL_TABS: TabBarItem<ToolsTab>[] = [
  { key: "builtin", labelKey: "toolSettings.tabs.builtin", icon: Wrench },
  { key: "plugin", labelKey: "toolSettings.tabs.plugin", icon: Puzzle },
];

interface ToolsTabsProps {
  agentId: string | null;
}

export default function ToolsTabs({ agentId }: ToolsTabsProps) {
  const [activeTab, setActiveTab] = useState<ToolsTab>("builtin");

  return (
    <div className={styles.toolsTabs}>
      <TabBar tabs={TOOL_TABS} activeKey={activeTab} onChange={setActiveTab} />

      <div className={styles.toolsTabsContent}>
        <ToolsPanel agentId={agentId} source={activeTab} />
      </div>
    </div>
  );
}
