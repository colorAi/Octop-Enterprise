import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import ToolsTabs from "./ToolsTabs";

vi.mock("../../../hooks/useCurrentUser", () => ({
  useCurrentUser: () => ({ role: "admin" }),
}));
vi.mock("./ToolsPanel", () => ({
  default: ({ source }: { source: string }) => <div>{source}</div>,
}));

it("offers the working tool settings to administrators", () => {
  render(<ToolsTabs agentId="expert" />);
  const tabs = screen.getAllByRole("tab");
  expect(tabs).toHaveLength(2);
  expect(screen.queryByRole("tab", { name: /ACP/i })).toBeNull();
  expect(screen.getByText("builtin")).toBeInTheDocument();
  fireEvent.click(tabs[1]!);
  expect(screen.getByText("plugin")).toBeInTheDocument();
});
