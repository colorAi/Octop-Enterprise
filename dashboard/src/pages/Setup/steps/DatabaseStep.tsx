import { useEffect, useState } from "react";
import {
  Form,
  Input,
  Button,
  Alert,
  Typography,
  InputNumber,
  Space,
} from "antd";
import { useTranslation } from "react-i18next";

import { authApi } from "../../../api/modules/auth";
import { wizardApi, type DatabaseSetupBody } from "../wizardClient";
import { apiErrorMessage } from "../../../utils/apiError";

const { Text } = Typography;

interface Props {
  onContinue: () => void;
  onBack?: () => void;
}

export default function DatabaseStep({ onContinue, onBack }: Props) {
  const { t } = useTranslation();
  const [form] = Form.useForm<DatabaseSetupBody>();
  const [testing, setTesting] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [testedOk, setTestedOk] = useState(false);
  const [alreadyBound, setAlreadyBound] = useState(false);
  const [boundDriver, setBoundDriver] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [testMsg, setTestMsg] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    authApi
      .getAuthStatus()
      .then((s) => {
        if (cancelled) return;
        if (s.database_bound) {
          setAlreadyBound(true);
          setBoundDriver(s.database_driver ?? null);
        }
      })
      .catch(() => {
        /* status optional for continue path */
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const resetProbeState = () => {
    setTestedOk(false);
    setTestMsg(null);
    setError(null);
  };

  const buildPostgresBody = (values: DatabaseSetupBody): DatabaseSetupBody => ({
    driver: "postgresql",
    host: values.host?.trim() || "127.0.0.1",
    port: values.port ?? 5432,
    database: values.database?.trim() || "octop",
    user: values.user?.trim() || "octop",
    password: values.password || undefined,
  });

  const applyAndContinue = async (body: DatabaseSetupBody) => {
    await wizardApi.applyDatabase(body);
    onContinue();
  };

  const onTestPostgres = async () => {
    setError(null);
    setTestMsg(null);
    setTesting(true);
    try {
      const values = await form.validateFields([
        "host",
        "port",
        "database",
        "user",
        "password",
      ]);
      await wizardApi.testDatabase(buildPostgresBody(values));
      setTestedOk(true);
      setTestMsg(t("wizard.database.testOk"));
    } catch (e) {
      setTestedOk(false);
      setError(apiErrorMessage(e, t("wizard.database.testFailed"), t));
    } finally {
      setTesting(false);
    }
  };

  const onContinuePostgres = async () => {
    if (alreadyBound) return onContinue();
    setError(null);
    setSubmitting(true);
    try {
      const values = await form.validateFields([
        "host",
        "port",
        "database",
        "user",
        "password",
      ]);
      const body = buildPostgresBody(values);
      if (!testedOk) {
        await wizardApi.testDatabase(body);
        setTestedOk(true);
      }
      await applyAndContinue(body);
    } catch (e) {
      setError(apiErrorMessage(e, t("wizard.database.applyFailed"), t));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <>
      <div style={{ marginBottom: 20 }}>
        <div
          style={{
            fontSize: 16,
            fontWeight: 600,
            color: "var(--fn-text-primary)",
            marginBottom: 4,
          }}
        >
          {t("wizard.stepDatabase")}
        </div>
        <Text type="secondary" style={{ fontSize: 13 }}>
          {t("wizard.database.hint")}
        </Text>
      </div>

      {alreadyBound ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 16 }}
          message={t("wizard.database.alreadyBound", {
            driver: boundDriver || "PostgreSQL",
          })}
        />
      ) : null}

      <Form
        form={form}
        layout="vertical"
        initialValues={{
          host: "127.0.0.1",
          port: 5432,
          database: "octop",
          user: "octop",
        }}
      >
        {!alreadyBound && (
          <>
            <Form.Item
              label={t("wizard.database.host")}
              name="host"
              rules={[
                { required: true, message: t("wizard.database.hostRequired") },
              ]}
            >
              <Input onChange={resetProbeState} />
            </Form.Item>
            <Form.Item label={t("wizard.database.port")} name="port">
              <InputNumber
                min={1}
                max={65535}
                style={{ width: "100%" }}
                onChange={resetProbeState}
              />
            </Form.Item>
            <Form.Item
              label={t("wizard.database.name")}
              name="database"
              rules={[
                {
                  required: true,
                  message: t("wizard.database.nameRequired"),
                },
              ]}
            >
              <Input onChange={resetProbeState} />
            </Form.Item>
            <Form.Item
              label={t("wizard.database.user")}
              name="user"
              rules={[
                { required: true, message: t("wizard.database.userRequired") },
              ]}
            >
              <Input onChange={resetProbeState} />
            </Form.Item>
            <Form.Item label={t("wizard.database.password")} name="password">
              <Input.Password onChange={resetProbeState} />
            </Form.Item>

            <Space wrap>
              <Button onClick={() => void onTestPostgres()} loading={testing}>
                {t("wizard.database.test")}
              </Button>
            </Space>
          </>
        )}

        {error && (
          <Alert
            type="error"
            showIcon
            style={{ marginBottom: 16 }}
            message={error}
          />
        )}
        {testMsg && (
          <Alert
            type="success"
            showIcon
            style={{ marginBottom: 16 }}
            message={testMsg}
          />
        )}

        <Space style={{ width: "100%", justifyContent: "space-between" }}>
          {onBack ? (
            <Button onClick={onBack}>{t("wizard.back")}</Button>
          ) : (
            <span />
          )}
          <Button
            type="primary"
            loading={submitting}
            onClick={() => void onContinuePostgres()}
          >
            {t("wizard.database.continue")}
          </Button>
        </Space>
      </Form>
    </>
  );
}
