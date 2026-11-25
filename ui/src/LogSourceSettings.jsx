import { useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./api";
import { targetKey } from "./queryClient";
import { formatRelativeTime } from "./format";
import { Alert, Field, Skeleton, severityMeta, useConfirm } from "./components";
import tone from "./components/tone.module.css";
import styles from "./PgBouncerSettings.module.css";

// Sprint 15: where this database's server log is read from — a log
// directory mounted read-only into DbButler (under /pglogs), or the
// server's current log file over SQL (pg_read_binary_file). Events land on
// the Time Machine's "Server log" lane with their literals masked (backend
// app/server_logs.py). A one-off file can be uploaded on the Time Machine
// instead.
export default function LogSourceSettings({ targetId }) {
  const { t } = useTranslation("connections");
  const queryClient = useQueryClient();
  const queryKey = targetKey(targetId, "log-source");
  const [editing, setEditing] = useState(false);

  const { data: source, error, isPending } = useQuery({
    queryKey,
    queryFn: ({ signal }) => api.getLogSource(targetId, { signal }),
  });

  const reload = () => {
    setEditing(false);
    queryClient.invalidateQueries({ queryKey });
  };

  return (
    <div className={styles.root}>
      <h3 className={styles.title}>{t("logs.title")}</h3>
      <p className={styles.description}>
        <Trans t={t} i18nKey="logs.description" components={{ b: <b /> }} />
      </p>
      {error && (
        <Alert tone="critical" compact>
          {error.message}
        </Alert>
      )}
      {isPending ? (
        <Skeleton lines={2} label={t("logs.loading")} />
      ) : source === null || editing ? (
        <LogSourceForm
          targetId={targetId}
          source={source}
          onSaved={reload}
          onCancel={source ? () => setEditing(false) : null}
        />
      ) : source ? (
        <LogSourceStatus targetId={targetId} source={source} onEdit={() => setEditing(true)} onRemoved={reload} />
      ) : null}
    </div>
  );
}

function LogSourceForm({ targetId, source, onSaved, onCancel }) {
  const { t } = useTranslation("connections");
  const [form, setForm] = useState({
    kind: source?.kind ?? "directory",
    format: source?.format ?? "jsonlog",
    path: source?.path ?? "/pglogs/",
  });
  const [testResult, setTestResult] = useState(null);
  const [busy, setBusy] = useState(null);
  const [error, setError] = useState(null);

  const set = (field) => (e) => setForm({ ...form, [field]: e.target.value });
  const asPayload = () => ({
    kind: form.kind,
    format: form.format,
    path: form.kind === "directory" ? form.path : null,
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
      setTestResult(await api.testLogSource(targetId, asPayload()));
    });

  const handleSubmit = (e) => {
    e.preventDefault();
    run("save", async () => {
      await api.saveLogSource(targetId, asPayload());
      onSaved();
    });
  };

  const isDirectory = form.kind === "directory";

  return (
    <form onSubmit={handleSubmit} className={styles.form}>
      {error && (
        <Alert tone="critical" compact>
          {error}
        </Alert>
      )}
      <div className={styles.hostRow}>
        <Field label={t("logs.kind")}>
          <select value={form.kind} onChange={set("kind")}>
            <option value="directory">{t("logs.kindDirectory")}</option>
            <option value="pg_read_file">{t("logs.kindSql")}</option>
          </select>
        </Field>
        <Field label={t("logs.format")} hint={t("logs.formatHint")}>
          <select value={form.format} onChange={set("format")}>
            <option value="jsonlog">jsonlog</option>
            <option value="csvlog">csvlog</option>
          </select>
        </Field>
      </div>
      {isDirectory ? (
        <Field label={t("logs.path")} hint={t("logs.pathHint")}>
          <input value={form.path} onChange={set("path")} placeholder="/pglogs/db1" autoComplete="off" />
        </Field>
      ) : (
        <p className={styles.description}>{t("logs.sqlHint")}</p>
      )}
      <div className={styles.actions}>
        <button type="button" className="button-secondary" onClick={handleTest} disabled={busy !== null}>
          {busy === "test" ? t("testing") : t("logs.test")}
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
          {testResult.ok ? t("logs.testOk", { summary: testResult.summary }) : testResult.message}
        </Alert>
      )}
    </form>
  );
}

function LogSourceStatus({ targetId, source, onEdit, onRemoved }) {
  const { t } = useTranslation("connections");
  const confirm = useConfirm();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const ok = source.last_read_ok;
  const { Icon } = severityMeta(ok ? "healthy" : ok === false ? "critical" : "unknown");
  const toneClass = ok ? tone.healthy : ok === false ? tone.critical : tone.unknown;
  const where = source.kind === "directory" ? source.path : t("logs.kindSql");

  const handleRemove = async () => {
    const confirmed = await confirm({
      title: t("logs.removeTitle"),
      message: t("logs.removeMessage"),
      confirmLabel: t("common:actions.remove"),
      tone: "danger",
    });
    if (!confirmed) return;
    setBusy(true);
    setError(null);
    try {
      await api.deleteLogSource(targetId);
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
            {where} · {source.format}
          </span>
          <span className={styles.statusMessage}>
            {source.last_read_at
              ? t("logs.lastRead", { time: formatRelativeTime(source.last_read_at) })
              : t("logs.noRead")}
            {source.cursor_file ? ` · ${source.cursor_file}` : ""}
          </span>
          {source.last_read_message && <span className={styles.statusMessage}>{source.last_read_message}</span>}
        </div>
      </div>
      <div className={styles.actions}>
        <button type="button" className="button-secondary" onClick={onEdit} disabled={busy}>
          {t("logs.edit")}
        </button>
        <button type="button" className="button-danger" onClick={handleRemove} disabled={busy}>
          {t("common:actions.remove")}
        </button>
      </div>
    </div>
  );
}
