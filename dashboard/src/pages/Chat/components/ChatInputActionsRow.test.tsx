import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { ResolvedModel } from "../../../api/types";
import ChatInput from "./ChatInput";
import ChatInputActionsRow from "./ChatInputActionsRow";

vi.mock("../../../hooks/useSlashCommands", () => ({
  useSlashCommands: () => ({ commands: [], labelFor: () => "" }),
}));

vi.mock("./ContextWindowRing", () => ({
  default: () => null,
}));

const models: ResolvedModel[] = [
  {
    provider_id: 1,
    provider_name: "Provider",
    provider_kind: "openai",
    model: "compact-model",
    name: "Compact Model",
    context_window: 128_000,
  },
];

const baseProps = {
  isMobile: false,
  isStreaming: false,
  canSend: false,
  text: "",
  polishing: false,
  uploading: false,
  recording: false,
  transcribing: false,
  availableModels: models,
  onModelChange: vi.fn(),
  onConversationModeChange: vi.fn(),
  onHitlPolicyChange: vi.fn(),
  slashPickerGroups: null,
  slashMenuItems: [],
  onSlashShortcutSelect: vi.fn(),
  onFileSelect: vi.fn(),
  onNewChat: vi.fn(),
  onPolish: vi.fn(),
  onToggleVoice: vi.fn(),
  onCancel: vi.fn(),
  onSubmit: vi.fn(),
};

describe("ChatInputActionsRow plus menu", () => {
  it("offers the assigned desktop expert in both pickers after the old expert is revoked", async () => {
    vi.stubEnv("VITE_DESKTOP_BUNDLE", "1");
    try {
      const experts = [
        { agent_id: "current", name: "小通 · 通用助手" },
        { agent_id: "old", name: "项目助手", history_only: true },
      ];
      const { container } = render(
        <MemoryRouter>
          <ChatInput
            agentId="current"
            availableExperts={experts}
            conversationMode="craft"
            isStreaming={false}
            onCancel={vi.fn()}
            onNewChat={vi.fn()}
            onSend={vi.fn()}
          />
        </MemoryRouter>,
      );

      fireEvent.click(screen.getByTestId("composer-plus"));
      fireEvent.click(
        await screen.findByRole("button", { name: "chat.expertPicker" }),
      );
      const panel = await screen.findByTestId("composer-plus-panel");
      expect(panel).not.toHaveTextContent("项目助手");
      fireEvent.click(
        await screen.findByRole("button", { name: "小通 · 通用助手" }),
      );
      const input = screen.getByRole("textbox");
      expect(input).toHaveValue("@小通-·-通用助手 ");

      fireEvent.change(input, { target: { value: "@" } });
      const mentions = within(container);
      expect(
        mentions.getByRole("button", { name: "小通 · 通用助手" }),
      ).toBeInTheDocument();
      expect(
        mentions.queryByRole("button", { name: "项目助手" }),
      ).not.toBeInTheDocument();
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it("keeps approval, shortcuts, and attachments on the toolbar", () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow
          {...baseProps}
          projectPicker={<button>产品官网</button>}
        />
      </MemoryRouter>,
    );

    expect(screen.getByTestId("composer-plus")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "产品官网" }).parentElement).toBe(
      screen.getByLabelText("Upload attachment").parentElement,
    );
    expect(screen.getByLabelText("Upload attachment").nextElementSibling).toBe(
      screen.getByRole("button", { name: "产品官网" }),
    );
    expect(screen.getByTestId("hitl-policy-picker")).toBeInTheDocument();
    expect(screen.getByLabelText("快捷指令")).toBeInTheDocument();
    expect(screen.getByLabelText("Upload attachment")).toBeInTheDocument();
    expect(
      screen.queryByTestId("conversation-mode-picker"),
    ).not.toBeInTheDocument();
  });

  it("hides the approval picker when HITL policy cannot be changed", () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} onHitlPolicyChange={undefined} />
      </MemoryRouter>,
    );

    expect(screen.queryByTestId("hitl-policy-picker")).not.toBeInTheDocument();
    expect(screen.getByLabelText("快捷指令")).toBeInTheDocument();
  });

  it("opens a flyout beside the plus menu instead of a window drawer", async () => {
    render(
      <MemoryRouter>
        <ChatInputActionsRow {...baseProps} />
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByTestId("composer-plus"));

    await waitFor(() => {
      expect(document.querySelector(".ant-popover")).toBeInTheDocument();
    });
    expect(screen.getByText("Model")).toBeInTheDocument();
    expect(screen.queryByTestId("composer-plus-panel")).not.toBeInTheDocument();

    fireEvent.click(screen.getByText("Model"));

    const panel = await screen.findByTestId("composer-plus-panel");
    expect(panel.querySelector("img")).not.toBeNull();
    const menu = document.querySelector("[class*='plusFlyoutMenu']");
    if (menu && menu.getBoundingClientRect().height > 0) {
      expect(Number.parseFloat(getComputedStyle(panel).maxHeight)).toBe(
        Math.round(menu.getBoundingClientRect().height),
      );
    }
    expect(document.querySelector(".ant-drawer-content")).toBeNull();
    expect(document.querySelector(".ant-popover")).toBeInTheDocument();
    expect(screen.getByText("Model")).toBeInTheDocument();
  });
});
