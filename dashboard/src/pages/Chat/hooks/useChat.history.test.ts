import { act, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { octopThreadsApi } from "../../../api/modules/octopThreads";
import * as chatStore from "./chatStore";
import { useChat } from "./useChat";

const thread = "versioned-history-test";

afterEach(() => {
  vi.restoreAllMocks();
  chatStore.removeSession(thread);
});

describe("history failures", () => {
  it("keeps tool explanations, empty receipts and the interrupted text on refresh", async () => {
    vi.spyOn(octopThreadsApi, "history").mockResolvedValue({
      thread_id: thread,
      messages: [
        { id: "t_user", role: "user", content: "Draw" },
        {
          id: "a",
          role: "assistant",
          content: [
            { type: "text", text: "I can use SVG" },
            { type: "tool_use", id: "c1", name: "execute", input: {} },
            { type: "tool_use", id: "c2", name: "ls", input: {} },
          ],
        },
        {
          id: "r",
          role: "tool",
          content: [
            { type: "tool_result", id: "c1", name: "execute", output: "" },
          ],
        },
      ],
      local_stopped_turns: [
        {
          task_id: "t",
          after_message_id: "r",
          content: [{ type: "text", text: "Here is the first line" }],
        },
      ],
    });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.refreshHistory();
    });
    await act(async () => {
      await result.current.refreshHistory();
    });
    const messages = result.current.messages;
    expect(
      messages
        .filter((m) => !m.toolData && m.role === "assistant")
        .map((m) => m.content),
    ).toEqual(["I can use SVG", "Here is the first line"]);
    expect(
      messages
        .filter((m) => m.toolData)
        .map((m) => [m.toolData!.callId, m.toolData!.output]),
    ).toEqual([
      ["c1", ""],
      ["c2", undefined],
    ]);
    expect(messages.filter((m) => m.localStoppedTaskId === "t")).toHaveLength(
      1,
    );
    expect(messages.at(-1)?.role).toBe("system");
  });

  it("discards an older refresh from another hook after a newer read finishes", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "cached", role: "user", content: "cached", timestamp: 1 }],
      { hasMore: false, nextOffset: 1 },
    );
    const replies: Array<
      (value: Awaited<ReturnType<typeof octopThreadsApi.history>>) => void
    > = [];
    vi.spyOn(octopThreadsApi, "history").mockImplementation(
      () => new Promise((resolve) => replies.push(resolve)),
    );
    const first = renderHook(() => useChat(thread, "agent"));
    const second = renderHook(() => useChat(thread, "agent"));
    let oldRead!: Promise<void>;
    let newRead!: Promise<void>;
    await act(async () => {
      oldRead = first.result.current.refreshHistory();
    });
    await act(async () => {
      newRead = second.result.current.refreshHistory();
    });
    expect(replies).toHaveLength(2);
    await act(async () => {
      replies[1]({
        thread_id: thread,
        messages: [{ id: "new", role: "user", content: "new" }],
        has_more: true,
        next_cursor: "new-cursor",
      });
      await newRead;
      replies[0]({
        thread_id: thread,
        messages: [{ id: "old", role: "user", content: "old" }],
        has_more: false,
      });
      await oldRead;
    });
    expect(
      chatStore.getSnapshot(thread).messages.map((m) => m.content),
    ).toEqual(["new"]);
    expect(chatStore.getSnapshot(thread).historyNextCursor).toBe("new-cursor");
    expect(first.result.current.historyRefreshing).toBe(false);
    expect(second.result.current.historyRefreshing).toBe(false);
  });

  it("discards pagination superseded by a refresh and keeps the new cursor", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "anchor", role: "user", content: "anchor", timestamp: 1 }],
      { hasMore: true, nextOffset: 25, nextCursor: "old-cursor" },
    );
    let completeOlder!: (
      value: Awaited<ReturnType<typeof octopThreadsApi.history>>,
    ) => void;
    vi.spyOn(octopThreadsApi, "history")
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            completeOlder = resolve;
          }),
      )
      .mockResolvedValueOnce({
        thread_id: thread,
        messages: [{ id: "latest", role: "user", content: "latest" }],
        has_more: true,
        next_cursor: "new-cursor",
      });
    const { result } = renderHook(() => useChat(thread, "agent"));
    let paging!: Promise<boolean>;
    await act(async () => {
      paging = result.current.loadMoreHistory();
    });
    await act(async () => {
      await result.current.refreshHistory();
    });
    await act(async () => {
      completeOlder({
        thread_id: thread,
        messages: [{ id: "obsolete", role: "user", content: "obsolete" }],
        has_more: false,
      });
      expect(await paging).toBe(false);
    });
    expect(result.current.messages.map((m) => m.content)).toEqual(["latest"]);
    expect(chatStore.getSnapshot(thread).historyNextCursor).toBe("new-cursor");
    expect(result.current.historyLoadingMore).toBe(false);
  });

  it("does not resurrect messages after the session is removed and recreated", async () => {
    let complete!: (
      value: Awaited<ReturnType<typeof octopThreadsApi.history>>,
    ) => void;
    vi.spyOn(octopThreadsApi, "history").mockImplementation(
      () =>
        new Promise((resolve) => {
          complete = resolve;
        }),
    );
    const { result } = renderHook(() => useChat(thread, "agent"));
    let pending!: Promise<void>;
    await act(async () => {
      pending = result.current.loadHistory(thread);
    });
    await act(async () => {
      chatStore.removeSession(thread);
      chatStore.setHistoryPage(thread, [], { hasMore: false, nextOffset: 0 });
      complete({
        thread_id: thread,
        messages: [{ id: "removed", role: "user", content: "removed" }],
        has_more: true,
      });
      await pending;
    });
    expect(chatStore.getSnapshot(thread).messages).toEqual([]);
    expect(chatStore.getSnapshot(thread).historyHasMore).toBe(false);
  });

  it("discards a history refresh started before an edited message replaces its branch", async () => {
    chatStore.setHistoryPage(
      thread,
      [
        { id: "keep", role: "user", content: "earlier", timestamp: 1 },
        { id: "edit", role: "user", content: "old", timestamp: 2 },
        {
          id: "answer",
          role: "assistant",
          content: "old answer",
          timestamp: 3,
        },
      ],
      { hasMore: false, nextOffset: 3 },
    );
    let complete!: (
      value: Awaited<ReturnType<typeof octopThreadsApi.history>>,
    ) => void;
    vi.spyOn(octopThreadsApi, "history").mockReturnValue(
      new Promise((resolve) => {
        complete = resolve;
      }),
    );
    const { result } = renderHook(() => useChat(thread, "agent"));
    let refresh!: Promise<void>;
    act(() => {
      refresh = result.current.refreshHistory();
    });
    await act(async () => {
      chatStore.truncateAndReplaceUserMessage(thread, "edit", "revised");
      complete({
        thread_id: thread,
        messages: [
          { id: "keep", role: "user", content: "earlier" },
          { id: "edit", role: "user", content: "old" },
          { id: "answer", role: "assistant", content: "old answer" },
        ],
        has_more: false,
      });
      await refresh;
    });
    expect(result.current.messages.map((m) => m.content)).toEqual([
      "earlier",
      "revised",
    ]);
    expect(result.current.historyRefreshing).toBe(false);
  });

  it("keeps a loaded conversation and its cursor when refreshing fails", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "old", role: "user", content: "keep me", timestamp: 1 }],
      { hasMore: true, nextOffset: 25, nextCursor: "boundary" },
    );
    vi.spyOn(octopThreadsApi, "history").mockRejectedValue(
      new Error("archive unavailable"),
    );
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.refreshHistory();
    });
    expect(result.current.historyError).toBe(true);
    expect(chatStore.getSnapshot(thread).messages[0].content).toBe("keep me");
    expect(chatStore.getSnapshot(thread).historyNextCursor).toBe("boundary");
    expect(chatStore.getSnapshot(thread).historyHasMore).toBe(true);
  });

  it("does not mark a failed initial load as an empty hydrated conversation", async () => {
    const history = vi
      .spyOn(octopThreadsApi, "history")
      .mockRejectedValueOnce(new Error("decode failed"));
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadHistory(thread);
    });
    expect(result.current.historyError).toBe(true);
    expect(chatStore.getSnapshot(thread).historyHydrated).toBe(false);
    history.mockResolvedValueOnce({
      thread_id: thread,
      messages: [{ id: "ok", role: "user", content: "restored" }],
      has_more: false,
    });
    await act(async () => {
      await result.current.loadHistory(thread);
    });
    expect(result.current.historyError).toBe(false);
    expect(chatStore.getSnapshot(thread).historyHydrated).toBe(true);
    expect(chatStore.getSnapshot(thread).messages[0].content).toBe("restored");
  });

  it("refetches a thread cached as empty so background turns show up", async () => {
    chatStore.setHistoryPage(thread, [], {
      hasMore: false,
      nextOffset: 0,
      nextCursor: null,
    });
    const history = vi.spyOn(octopThreadsApi, "history").mockResolvedValue({
      thread_id: thread,
      messages: [{ id: "cron", role: "assistant", content: "task done" }],
      has_more: false,
    });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadHistory(thread);
    });
    expect(history).toHaveBeenCalled();
    expect(chatStore.getSnapshot(thread).messages[0].content).toBe("task done");
  });

  it("passes the pinned cursor when loading older messages", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "new", role: "user", content: "new", timestamp: 1 }],
      { hasMore: true, nextOffset: 25, nextCursor: "pinned-boundary" },
    );
    const history = vi
      .spyOn(octopThreadsApi, "history")
      .mockResolvedValue({ thread_id: thread, messages: [], has_more: false });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadMoreHistory();
    });
    expect(history).toHaveBeenCalledWith(
      "agent",
      thread,
      expect.objectContaining({ cursor: "pinned-boundary" }),
    );
  });
  it("retries the failed older page with the same cursor", async () => {
    chatStore.setHistoryPage(
      thread,
      [{ id: "latest", role: "user", content: "latest", timestamp: 1 }],
      { hasMore: true, nextOffset: 25, nextCursor: "same-boundary" },
    );
    const history = vi
      .spyOn(octopThreadsApi, "history")
      .mockRejectedValueOnce(new Error("unavailable"))
      .mockResolvedValueOnce({
        thread_id: thread,
        messages: [{ id: "older", role: "user", content: "older" }],
        has_more: false,
      });
    const { result } = renderHook(() => useChat(thread, "agent"));
    await act(async () => {
      await result.current.loadMoreHistory();
    });
    expect(result.current.historyError).toBe(true);
    await act(async () => {
      await result.current.retryHistory();
    });
    expect(history).toHaveBeenLastCalledWith(
      "agent",
      thread,
      expect.objectContaining({ cursor: "same-boundary" }),
    );
    expect(result.current.historyError).toBe(false);
    expect(
      chatStore.getSnapshot(thread).messages.map((m) => m.content),
    ).toEqual(["older", "latest"]);
  });

  it("keeps a message sent while the history request is still in flight", async () => {
    let resolveHistory: (value: unknown) => void = () => {};
    const gate = new Promise((resolve) => {
      resolveHistory = resolve;
    });
    vi.spyOn(octopThreadsApi, "history").mockImplementation(
      () => gate as ReturnType<typeof octopThreadsApi.history>,
    );
    const { result } = renderHook(() => useChat(thread, "agent"));
    const pending = result.current.loadHistory(thread);
    // Dynamic import inside the loader yields before the request is awaited.
    await new Promise((resolve) => setTimeout(resolve, 0));
    act(() => {
      chatStore.appendUserMessage(thread, {
        id: "local-user",
        role: "user",
        content: "继续做",
        timestamp: Date.now(),
      });
    });
    resolveHistory({
      thread_id: thread,
      messages: [{ id: "old", role: "assistant", content: "之前的回复" }],
      has_more: false,
    });
    await act(async () => {
      await pending;
    });
    expect(
      chatStore.getSnapshot(thread).messages.map((message) => message.content),
    ).toEqual(["之前的回复", "继续做"]);
  });
});

