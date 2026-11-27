import { useEffect, useId, useRef, useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { Plus } from "lucide-react";
import { api } from "./api";
import PgBouncerSettings, { SSL_MODE_OPTIONS } from "./PgBouncerSettings";
import HostMetricsSettings from "./HostMetricsSettings";
import LogSourceSettings from "./LogSourceSettings";
import BackupSourceSettings from "./BackupSourceSettings";
import CollapsibleGroup from "./CollapsibleGroup";
import { useCan } from "./CurrentUser";
import SchemaPicker from "./SchemaPicker";
import { Alert, Badge, Card, CopyButton, Field, severityMeta, useConfirm } from "./components";
import tone from "./components/tone.module.css";
import styles from "./ConnectionsScreen.module.css";

const EMPTY_FORM = {
  name: "",
  host: "",
  port: "5432",
  dbname: "",
  username: "",
  password: "",
  sslmode: "prefer",
};

// The picker's value for a saved allowlist: null (no filter) or the names.
function pickerValue(allowedSchemas) {
  return allowedSchemas && allowedSchemas.length > 0 ? allowedSchemas : null;
}

// PostgreSQL's quote_ident(): bare when it's a plain lowercase name,
// double-quoted (with "" escapes) otherwise.
function quoteIdent(name) {
  return /^[a-z_][a-z0-9_$]*$/.test(name) ? name : `"${name.replaceAll('"', '""')}"`;
}

// A dedicated monitoring role. The password stays a placeholder: DbButler
// never suggests or handles one.
function monitorRoleSql(dbname) {
  return [
    "CREATE ROLE dbbutler_monitor LOGIN PASSWORD '<choose a password>';",
    "GRANT pg_monitor TO dbbutler_monitor;",
    `GRANT CONNECT ON DATABASE ${quoteIdent(dbname)} TO dbbutler_monitor;`,
  ].join("\n");
}

function RoleSql({ sql }) {
  return (
    <div className={styles.roleSql}>
      <pre className={styles.roleSqlCode}>{sql}</pre>
      <CopyButton text={sql} />
    </div>
  );
}

// Focuses an inline editor's input when it opens (instead of autoFocus).
function useFocusWhen(active) {
  const ref = useRef(null);
  useEffect(() => {
    if (active) ref.current?.focus();
  }, [active]);
  return ref;
}

export default function ConnectionsScreen({
  targets,
  activeTargetId,
  onCreated,
  onRemoved,
  onUpdated,
  onSelect,
  loadFailed = false,
}) {
  const { t } = useTranslation("connections");
  // Connections are DbButler's own setup: only an admin adds or changes
  // them (Sprint 16). Everyone else sees the list and can switch database.
  const isAdmin = useCan("admin");
  // UX4: when the list failed to load (the shell shows the error with Try
  // again), "no databases yet" would be wrong — don't say it, and don't
  // open the Add form as if this were a fresh install.
  const [showForm, setShowForm] = useState(targets.length === 0 && !loadFailed);

  return (
    <div className={styles.screen}>
      {!isAdmin && !loadFailed && (
        <Alert tone="info" compact>
          {targets.length === 0 ? t("adminOnlyEmpty") : t("adminOnly")}
        </Alert>
      )}
      {targets.length > 0 && (
        <div className={styles.list}>
          {targets.map((target) => (
            <ConnectionCard
              key={target.id}
              target={target}
              isActive={target.id === activeTargetId}
              isAdmin={isAdmin}
              onSelect={() => onSelect(target.id)}
              onRemoved={() => onRemoved(target.id)}
              onUpdated={(updated) => onUpdated(target.id, updated)}
            />
          ))}
        </div>
      )}

      {!isAdmin ? null : showForm ? (
        <ConnectionForm
          onSaved={(created) => {
            onCreated(created);
            setShowForm(false);
          }}
          onCancel={targets.length > 0 ? () => setShowForm(false) : undefined}
        />
      ) : (
        <button type="button" className={`button-secondary ${styles.addButton}`} onClick={() => setShowForm(true)}>
          <Plus size={14} aria-hidden="true" />
          {t("addAnother")}
        </button>
      )}
    </div>
  );
}

function ConnectionForm({ onSaved, onCancel }) {
  const { t } = useTranslation("connections");
  const [form, setForm] = useState(EMPTY_FORM);
  const [allowedSchemas, setAllowedSchemas] = useState(null);
  const [testResult, setTestResult] = useState(null);
  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);

  const set = (field) => (e) => setForm({ ...form, [field]: e.target.value });

  // null (every schema) is left out of the payload: no allowlist.
  const asPayload = () => ({
    ...form,
    port: parseInt(form.port, 10) || 5432,
    allowed_schemas: allowedSchemas ?? undefined,
  });
  const noSchemas = allowedSchemas?.length === 0;
  // The schema list comes from the database these fields point at: a new
  // address or user starts the picker over (a new password just retries).
  const schemaSource = [form.host, form.port, form.dbname, form.username, form.sslmode].join("|");

  const handleTest = async () => {
    setTesting(true);
    setError(null);
    setTestResult(null);
    try {
      const result = await api.testNewConnection(asPayload());
      setTestResult(result);
    } catch (err) {
      setError(err.message);
    } finally {
      setTesting(false);
    }
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    setSaving(true);
    setError(null);
    try {
      const created = await api.createTarget(asPayload());
      onSaved(created);
    } catch (err) {
      setError(err.message);
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className={styles.formBlock}>
      {error && <Alert tone="critical">{error}</Alert>}
      <Card title={t("form.title")}>
        <form onSubmit={handleSubmit} className={styles.form}>
          <Field label={t("form.nickname")}>
            <input value={form.name} onChange={set("name")} placeholder="analytics-primary" autoComplete="off" />
          </Field>

          <div className={styles.hostRow}>
            <Field label={t("form.host")} hint={<Trans t={t} i18nKey="form.hostHint" components={{ b: <b /> }} />}>
              <input value={form.host} onChange={set("host")} placeholder="10.0.4.22" autoComplete="off" />
            </Field>
            <Field label={t("form.port")}>
              <input
                value={form.port}
                onChange={set("port")}
                placeholder="5432"
                inputMode="numeric"
                autoComplete="off"
              />
            </Field>
          </div>

          <div className={styles.pairRow}>
            <Field label={t("form.database")}>
              <input value={form.dbname} onChange={set("dbname")} placeholder="analytics" autoComplete="off" />
            </Field>
            <Field label={t("form.sslMode")}>
              <select value={form.sslmode} onChange={set("sslmode")}>
                {SSL_MODE_OPTIONS.map((mode) => (
                  <option key={mode} value={mode}>
                    {mode}
                  </option>
                ))}
              </select>
            </Field>
          </div>

          <div className={styles.pairRow}>
            <Field label={t("form.username")}>
              <input value={form.username} onChange={set("username")} placeholder="pgdba_monitor" autoComplete="off" />
            </Field>
            <Field label={t("form.password")}>
              <input type="password" value={form.password} onChange={set("password")} autoComplete="new-password" />
            </Field>
          </div>

          <Field
            label={t("form.schemas")}
            hint={t("form.schemasHint")}
            error={noSchemas ? t("picker.pickOne") : undefined}
          >
            <SchemaPicker
              key={schemaSource}
              value={allowedSchemas}
              onChange={setAllowedSchemas}
              loadSchemas={() => api.listNewConnectionSchemas(asPayload())}
            />
          </Field>

          <Alert tone="info" compact>
            <Trans t={t} i18nKey="form.rolesNote" components={{ b: <b /> }} />
          </Alert>

          <div className={styles.formActions}>
            <button type="button" className="button-primary" onClick={handleTest} disabled={testing || saving}>
              {testing ? t("testing") : t("testConnection")}
            </button>
            <button type="submit" className="button-secondary" disabled={saving || testing || noSchemas}>
              {saving ? t("common:actions.saving") : t("form.save")}
            </button>
            {onCancel && (
              <button type="button" className="button-secondary" onClick={onCancel} disabled={saving || testing}>
                {t("common:actions.cancel")}
              </button>
            )}
          </div>
        </form>
      </Card>

      {testResult && <TestResultBanner result={testResult} />}
    </div>
  );
}

function TestResultBanner({ result }) {
  const { t } = useTranslation("connections");
  if (!result.ok) {
    return <Alert tone="critical">{result.message || t("couldNotConnect")}</Alert>;
  }
  return (
    <Alert tone="healthy" title={t("connectedPg", { version: result.pg_version })}>
      <span className={styles.uptime}>{t("form.uptime", { uptime: result.uptime_human })}</span>
    </Alert>
  );
}

function ConnectionCard({ target, isActive, isAdmin, onSelect, onRemoved, onUpdated }) {
  const { t } = useTranslation("connections");
  const confirm = useConfirm();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [renaming, setRenaming] = useState(false);
  const [nameDraft, setNameDraft] = useState(target.name);
  const [updatingPassword, setUpdatingPassword] = useState(false);
  const [usernameDraft, setUsernameDraft] = useState(target.username);
  const [passwordDraft, setPasswordDraft] = useState("");
  const [editingSchemas, setEditingSchemas] = useState(false);
  const [schemasDraft, setSchemasDraft] = useState(() => pickerValue(target.allowed_schemas));

  const renameRef = useFocusWhen(renaming);
  const passwordRef = useFocusWhen(updatingPassword);
  const renameId = useId();
  const usernameId = useId();
  const passwordId = useId();
  const schemasId = useId();

  const handleSaveSchemas = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      // An empty list clears the allowlist: every schema.
      const updated = await api.updateTarget(target.id, { allowed_schemas: schemasDraft ?? [] });
      onUpdated(updated);
      setEditingSchemas(false);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const handleRetest = async () => {
    setBusy(true);
    setError(null);
    try {
      const result = await api.retestTarget(target.id);
      onUpdated({
        detected_pg_version: result.pg_version,
        last_test_ok: result.ok,
        last_test_message: result.message,
        // A failed test can't see the role: keep what was known.
        role_is_superuser: result.is_superuser ?? target.role_is_superuser,
        role_has_pg_monitor: result.has_pg_monitor ?? target.role_has_pg_monitor,
      });
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const handleRemove = async () => {
    const confirmed = await confirm({
      title: t("card.removeTitle"),
      message: t("card.removeMessage", {
        name: target.name,
        address: `${target.host}:${target.port}/${target.dbname}`,
      }),
      confirmLabel: t("card.remove"),
      tone: "danger",
    });
    if (!confirmed) return;
    setBusy(true);
    setError(null);
    try {
      await api.deleteTarget(target.id);
      onRemoved();
    } catch (err) {
      setError(err.message);
      setBusy(false);
    }
  };

  const handleTogglePaused = async () => {
    setBusy(true);
    setError(null);
    try {
      const updated = await api.updateTarget(target.id, { is_active: !target.is_active });
      onUpdated(updated);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  // Turning read-only on is always safe; turning it off re-enables every
  // write action, so it's confirmed first.
  const handleToggleReadOnly = async () => {
    if (target.read_only) {
      const confirmed = await confirm({
        title: t("card.readOnlyOffTitle"),
        message: t("card.readOnlyOffMessage", { name: target.name }),
        confirmLabel: t("card.readOnlyOffConfirm"),
        tone: "danger",
      });
      if (!confirmed) return;
    }
    setBusy(true);
    setError(null);
    try {
      const updated = await api.updateTarget(target.id, { read_only: !target.read_only });
      onUpdated(updated);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const handleSaveRename = async (e) => {
    e.preventDefault();
    if (!nameDraft.trim() || nameDraft === target.name) {
      setRenaming(false);
      setNameDraft(target.name);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const updated = await api.updateTarget(target.id, { name: nameDraft.trim() });
      onUpdated(updated);
      setRenaming(false);
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const closeLoginForm = () => {
    setUpdatingPassword(false);
    setUsernameDraft(target.username);
    setPasswordDraft("");
  };

  // Changing the user and/or the password: the backend tests the new login
  // first and keeps the old one if it fails. A blank password keeps the
  // stored one.
  const handleSaveLogin = async (e) => {
    e.preventDefault();
    const username = usernameDraft.trim();
    const changes = {};
    if (username && username !== target.username) changes.username = username;
    if (passwordDraft) changes.password = passwordDraft;
    if (Object.keys(changes).length === 0) {
      closeLoginForm();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const updated = await api.updateTarget(target.id, changes);
      onUpdated(updated);
      setUpdatingPassword(false);
      setPasswordDraft("");
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  };

  const ok = target.last_test_ok;
  const { Icon: StatusIcon } = severityMeta(ok ? "healthy" : "critical");

  return (
    <div className={styles.cardBlock}>
      {error && <Alert tone="critical">{error}</Alert>}
      <Card className={styles.connectionCard} aria-current={isActive ? "true" : undefined}>
        <div className={styles.cardHeader}>
          <div className={styles.identity}>
            {renaming ? (
              <form onSubmit={handleSaveRename} className={styles.inlineForm}>
                <label htmlFor={renameId} className="sr-only">
                  {t("card.nameLabel")}
                </label>
                <input
                  id={renameId}
                  ref={renameRef}
                  value={nameDraft}
                  onChange={(e) => setNameDraft(e.target.value)}
                  autoComplete="off"
                />
                <button type="submit" className="button-secondary button-sm" disabled={busy}>
                  {t("common:actions.save")}
                </button>
                <button
                  type="button"
                  className="button-secondary button-sm"
                  onClick={() => {
                    setRenaming(false);
                    setNameDraft(target.name);
                  }}
                  disabled={busy}
                >
                  {t("common:actions.cancel")}
                </button>
              </form>
            ) : (
              <div className={styles.nameRow}>
                <h2 className={styles.name}>{target.name}</h2>
                {isAdmin && (
                  <button
                    type="button"
                    className="button-link"
                    onClick={() => setRenaming(true)}
                    aria-label={t("card.renameAria", { name: target.name })}
                  >
                    {t("card.rename")}
                  </button>
                )}
                {!target.is_active && <Badge tone="neutral">{t("card.paused")}</Badge>}
                {target.read_only && <Badge tone="info">{t("card.readOnlyBadge")}</Badge>}
                {target.role_is_superuser && <Badge tone="attention">{t("card.superuserBadge")}</Badge>}
              </div>
            )}
            <span className={styles.address}>
              {target.username}@{target.host}:{target.port}/{target.dbname}
            </span>
          </div>

          {isActive ? (
            <Badge tone="info" className={styles.headerAction}>
              {t("card.currentlyViewing")}
            </Badge>
          ) : (
            <button
              type="button"
              className={`button-secondary button-sm ${styles.headerAction}`}
              onClick={onSelect}
            >
              {t("card.switchTo")}
              <span className="sr-only">: {target.name}</span>
            </button>
          )}
        </div>

        <div className={`${styles.status} ${ok ? tone.healthy : tone.critical}`}>
          <StatusIcon size={16} className={styles.statusIcon} aria-hidden="true" />
          <div className={styles.statusText}>
            <span className={styles.statusTitle}>
              {ok ? t("connectedPg", { version: target.detected_pg_version }) : t("common:nav.notConnected")}
            </span>
            {!ok && target.last_test_message && (
              <span className={styles.statusMessage}>{target.last_test_message}</span>
            )}
          </div>
        </div>

        {ok && target.role_is_superuser && (
          <Alert tone="attention" title={t("card.superuserTitle")}>
            <p>{t("card.superuserBody", { user: target.username })}</p>
            <RoleSql sql={monitorRoleSql(target.dbname)} />
          </Alert>
        )}
        {ok && target.role_is_superuser === false && target.role_has_pg_monitor === false && (
          <Alert tone="info" compact>
            <p>{t("card.noMonitorBody", { user: target.username })}</p>
            <RoleSql sql={`GRANT pg_monitor TO ${quoteIdent(target.username)};`} />
          </Alert>
        )}

        {updatingPassword ? (
          <form onSubmit={handleSaveLogin} className={styles.inlineForm}>
            <label htmlFor={usernameId} className="sr-only">
              {t("card.usernameLabel", { name: target.name })}
            </label>
            <input
              id={usernameId}
              ref={passwordRef}
              value={usernameDraft}
              onChange={(e) => setUsernameDraft(e.target.value)}
              placeholder={t("form.username")}
              autoComplete="off"
              className={styles.grow}
            />
            <label htmlFor={passwordId} className="sr-only">
              {t("card.newPasswordLabel", { name: target.name })}
            </label>
            <input
              id={passwordId}
              type="password"
              value={passwordDraft}
              onChange={(e) => setPasswordDraft(e.target.value)}
              placeholder={t("card.newPasswordKeep")}
              autoComplete="new-password"
              className={styles.grow}
            />
            <button
              type="submit"
              className="button-secondary"
              disabled={busy || !usernameDraft.trim() || (usernameDraft.trim() === target.username && !passwordDraft)}
            >
              {busy ? t("testing") : t("card.saveAndTest")}
            </button>
            <button type="button" className="button-secondary" onClick={closeLoginForm} disabled={busy}>
              {t("common:actions.cancel")}
            </button>
          </form>
        ) : !isAdmin ? null : (
          <div className={styles.actions}>
            <button type="button" className="button-secondary" onClick={handleRetest} disabled={busy}>
              {busy ? t("card.working") : t("testAgain")}
            </button>
            <button type="button" className="button-secondary" onClick={() => setUpdatingPassword(true)} disabled={busy}>
              {t("card.changeLogin")}
            </button>
            <button type="button" className="button-secondary" onClick={handleTogglePaused} disabled={busy}>
              {target.is_active ? t("card.pause") : t("card.resume")}
            </button>
            <button
              type="button"
              className="button-secondary"
              onClick={handleToggleReadOnly}
              disabled={busy}
              aria-pressed={Boolean(target.read_only)}
              title={t("card.readOnlyHint")}
            >
              {target.read_only ? t("card.readOnlyTurnOff") : t("card.readOnlyTurnOn")}
            </button>
            <button type="button" className="button-danger" onClick={handleRemove} disabled={busy}>
              {t("card.remove")}
            </button>
          </div>
        )}

        {editingSchemas ? (
          <form onSubmit={handleSaveSchemas} className={styles.schemasForm}>
            <label htmlFor={schemasId} className="sr-only">
              {t("card.schemasLabel", { name: target.name })}
            </label>
            <div className={styles.inlineForm}>
              <div className={styles.grow}>
                <SchemaPicker
                  id={schemasId}
                  value={schemasDraft}
                  onChange={setSchemasDraft}
                  loadSchemas={() => api.listTargetSchemas(target.id)}
                  disabled={busy}
                />
              </div>
              <button type="submit" className="button-secondary" disabled={busy || schemasDraft?.length === 0}>
                {busy ? t("common:actions.saving") : t("common:actions.save")}
              </button>
              <button
                type="button"
                className="button-secondary"
                onClick={() => {
                  setEditingSchemas(false);
                  setSchemasDraft(pickerValue(target.allowed_schemas));
                }}
                disabled={busy}
              >
                {t("common:actions.cancel")}
              </button>
            </div>
            {schemasDraft?.length === 0 && (
              <span className={styles.schemasError} role="alert">
                {t("picker.pickOne")}
              </span>
            )}
          </form>
        ) : (
          <div className={styles.schemasRow}>
            <span className={styles.schemas}>
              {target.allowed_schemas && target.allowed_schemas.length > 0
                ? t("card.watching", { schemas: target.allowed_schemas.join(", ") })
                : t("card.watchingAll")}
            </span>
            {isAdmin && (
              <button
                type="button"
                className="button-link"
                onClick={() => setEditingSchemas(true)}
                title={t("card.editSchemasTitle")}
                aria-label={t("card.editSchemasAria", { name: target.name })}
              >
                {t("card.edit")}
              </button>
            )}
          </div>
        )}
      </Card>

      {isAdmin && (
        <>
          <CollapsibleGroup label={t("card.pgbouncerGroup")} defaultExpanded={false}>
            <PgBouncerSettings targetId={target.id} targetName={target.name} />
          </CollapsibleGroup>

          <CollapsibleGroup label={t("host.group")} defaultExpanded={false}>
            <HostMetricsSettings targetId={target.id} />
          </CollapsibleGroup>

          <CollapsibleGroup label={t("logs.group")} defaultExpanded={false}>
            <LogSourceSettings targetId={target.id} />
          </CollapsibleGroup>

          <CollapsibleGroup label={t("backup.group")} defaultExpanded={false}>
            <BackupSourceSettings targetId={target.id} />
          </CollapsibleGroup>
        </>
      )}
    </div>
  );
}
