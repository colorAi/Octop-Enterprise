import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { authApi } from "../../api/modules/auth";
import { skillPackagesApi } from "../../api/modules/skillPackages";
import SkillPackagesPage from "./index";

vi.mock("../../components/PdfDocumentPreview", () => ({ default: () => null }));

afterEach(() => vi.restoreAllMocks());

it.each([
  { role: "user", enabled: false },
  { role: "admin", enabled: true },
])(
  "shows the empty-list market action according to $role access",
  async ({ role, enabled }) => {
    vi.spyOn(skillPackagesApi, "list").mockResolvedValue([]);
    vi.spyOn(authApi, "me").mockResolvedValue({
      id: 1,
      username: role,
      role,
      display_name: null,
      locale: "en",
      public_skillhub_enabled: enabled,
    });

    render(
      <MemoryRouter>
        <SkillPackagesPage />
      </MemoryRouter>,
    );
    await screen.findByRole("button", { name: "skillPackages.createPackage" });
    const market = screen.queryByRole("button", {
      name: "skillPackages.fromSkillHub",
    });
    expect(Boolean(market)).toBe(enabled);
  },
);
