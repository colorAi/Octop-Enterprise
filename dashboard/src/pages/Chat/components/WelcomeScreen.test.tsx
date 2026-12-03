import { render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import WelcomeScreen from "./WelcomeScreen";

afterEach(() => vi.unstubAllEnvs());
it.each([
  ["1", false],
  ["0", true],
] as const)(
  "keeps the expert greeting and gates old cards for VITE_DESKTOP_BUNDLE=%s",
  (desktopBundle, cardsVisible) => {
    vi.stubEnv("VITE_DESKTOP_BUNDLE", desktopBundle);
    render(
      <WelcomeScreen
        agentName="小通"
        onPromptClick={vi.fn()}
        quickCards={[
          {
            title: "旧快捷入口",
            description: "",
            color: "#eee",
            prompt: "写报告",
            expertName: "历史专家",
          },
        ]}
      />,
    );
    expect(screen.getByText("@小通")).toBeInTheDocument();
    expect(Boolean(screen.queryByText("旧快捷入口"))).toBe(cardsVisible);
  },
);
