import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { CronJobSpecOutput } from "../../../../api/types";
import type { DesktopRuntimeBridge } from "../../../../api/desktopRuntime";
import DesktopScheduleBinding from "./DesktopScheduleBinding";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
const job = {
  id: "daily",
  task_type: "agent",
  enabled: true,
  schedule: { type: "cron", cron: "0 9 * * *", timezone: "UTC" },
  meta: { orca_agent_id: "expert", octop_trigger: "cron:0 9 * * *" },
  request: {
    input: [{ content: [{ type: "text", text: "Prepare the report" }] }],
  },
} as CronJobSpecOutput;
afterEach(() => {
  delete window.__octopRuntime;
});

it("shows browser users how to authorize on their designated desktop", () => {
  render(<DesktopScheduleBinding job={job} onBound={vi.fn()} />);
  expect(screen.getByText("cronJobs.desktop.openClient")).toBeTruthy();
  expect(screen.queryByRole("button")).toBeNull();
});

it("only binds after an employee action and uses the reviewed instructions and selected project", async () => {
  const bindSchedule = vi.fn().mockResolvedValue(null),
    onBound = vi.fn();
  window.__octopRuntime = {
    bindSchedule,
    projects: {
      status: async () => ({
        current_project_id: "work",
        projects: { work: { id: "work", name: "Reports", authorized: true } },
      }),
    },
  } as unknown as DesktopRuntimeBridge;
  render(<DesktopScheduleBinding job={job} onBound={onBound} />);
  const approval = screen.getByRole("button", {
    name: "cronJobs.desktop.approve",
  });
  await waitFor(() =>
    expect((approval as HTMLButtonElement).disabled).toBe(false),
  );
  expect(bindSchedule).not.toHaveBeenCalled();
  fireEvent.click(approval);
  await waitFor(() => expect(onBound).toHaveBeenCalledOnce());
  expect(bindSchedule).toHaveBeenCalledWith({
    cron_id: "daily",
    agent_id: "expert",
    prompt: "Prepare the report",
    project_id: "work",
    trigger: "cron:0 9 * * *",
    fresh_thread: false,
    model: undefined,
  });
});
