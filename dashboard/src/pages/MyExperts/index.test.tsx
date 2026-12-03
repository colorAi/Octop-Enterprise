import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { OctopAgent } from "../../context/AgentContext";
import MyExpertsPage from "./index";

const state = vi.hoisted(() => ({
  agents: [] as OctopAgent[],
  save: vi.fn(),
  refresh: vi.fn(),
}));
vi.mock("../../context/AgentContext", async (original) => ({
  ...(await original<typeof import("../../context/AgentContext")>()),
  useAgent: () => ({
    agents: state.agents,
    refresh: state.refresh,
    loading: false,
    error: null,
  }),
}));
vi.mock("../../api/modules/preferences", () => ({
  preferencesApi: { setDefaultExpert: state.save },
}));

afterEach(() => {
  vi.clearAllMocks();
  state.agents = [];
});

it("lets the employee set and clear the default using only currently usable experts", async () => {
  state.agents = [
    { agent_id: "xiao", name: "小通", state: "ready" },
    { agent_id: "doc", name: "文档专家", state: "ready", is_default: true },
    { agent_id: "old", name: "项目助手", state: "ready", history_only: true },
    { agent_id: "off", name: "已停用", state: "stopped" },
  ] as OctopAgent[];
  render(<MyExpertsPage />);
  expect(screen.queryByText("项目助手")).not.toBeInTheDocument();
  expect(screen.queryByText("已停用")).not.toBeInTheDocument();
  const xiao = screen.getByText("小通").closest("li")!;
  fireEvent.click(
    within(xiao).getByRole("button", { name: "experts.setDefault" }),
  );
  await waitFor(() =>
    expect(state.refresh).toHaveBeenCalledWith({ silent: true, force: true }),
  );
  expect(state.save).toHaveBeenCalledWith("xiao");
  fireEvent.click(screen.getByRole("button", { name: "experts.clearDefault" }));
  await waitFor(() => expect(state.save).toHaveBeenCalledWith(null));
});

it("explains when there are no assigned experts", () => {
  render(<MyExpertsPage />);
  expect(screen.getByText("experts.noAvailableExperts")).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "experts.setDefault" }),
  ).not.toBeInTheDocument();
});
