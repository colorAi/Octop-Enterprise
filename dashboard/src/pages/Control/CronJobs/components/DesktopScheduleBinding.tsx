import { useEffect, useState } from "react";
import { Alert, Button, Select, Space, Typography } from "antd";
import { useTranslation } from "react-i18next";
import type { CronJobSpecOutput } from "../../../../api/types";
import type { DesktopProjectState } from "../../../../api/desktopProjects";
import { isCompanyDesktop } from "../../../../api/desktopRuntime";
import { extractPromptFromJob } from "../cronDisplay";

export default function DesktopScheduleBinding({
  job,
  onBound,
}: {
  job: CronJobSpecOutput;
  onBound: () => void;
}) {
  const { t } = useTranslation();
  const bridge = isCompanyDesktop() ? window.__octopRuntime : undefined;
  const [catalog, setCatalog] = useState<DesktopProjectState>();
  const [project, setProject] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const meta = job.meta || {};
  useEffect(() => {
    let active = true;
    if (!meta.desktop_project_id) setSaved(false);
    setError("");
    bridge?.projects
      ?.status()
      .then((state) => {
        if (!active) return;
        setCatalog(state);
        const bound = String(meta.desktop_project_id || "");
        setProject(
          state.projects[bound]?.authorized
            ? bound
            : state.projects[state.current_project_id]?.authorized
            ? state.current_project_id
            : "",
        );
      })
      .catch((err: Error) => {
        if (active) setError(err.message);
      });
    return () => {
      active = false;
    };
  }, [bridge, job.id, meta.desktop_project_id]);
  if (!bridge?.bindSchedule || !bridge.projects) {
    return (
      <Typography.Paragraph>
        {t("cronJobs.desktop.openClient")}
      </Typography.Paragraph>
    );
  }
  const choose = async () => {
    try {
      const state = await bridge.projects!.choose();
      setCatalog(state);
      if (!state.cancelled) setProject(state.current_project_id);
    } catch (err) {
      setError((err as Error).message);
    }
  };
  const bind = async () => {
    setSaving(true);
    setError("");
    try {
      await bridge.bindSchedule!({
        cron_id: job.id,
        agent_id: String(meta.orca_agent_id),
        project_id: project,
        prompt: extractPromptFromJob(job),
        trigger: String(meta.octop_trigger),
        model: job.model || undefined,
        fresh_thread: Boolean(meta.octop_fresh_thread),
      });
      setSaved(true);
      onBound();
    } catch (err) {
      const reason = err instanceof Error ? err.message : String(err);
      if (reason !== "schedule_authorization_cancelled") {
        setError(
          t(`cronJobs.desktop.errors.${reason}`, { defaultValue: reason }),
        );
      }
    } finally {
      setSaving(false);
    }
  };
  return (
    <Space direction="vertical" style={{ width: "100%" }}>
      <Typography.Text>{t("cronJobs.desktop.project")}</Typography.Text>
      <Select
        aria-label={t("cronJobs.desktop.project")}
        style={{ width: "100%" }}
        value={project || undefined}
        onChange={(id: string) => {
          setProject(id);
          setSaved(false);
        }}
        options={Object.values(catalog?.projects || {})
          .filter((item) => item.authorized && !item.hidden)
          .map((item) => ({ value: item.id, label: item.name }))}
      />
      <Space wrap>
        <Button onClick={choose}>{t("cronJobs.desktop.addProject")}</Button>
        <Button
          type="primary"
          disabled={!project}
          loading={saving}
          onClick={bind}
        >
          {t("cronJobs.desktop.approve")}
        </Button>
      </Space>
      {saved && (
        <Typography.Text type="success">
          {t("cronJobs.desktop.approved")}
        </Typography.Text>
      )}
      {error && <Alert type="error" message={error} />}
    </Space>
  );
}
