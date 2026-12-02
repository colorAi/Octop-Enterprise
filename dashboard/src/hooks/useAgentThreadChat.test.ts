import { renderHook, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { octopThreadsApi } from "../api/modules/octopThreads";
import { useAgentThreadChat } from "./useAgentThreadChat";

vi.mock("../api/modules/octopThreads", () => ({
  octopThreadsApi: {
    list: vi.fn().mockResolvedValue([]),
    create: vi.fn().mockResolvedValue({ thread_id: "thread" }),
    rebind: vi.fn().mockResolvedValue({}),
  },
}));
vi.mock("../pages/Chat/hooks/useChat", () => ({
  useChat: () => ({ loadHistory: vi.fn(), sendMessage: vi.fn() }),
}));

afterEach(() => {
  vi.clearAllMocks();
  vi.unstubAllEnvs();
});

it("does not bind or create personal workbench threads on the web", () => {
  renderHook(() => useAgentThreadChat("expert"));
  expect(octopThreadsApi.list).not.toHaveBeenCalled();
  expect(octopThreadsApi.create).not.toHaveBeenCalled();
});

it("creates and binds a workbench thread on the desktop", async () => {
  vi.stubEnv("VITE_DESKTOP_BUNDLE", "1");
  const { result } = renderHook(() => useAgentThreadChat("expert"));
  await waitFor(() => expect(result.current.threadId).toBe("thread"));
  expect(octopThreadsApi.rebind).toHaveBeenCalledWith("expert", "thread");
});
