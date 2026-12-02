import tencentArdot from "./tencent-ardot.png";
import dify from "./dify.svg";
import agentlyCli from "./agently-cli.png";
import feishuCli from "./feishu-cli.png";
import notion from "./notion.png";
import qcc from "./qcc.png";
import qqMail from "./qq-mail.png";
import tencentDocs from "./tencent-docs.png";
import tencentMeeting from "./tencent-meeting.png";
import tencentLexiang from "./tencent-lexiang.png";
import wecomCli from "./wecom-cli.png";
import weknora from "./weknora.svg";
import yuandian from "./yuandian.png";

export const CONNECTOR_LOGOS: Record<string, string> = {
  "tencent-ardot": tencentArdot,
  "tencent-docs": tencentDocs,
  "qq-mail": qqMail,
  yuandian,
  "agently-cli": agentlyCli,
  "feishu-cli": feishuCli,
  "wecom-cli": wecomCli,
  "tencent-lexiang": tencentLexiang,
  "tencent-meeting": tencentMeeting,
  notion,
  qcc,
  dify,
  weknora,
};

export function getConnectorLogo(kind: string): string | undefined {
  if (!kind) return undefined;
  const direct = CONNECTOR_LOGOS[kind];
  if (direct) return direct;
  // Tolerate minor kind drift between a connector instance and the catalog
  // (e.g. a dev-era "baidu_map" persisted on an instance vs the finalized
  // "baidu-map" used as the logo key). Without this, the chat connector
  // picker (which renders instance.kind) falls back to a placeholder while
  // the catalog grid (entry.kind) still shows the logo.
  const normalized = kind.toLowerCase().replace(/[_\s]+/g, "-");
  if (normalized !== kind) {
    const fallback = CONNECTOR_LOGOS[normalized];
    if (fallback) return fallback;
  }
  return undefined;
}
