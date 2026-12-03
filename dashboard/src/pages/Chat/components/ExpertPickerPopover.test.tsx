import { describe, expect, it, beforeEach, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { canAccessPath } from "../../../utils/permissions";
import ExpertPickerPopover from "./ExpertPickerPopover";
import {
  HIDDEN_SHARED_EXPERTS_STORAGE_KEY,
  hiddenExpertsStorageKey,
} from "../utils/hiddenExpertsPrefs";

vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ id: 1, username: "tester" }),
}));

const agents = [
  {
    agent_id: "own-1",
    name: "我的专家",
    is_shared: false,
    is_owner: true,
  },
  {
    agent_id: "shared-1",
    name: "共享专家甲",
    is_shared: true,
    is_owner: false,
  },
  {
    agent_id: "shared-2",
    name: "共享专家乙",
    is_shared: true,
    is_owner: false,
  },
];

describe("ExpertPickerPopover hide shared experts", () => {
  beforeEach(() => {
    localStorage.removeItem(HIDDEN_SHARED_EXPERTS_STORAGE_KEY);
    localStorage.removeItem(hiddenExpertsStorageKey(1));
  });

  it("hides a shared expert and can restore via hidden list", async () => {
    const user = userEvent.setup();
    const onSelect = vi.fn();

    render(
      <MemoryRouter>
        <ExpertPickerPopover
          agents={agents}
          selectedAgentIds={[]}
          onSelect={onSelect}
        />
      </MemoryRouter>,
    );

    expect(screen.getByText("共享专家甲")).toBeInTheDocument();
    expect(screen.getByText("共享专家乙")).toBeInTheDocument();
    expect(screen.getByText("我的专家")).toBeInTheDocument();

    const hideButtons = screen.getAllByRole("button", {
      name: /chat\.expertHide|Hide shared expert|隐藏共享专家/,
    });
    expect(hideButtons.length).toBe(2);
    await user.click(hideButtons[0]);

    expect(screen.queryByText("共享专家甲")).not.toBeInTheDocument();
    expect(screen.getByText("共享专家乙")).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", {
        name: /chat\.expertPickerHidden|Hidden experts|已隐藏专家/,
      }),
    );
    expect(screen.getByText("共享专家甲")).toBeInTheDocument();

    await user.click(
      screen.getByRole("button", {
        name: /chat\.expertUnhide|Show expert again|重新显示专家/,
      }),
    );
    // Last hidden expert restored → auto-return to the visible list.
    expect(screen.getByText("共享专家甲")).toBeInTheDocument();
    expect(screen.getByText("共享专家乙")).toBeInTheDocument();
    expect(screen.getByText("我的专家")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: /chat\.expertPickerHidden|Hidden experts|已隐藏专家/,
      }),
    ).not.toBeInTheDocument();
  });

  it("takes an employee to personal expert settings without admin permissions", async () => {
    const employee = { role: "user", permissions: [] };
    expect(canAccessPath(employee, "/my-experts")).toBe(true);
    expect(canAccessPath(employee, "/experts")).toBe(false);
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <Routes>
          <Route
            path="/"
            element={
              <ExpertPickerPopover
                agents={agents}
                selectedAgentIds={[]}
                onSelect={vi.fn()}
              />
            }
          />
          <Route path="/my-experts" element={<h1>Personal choices</h1>} />
        </Routes>
      </MemoryRouter>,
    );
    await user.click(screen.getByRole("button", { name: "experts.myExperts" }));
    expect(
      await screen.findByRole("heading", { name: "Personal choices" }),
    ).toBeInTheDocument();
  });
});
