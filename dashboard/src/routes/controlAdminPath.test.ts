import { describe, expect, it } from "vitest";
import {
  ADVANCED_TAB_PERMISSIONS,
  canAccessPath,
  NAV_PERMISSIONS,
  pathPermissionKeys,
  PERM,
} from "../utils/permissions";
import { isWorkbenchPath, resolveSelectedKey, routeConfigs } from "./index";

describe("pathPermissionKeys", () => {
  it("keeps the browser workbench and removes retired server routes", () => {
    expect(isWorkbenchPath("/workbench")).toBe(true);
    expect(isWorkbenchPath("/workbench/terminal")).toBe(false);
    expect(pathPermissionKeys("/workbench")).toEqual([...PERM.browser]);
    expect(pathPermissionKeys("/remote-browser")).toEqual([...PERM.browser]);
    for (const path of [
      "/channels",
      "/workbench/terminal",
      "/terminal",
      "/acp",
      "/personalization/acp",
    ]) {
      expect(routeConfigs.some((route) => route.path === path)).toBe(false);
    }
  });

  it("keeps sso on users page, not advanced", () => {
    expect(pathPermissionKeys("/admin/users")).toEqual([...PERM.usersPage]);
    expect(pathPermissionKeys("/admin/advanced")).toEqual([
      ...PERM.advancedPage,
    ]);
    expect([...PERM.advancedPage]).not.toContain("sso");
    expect(NAV_PERMISSIONS["admin-users"]).toEqual(PERM.usersPage);
    expect(NAV_PERMISSIONS["admin-advanced"]).toEqual(PERM.advancedPage);
    expect(ADVANCED_TAB_PERMISSIONS.captcha).toBe("captcha");
    expect("bridge" in ADVANCED_TAB_PERMISSIONS).toBe(false);
    expect([...PERM.advancedPage]).toContain("captcha");
  });

  it("keeps voice and search on models page, not advanced", () => {
    expect(pathPermissionKeys("/admin/models")).toEqual([...PERM.modelsPage]);
    expect(pathPermissionKeys("/admin/voice")).toEqual([...PERM.modelsPage]);
    expect([...PERM.modelsPage]).toContain("voice");
    expect([...PERM.modelsPage]).toContain("search");
    expect([...PERM.advancedPage]).not.toContain("voice");
    expect([...PERM.advancedPage]).not.toContain("search");
    expect(NAV_PERMISSIONS.models).toEqual(PERM.modelsPage);
  });

  it("does not gate common pages", () => {
    expect(pathPermissionKeys("/chat")).toBeNull();
    expect(pathPermissionKeys("/personalization/skills")).toBeNull();
  });

  it("gates ungrouped pages except chat", () => {
    expect(pathPermissionKeys("/experts")).toEqual([...PERM.experts]);
    expect(pathPermissionKeys("/tasks")).toEqual([...PERM.tasks]);
    expect(pathPermissionKeys("/token-usage")).toEqual([...PERM.tokenUsage]);
    const user = { role: "user", permissions: ["experts"] };
    expect(canAccessPath(user, "/experts")).toBe(true);
    expect(canAccessPath(user, "/tasks")).toBe(false);
    expect(canAccessPath(user, "/chat")).toBe(true);
  });

  it("gates settings modules", () => {
    expect(pathPermissionKeys("/connectors")).toEqual([...PERM.connectors]);
    expect(pathPermissionKeys("/skill-packages")).toEqual([
      ...PERM.skillPackages,
    ]);
    expect(pathPermissionKeys("/knowledge-bases")).toEqual([
      ...PERM.knowledgeBasesPage,
    ]);
    expect([...PERM.advancedPage]).not.toContain("knowledge_settings");
  });

  it("canAccessPath respects holder permissions", () => {
    const user = { role: "user", permissions: ["terminal"] };
    expect(canAccessPath(user, "/workbench")).toBe(false);
    expect(
      canAccessPath(
        { ...user, permissions: ["browser"] },
        "/workbench/browser",
      ),
    ).toBe(true);
  });
});

describe("unknown dashboard paths", () => {
  it("do not highlight a sidebar item", () => {
    expect(resolveSelectedKey("/does-not-exist")).toBe("");
  });

  it("are caught by the not-found route", () => {
    expect(routeConfigs.some((rc) => rc.path === "*")).toBe(true);
  });
});

it("gates messaging routes independently from AI and department administration", () => {
  for (const path of [
    "/contacts",
    "/contacts/alice",
    "/messages",
    "/messages/colleague",
  ]) {
    expect(resolveSelectedKey(path)).toBe("contacts");
  }
  expect(resolveSelectedKey("/chat/expert/thread")).toBe("chat");
  const user = { role: "user", permissions: ["messaging"] };
  expect(canAccessPath(user, "/messages/c")).toBe(true);
  expect(canAccessPath(user, "/contacts")).toBe(false);
  expect(canAccessPath(user, "/admin/departments")).toBe(false);
  expect(canAccessPath(user, "/chat")).toBe(true);
  expect(
    canAccessPath(
      { role: "user", permissions: ["departments"] },
      "/admin/users",
    ),
  ).toBe(true);
  expect(resolveSelectedKey("/messages/c")).toBe("contacts");
});
