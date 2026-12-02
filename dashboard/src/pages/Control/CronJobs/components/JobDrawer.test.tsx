import { render, screen, waitFor } from "@testing-library/react";
import { Form } from "antd";
import { expect, it, vi } from "vitest";
import { providerApi } from "../../../../api/modules/provider";
import type { CronJobFormValues } from "../useCronJobs";
import { buildDefaultFormValues } from "./constants";
import { JobDrawer } from "./JobDrawer";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock("../../../../api/modules/provider", () => ({
  providerApi: { listResolvedModels: vi.fn().mockResolvedValue([]) },
}));
vi.mock("../../../../api/modules/connectors", () => ({
  connectorsApi: { listInstances: vi.fn().mockResolvedValue([]) },
}));
vi.mock("../../../../api/modules/octopThreads", () => ({
  octopThreadsApi: { list: vi.fn().mockResolvedValue([]) },
}));

function Editor({ job }: { job: CronJobFormValues | null }) {
  const [form] = Form.useForm<CronJobFormValues>();
  return (
    <JobDrawer
      open
      editingJob={job}
      activeAgentId="expert"
      cronTimezone="UTC"
      form={form}
      onClose={vi.fn()}
      onSubmit={vi.fn()}
    />
  );
}

it("only looks up models when the task will run an expert", async () => {
  const { rerender } = render(<Editor job={null} />);
  expect(await screen.findByText("cronJobs.form.sessionKey")).toBeVisible();
  expect(screen.getByText("cronJobs.form.text")).toBeVisible();
  expect(screen.queryByText("cronJobs.form.model")).toBeNull();
  expect(providerApi.listResolvedModels).not.toHaveBeenCalled();

  rerender(
    <Editor job={{ ...buildDefaultFormValues("UTC"), task_type: "agent" }} />,
  );
  expect(await screen.findByText("cronJobs.form.model")).toBeVisible();
  expect(screen.getByText("cronJobs.form.agentPrompt")).toBeVisible();
  expect(screen.queryByText("cronJobs.form.sessionKey")).toBeNull();
  await waitFor(() =>
    expect(providerApi.listResolvedModels).toHaveBeenCalledWith("expert"),
  );
});