it("restores local artifact receipts from server history with a stable identity", async () => {
  const artifact = {
    path: "/work/report.xlsx",
    size: 12,
    sha256: "a".repeat(64),
  };
  vi.spyOn(octopThreadsApi, "history").mockResolvedValue({
    thread_id: thread,
    messages: [],
    local_artifacts: [artifact],
    execution_location: "desktop",
    local_device_id: "original-device",
    has_more: false,
  });
  const { result } = renderHook(() => useChat(thread, "agent"));
  await act(async () => {
    await result.current.loadHistory(thread);
  });
  expect(chatStore.getSnapshot(thread).messages.at(-1)).toMatchObject({
    id: `${thread}:local-artifacts`,
    localArtifacts: [artifact],
    localArtifactDeviceId: "original-device",
  });
  await act(async () => {
    await result.current.refreshHistory();
  });
  expect(
    chatStore
      .getSnapshot(thread)
      .messages.filter((message) => message.id === `${thread}:local-artifacts`),
  ).toHaveLength(1);
});

it("restores original image turns separately across pagination and refresh", async () => {
  const first = { path: "/work/one.png", size: 1, sha256: "a".repeat(64) };
  const second = { path: "/work/two.png", size: 2, sha256: "b".repeat(64) };
  const turns = [
    {
      task_id: "t1",
      user_message_id: "t1_user",
      message_id: "a1",
      files: [first],
    },
    {
      task_id: "t2",
      user_message_id: "t2_user",
      message_id: "a2",
      files: [second],
    },
  ];
  const latest = {
    thread_id: thread,
    messages: [
      { id: "t2_user", role: "user", content: "second" },
      { id: "a2", role: "assistant", content: "second image" },
    ],
    local_artifact_turns: turns,
    local_artifacts: [first, second],
    has_more: true,
    next_cursor: "older",
  };
  vi.spyOn(octopThreadsApi, "history")
    .mockResolvedValueOnce(latest)
    .mockResolvedValueOnce({
      ...latest,
      messages: [
        { id: "t1_user", role: "user", content: "first" },
        { id: "a1", role: "assistant", content: "first image" },
      ],
      has_more: false,
    })
    .mockResolvedValue(latest);
  const { result } = renderHook(() => useChat(thread, "agent"));
  await act(async () => {
    await result.current.loadHistory(thread);
  });
  expect(
    chatStore
      .getSnapshot(thread)
      .messages.filter((m) => m.localArtifacts)
      .map((m) => m.localArtifacts),
  ).toEqual([[second]]);
  await act(async () => {
    await result.current.loadMoreHistory();
  });
  expect(chatStore.getSnapshot(thread).messages.map((m) => m.id)).toEqual([
    "t1_user",
    "a1",
    "t1:local-artifacts",
    "t2_user",
    "a2",
    "t2:local-artifacts",
  ]);
  await act(async () => {
    await result.current.refreshHistory();
  });
  expect(chatStore.getSnapshot(thread).messages.map((m) => m.id)).toEqual([
    "t1_user",
    "a1",
    "t1:local-artifacts",
    "t2_user",
    "a2",
    "t2:local-artifacts",
  ]);
  expect(
    chatStore
      .getSnapshot(thread)
      .messages.filter((m) => m.localArtifacts)
      .map((m) => m.localArtifacts),
  ).toEqual([[first], [second]]);
});
