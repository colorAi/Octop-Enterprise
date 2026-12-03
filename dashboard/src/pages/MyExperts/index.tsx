import { useState } from "react";
import { Alert, Button, List, Tag } from "antd";
import { useTranslation } from "react-i18next";
import { preferencesApi } from "../../api/modules/preferences";
import { availableChatExperts, useAgent } from "../../context/AgentContext";
import PageShell from "../../layouts/PageShell";
import { apiErrorMessage } from "../../utils/apiError";
import ExpertAgentAvatar from "../Chat/components/ExpertAgentAvatar";

export default function MyExpertsPage() {
  const { t } = useTranslation();
  const { agents, refresh, error, loading } = useAgent();
  const [saving, setSaving] = useState<string | null>(null);
  const [saveError, setSaveError] = useState("");
  const experts = availableChatExperts(agents);

  const save = async (id: string, clear: boolean) => {
    setSaving(id);
    setSaveError("");
    try {
      await preferencesApi.setDefaultExpert(clear ? null : id);
      await refresh({ silent: true, force: true });
    } catch (cause) {
      setSaveError(apiErrorMessage(cause, t("common.saveFailed"), t));
    } finally {
      setSaving(null);
    }
  };

  return (
    <PageShell
      title={t("experts.myExperts")}
      subtitle={t("experts.defaultForNewChats")}
    >
      {(error || saveError) && (
        <Alert
          type="error"
          showIcon
          message={saveError || error}
          action={
            error && (
              <Button size="small" onClick={() => void refresh()}>
                {t("common.retry")}
              </Button>
            )
          }
        />
      )}
      <List
        loading={loading}
        dataSource={experts}
        rowKey="agent_id"
        locale={{ emptyText: t("experts.noAvailableExperts") }}
        renderItem={(expert) => (
          <List.Item
            actions={[
              <Button
                key="default"
                size="small"
                disabled={Boolean(error) || saving !== null}
                loading={saving === expert.agent_id}
                onClick={() =>
                  void save(expert.agent_id, Boolean(expert.is_default))
                }
              >
                {t(
                  expert.is_default
                    ? "experts.clearDefault"
                    : "experts.setDefault",
                )}
              </Button>,
            ]}
          >
            <List.Item.Meta
              avatar={
                <ExpertAgentAvatar
                  iconName={expert.icon_name}
                  iconUrl={expert.icon_url}
                  color={expert.color}
                />
              }
              title={
                <>
                  {expert.name}{" "}
                  {expert.is_default && (
                    <Tag color="blue">{t("experts.defaultExpert")}</Tag>
                  )}
                </>
              }
              description={expert.description}
            />
          </List.Item>
        )}
      />
    </PageShell>
  );
}
