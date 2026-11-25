import { useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./api";
import { targetKey } from "./queryClient";
import { formatRelativeTime } from "./format";
import { Alert, Field, Skeleton, severityMeta, useConfirm } from "./components";
import tone from "./components/tone.module.css";
import styles from "./PgBouncerSettings.module.css";

// Sprint 14: where this database's host metrics come from — a node_exporter
// on the database server, scraped directly, or a Prometheus inside the
// customer's network that already scrapes one (backend
// routers/host_metrics.py). Optional; most of DbButler works without it.
// Nothing here ever talks to a cloud service.
export default function HostMetricsSettings({ targetId }) {
  const { t } = useTranslation("connections");
  const queryClient = useQueryClient();
  const queryKey = targetKey(targetId, "host-source");
  const [editing, setEditing] = useState(false);

  // data: null = not configured, otherwise the saved source.
  const { data: source, error, isPending } = useQuery({
    queryKey,
    queryFn: ({ signal }) => api.getHostSource(targetId, { signal }),
  });

  const reload = () => {
    setEditing(false);
    queryClient.invalidateQueries({ queryKey });
  };

  return (
    <div className={styles.root}>
      <h3 className={styles.title}>{t("host.title")}</h3>
      <p className={styles.description}>
        <Trans t={t} i18nKey="host.description" components={{ b: <b /> }} />
      </p>
      {error && (
        <Alert tone="critical" compact>
          {error.message}
        </Alert>
      )}
      {isPending ? (
        <Skeleton lines={2} label={t("host.loading")} />
      ) : source === null || editing ? (
        <HostSourceForm
          targetId={targetId}
          source={source}
          onSaved={reload}
          onCancel={source ? () => setEditing(false) : null}
        />
      ) : source ? (
        <HostSourceStatus targetId={targetId} source={source} onEdit={() => setEditing(true)} onRemoved={reload} />
      ) : null}
    </div>
  );
}

function HostSourceForm({ targetId, source, onSaved, onCancel }) {
  const { t } = useTranslation("connections");
  const [form, setForm] = useState({
    kind: source?.kind ?? "node_exporter",
    url: source?.url ?? "",
    instance: source?.instance ?? "",
    mountpoint: source?.mountpoint ?? "",
    token: "",
  });
  const [testResult, setTestResult] = useState(null);
  const [busy, setBusy] = useState(null); // "test" | "save" | null
  const [error, setError] = useState(null);

  const set = (field) => (e) => setForm({ ...form, [field]: e.target.value });
  // A blank token keeps the saved one (the backend drops it if the URL changes).
  const asPayload = () => ({
    kind: form.kind,
    url: form.url,
    instance: form.kind === "prometheus" ? form.instance : null,
    mountpoint: form.mountpoint || null,
    token: form.token === "" ? null : form.token,
  });

  const run = async (kind, action) => {
    setBusy(kind);
    setError(null);
    try {
      await action();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(null);
    }
  };

  const handleTest = () =>
    run("test", async () => {
      setTestResult(null);
      setTestResult(await api.testHostSource(targetId, asPayload()));
    });

  const handleSubmit = (e) => {
    e.preventDefault();
    run("save", async () => {
      await api.saveHostSource(targetId, asPayload());
      onSaved();
    });
  };

  const isPrometheus = form.kind === "prometheus";

  return (
    <form onSubmit={handleSubmit} className={styles.form}>
      {error && (
        <Alert tone="critical" compact>
          {error}
        </Alert>
      )}
      <Field label={t("host.kind")}>
        <select value={form.kind} onChange={set("kind")}>
          <option value="node_exporter">{t("host.kindNodeExporter")}</option>
          <option value="prometheus">{t("host.kindPrometheus")}</option>
        </select>
      </Field>
      <div className={styles.hostRow}>
        <Field label={isPrometheus ? t("host.urlPrometheus") : t("host.urlNodeExporter")}>
          <input
            value={form.url}
            onChange={set("url")}
            placeholder={isPrometheus ? "http://prometheus.internal:9090" : "http://10.0.4.22:9100/metrics"}
            autoComplete="off"
          />
        </Field>
        {isPrometheus && (
          <Field label={t("host.instance")} hint={t("host.instanceHint")}>
            <input value={form.instance} onChange={set("instance")} placeholder="db1:9100" autoComplete="off" />
          </Field>
        )}
      </div>
      <div className={styles.hostRow}>
        <Field label={t("host.mountpoint")} hint={t("host.mountpointHint")}>
          <input value={form.mountpoint} onChange={set("mountpoint")} placeholder="/var/lib/postgresql" autoComplete="off" />
        </Field>
        <Field label={t("host.token")}>
          <input
            type="password"
            value={form.token}
            onChange={set("token")}
            placeholder={source?.has_token ? t("host.tokenKeep") : ""}
            autoComplete="new-password"
          />
        </Field>
      </div>
      <div className={styles.actions}>
        <button type="button" className="button-secondary" onClick={handleTest} disabled={busy !== null}>
          {busy === "test" ? t("testing") : t("host.test")}
        </button>
        <button type="submit" className="button-primary" disabled={busy !== null}>
          {busy === "save" ? t("common:actions.saving") : t("common:actions.save")}
        </button>
        {onCancel && (
          <button type="button" className="button-secondary" onClick={onCancel} disabled={busy !== null}>
            {t("common:actions.cancel")}
          </button>
        )}
      </div>
      {testResult && (
        <Alert tone={testResult.ok ? "healthy" : "critical"} compact>
          {testResult.ok ? t("host.testOk", { summary: testResult.summary }) : testResult.message}
        </Alert>
      )}
    </form>
  );
}

function HostSourceStatus({ targetId, source, onEdit, onRemoved }) {
  const { t } = useTranslation("connections");
  const confirm = useConfirm();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const ok = source.last_test_ok;
  const { Icon } = severityMeta(ok ? "healthy" : ok === false ? "critical" : "unknown");
  const toneClass = ok ? tone.healthy : ok === false ? tone.critical : tone.unknown;

  const handleRemove = async () => {
    const confirmed = await confirm({
      title: t("host.removeTitle"),
      message: t("host.removeMessage", { url: source.url }),
      confirmLabel: t("common:actions.remove"),
      tone: "danger",
    });
    if (!confirmed) return;
    setBusy(true);
    setError(null);
    try {
      await api.deleteHostSource(targetId);
      onRemoved();
    } catch (err) {
      setError(err.message);
      setBusy(false);
    }
  };

  return (
    <div className={styles.statusBlock}>
      {error && (
        <Alert tone="critical" compact>
          {error}
        </Alert>
      )}
      <div className={`${styles.status} ${toneClass}`}>
        <Icon size={16} className={styles.statusIcon} aria-hidden="true" />
        <div className={styles.statusText}>
          <span className={styles.statusTitle}>
            {source.kind === "prometheus" ? `${source.url} · ${source.instance}` : source.url}
          </span>
          <span className={styles.statusMessage}>
            {source.last_test_at
              ? t("host.lastReading", { time: formatRelativeTime(source.last_test_at) })
              : t("host.noReading")}
            {source.mountpoint ? ` · ${source.mountpoint}` : ""}
          </span>
          {ok === false && source.last_test_message && (
            <span className={styles.statusMessage}>{source.last_test_message}</span>
          )}
        </div>
      </div>
      <div className={styles.actions}>
        <button type="button" className="button-secondary" onClick={onEdit} disabled={busy}>
          {t("host.edit")}
        </button>
        <button type="button" className="button-danger" onClick={handleRemove} disabled={busy}>
          {t("common:actions.remove")}
        </button>
      </div>
    </div>
  );
}
