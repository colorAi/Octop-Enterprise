import type { TFunction } from "i18next";
import dashboardIcon from "../assets/channels/dashboard.svg";
import cliIcon from "../assets/channels/console.svg";

export function sessionChannel(channel: string, t: TFunction) {
  switch (channel) {
    case "dashboard":
      return { label: t("sessions.dashboard"), icon: dashboardIcon };
    case "cli":
      return { label: t("sessions.cli"), icon: cliIcon };
    default:
      return { label: channel, icon: undefined };
  }
}
