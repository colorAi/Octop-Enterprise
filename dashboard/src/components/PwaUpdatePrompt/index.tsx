import { Alert, Button, Space } from "antd";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { isCompanyDesktop } from "../../api/desktopRuntime";
import { applyUpdate, dismissUpdate, subscribeUpdateReady } from "../../pwa";

export default function PwaUpdatePrompt() {
  const { t } = useTranslation();
  const [visible, setVisible] = useState(false);
  const desktop = isCompanyDesktop();
  useEffect(() => {
    if (!desktop) return subscribeUpdateReady(() => setVisible(true));
  }, [desktop]);
  if (desktop || !visible) return null;
  return (
    <Alert
      banner
      type="info"
      message={t("pwa.updateReady")}
      action={
        <Space>
          <Button
            size="small"
            type="primary"
            onClick={() => void applyUpdate()}
          >
            {t("pwa.updateNow")}
          </Button>
          <Button
            size="small"
            onClick={() => {
              dismissUpdate();
              setVisible(false);
            }}
          >
            {t("pwa.later")}
          </Button>
        </Space>
      }
    />
  );
}
