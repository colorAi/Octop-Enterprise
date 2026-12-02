import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { dismissUpdate, notifyUpdateReady } from "../../pwa";
import PwaUpdatePrompt from ".";

afterEach(() => {
  cleanup();
  dismissUpdate();
  vi.unstubAllEnvs();
});

it("remembers a waiting worker discovered before the workspace opens", () => {
  notifyUpdateReady();
  render(<PwaUpdatePrompt />);
  expect(screen.getByRole("button", { name: "pwa.updateNow" })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "pwa.later" }));
  expect(screen.queryByRole("button", { name: "pwa.updateNow" })).toBeNull();
  cleanup();
  render(<PwaUpdatePrompt />);
  expect(screen.queryByRole("button", { name: "pwa.updateNow" })).toBeNull();
});

it("keeps installed desktop clients on their packaged page", () => {
  vi.stubEnv("VITE_DESKTOP_BUNDLE", "1");
  notifyUpdateReady();
  render(<PwaUpdatePrompt />);
  expect(screen.queryByRole("button", { name: "pwa.updateNow" })).toBeNull();
});
