import { Tooltip } from "antd";
import { MessageSquare } from "lucide-react";
import { useTranslation } from "react-i18next";
import { sessionChannel } from "../../../utils/sessionChannel";
import expertIcon from "../../../assets/channels/octop.svg";

interface SessionChannelIconProps {
  channelType: string;
  size?: number;
  className?: string;
  /** Show channel name on hover (session list / title bar). */
  withTooltip?: boolean;
}

/** Channel glyph matching the chat history rail (dashboard → MessageSquare). */
export default function SessionChannelIcon({
  channelType,
  size = 12,
  className,
  withTooltip = true,
}: SessionChannelIconProps) {
  const { t } = useTranslation();

  if (channelType === "dashboard") {
    return (
      <MessageSquare
        size={size}
        className={className}
        strokeWidth={1.75}
        aria-hidden
      />
    );
  }

  const { label, icon } = sessionChannel(channelType, t);
  const img = (
    <img
      src={icon ?? expertIcon}
      alt=""
      className={className}
      style={{
        width: size,
        height: size,
        objectFit: "contain",
        display: "block",
      }}
      aria-label={label}
    />
  );

  if (!withTooltip) return img;
  return (
    <Tooltip title={label} mouseEnterDelay={0.35}>
      {img}
    </Tooltip>
  );
}
