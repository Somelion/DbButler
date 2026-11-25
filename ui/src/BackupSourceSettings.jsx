import { useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./api";
import { targetKey } from "./queryClient";
import { formatRelativeTime } from "./format";
import { Alert, Field, Skeleton, severityMeta, useConfirm } from "./components";
import tone from "./components/tone.module.css";
import styles from "./PgBouncerSettings.module.css";

// Sprint 15: the backup tool's exporter for this database — pgBackRest or
// WAL-G, scraped directly or through a Prometheus in the customer's
// network (backend routers/backup_source.py). The Dashboard's Backup & WAL
// tile then shows the last good backup and turns red past the limit.
export default function BackupSourceSettings({ targetId }) {
  const { t } = useTranslation("connections");
  const queryClient = useQueryClient();
  const queryKey = targetKey(targetId, "backup-source");
  const [editing, setEditing] = useState(false);

  const { data: source, error, isPending } = useQuery({
    queryKey,
    queryFn: ({ signal }) => api.getBackupSource(targetId, { signal }),
  });

  const reload = () => {
    setEditing(false);
    queryClient.invalidateQueries({ queryKey });
  };

  return (
    <div className={styles.root}>
      <h3 className={styles.title}>{t("backup.title")}</h3>
      <p className={styles.description}>
        <Trans t={t} i18nKey="backup.description" components={{ b: <b /> }} />
      </p>
      {error && (
        <Alert tone="critical" compact>
          {error.message}
        </Alert>
      )}
      {isPending ? (
        <Skeleton lines={2} label={t("backup.loading")} />
      ) : source === null || editing ? (
        <BackupSourceForm
          targetId={targetId}
          source={source}
          onSaved={reload}
          onCancel={source ? () => setEditing(false) : null}
        />
      ) : source ? (
        <BackupSourceStatus targetId={targetId} source={source} onEdit={() => setEditing(true)} onRemoved={reload} />
      ) : null}
    </div>
  );
}

function BackupSourceForm({ targetId, source, onSaved, onCancel }) {
  const { t } = useTranslation("connections");
  const [form, setForm] = useState({
    tool: source?.tool ?? "pgbackrest",
    kind: source?.kind ?? "exporter",
    url: source?.url ?? "",
    instance: source?.instance ?? "",
    stanza: source?.stanza ?? "",
    max_age_hours: String(source?.max_age_hours ?? 36),
    token: "",
  });
  const [testResult, setTestResult] = useState(null);
  const [busy, setBusy] = useState(null);
  const [error, setError] = useState(null);

  const set = (field) => (e) => setForm({ ...form, [field]: e.target.value });
  const asPayload = () => ({
    tool: form.tool,
    kind: form.kind,
    url: form.url,
    instance: form.kind === "prometheus" ? form.instance : null,
    stanza: form.tool === "pgbackrest" ? form.stanza || null : null,
    max_age_hours: Number(form.max_age_hours) || 36,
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
      setTestResult(await api.testBackupSource(targetId, asPayload()));
    });

  const handleSubmit = (e) => {
    e.preventDefault();
    run("save", async () => {
      await api.saveBackupSource(targetId, asPayload());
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
      <div className={styles.hostRow}>
        <Field label={t("backup.tool")}>
          <select value={form.tool} onChange={set("tool")}>
            <option value="pgbackrest">pgBackRest</option>
            <option value="walg">WAL-G</option>
          </select>
        </Field>
        <Field label={t("backup.kind")}>
          <select value={form.kind} onChange={set("kind")}>
            <option value="exporter">{t("backup.kindExporter")}</option>
            <option value="prometheus">{t("backup.kindPrometheus")}</option>
          </select>
        </Field>
      </div>
      <div className={styles.hostRow}>
        <Field label={isPrometheus ? t("backup.urlPrometheus") : t("backup.urlExporter")}>
          <input
            value={form.url}
            onChange={set("url")}
            placeholder={isPrometheus ? "http://prometheus.internal:9090" : "http://backup1:9854/metrics"}
            autoComplete="off"
          />
        </Field>
        {isPrometheus && (
          <Field label={t("backup.instance")} hint={t("backup.instanceHint")}>
            <input value={form.instance} onChange={set("instance")} placeholder="backup1:9854" autoComplete="off" />
          </Field>
        )}
      </div>
      <div className={styles.hostRow}>
        {form.tool === "pgbackrest" && (
          <Field label={t("backup.stanza")} hint={t("backup.stanzaHint")}>
            <input value={form.stanza} onChange={set("stanza")} placeholder="main" autoComplete="off" />
          </Field>
        )}
        <Field label={t("backup.maxAge")} hint={t("backup.maxAgeHint")}>
          <input type="number" min={1} max={1440} value={form.max_age_hours} onChange={set("max_age_hours")} />
        </Field>
        <Field label={t("backup.token")}>
          <input
            type="password"
            value={form.token}
            onChange={set("token")}
            placeholder={source?.has_token ? t("backup.tokenKeep") : ""}
            autoComplete="new-password"
          />
        </Field>
      </div>
      <div className={styles.actions}>
        <button type="button" className="button-secondary" onClick={handleTest} disabled={busy !== null}>
          {busy === "test" ? t("testing") : t("backup.test")}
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
          {testResult.ok ? t("backup.testOk", { summary: testResult.summary }) : testResult.message}
        </Alert>
      )}
    </form>
  );
}

function BackupSourceStatus({ targetId, source, onEdit, onRemoved }) {
  const { t } = useTranslation("connections");
  const confirm = useConfirm();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const ok = source.last_test_ok;
  const { Icon } = severityMeta(ok ? "healthy" : ok === false ? "critical" : "unknown");
  const toneClass = ok ? tone.healthy : ok === false ? tone.critical : tone.unknown;
  const status = source.last_status;
  const lastGood = [status?.last_full_at, status?.last_diff_at].filter(Boolean).sort().at(-1);

  const handleRemove = async () => {
    const confirmed = await confirm({
      title: t("backup.removeTitle"),
      message: t("backup.removeMessage", { url: source.url }),
      confirmLabel: t("common:actions.remove"),
      tone: "danger",
    });
    if (!confirmed) return;
    setBusy(true);
    setError(null);
    try {
      await api.deleteBackupSource(targetId);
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
            {source.tool === "pgbackrest" ? "pgBackRest" : "WAL-G"} ·{" "}
            {source.kind === "prometheus" ? `${source.url} · ${source.instance}` : source.url}
          </span>
          <span className={styles.statusMessage}>
            {lastGood
              ? t("backup.lastGood", { time: formatRelativeTime(lastGood), hours: source.max_age_hours })
              : t("backup.noBackup", { hours: source.max_age_hours })}
            {source.last_test_at ? ` · ${t("backup.lastRead", { time: formatRelativeTime(source.last_test_at) })}` : ""}
          </span>
          {ok === false && source.last_test_message && (
            <span className={styles.statusMessage}>{source.last_test_message}</span>
          )}
        </div>
      </div>
      <div className={styles.actions}>
        <button type="button" className="button-secondary" onClick={onEdit} disabled={busy}>
          {t("backup.edit")}
        </button>
        <button type="button" className="button-danger" onClick={handleRemove} disabled={busy}>
          {t("common:actions.remove")}
        </button>
      </div>
    </div>
  );
}
