import { useEffect, useId, useRef, useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { ChevronRight, Plus } from "lucide-react";
import { api } from "./api";
import PgBouncerSettings, { SSL_MODE_OPTIONS } from "./PgBouncerSettings";
import HostMetricsSettings from "./HostMetricsSettings";
import LogSourceSettings from "./LogSourceSettings";
import BackupSourceSettings from "./BackupSourceSettings";
import CollapsibleGroup from "./CollapsibleGroup";
import { useCan } from "./CurrentUser";
import SchemaPicker from "./SchemaPicker";
import { Alert, Badge, Card, CopyButton, Field, severityMeta, useConfirm, useToast } from "./components";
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

// The edit form's starting values: the saved connection, password blank
// (blank keeps the stored one).
function formFromTarget(target) {
  return {
    name: target.name,
    host: target.host,
    port: String(target.port),
    dbname: target.dbname,
    username: target.username,
    password: "",
    sslmode: target.sslmode || "prefer",
  };
}

function sameSchemas(a, b) {
  const left = a ?? [];
  const right = b ?? [];
  return left.length === right.length && left.every((name) => right.includes(name));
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

// Every connection check (new, edit, Test again) reports in the same
// bottom-right toast.
function useConnectionToast() {
  const { t } = useTranslation("connections");
  const toast = useToast();
  return {
    connected: (result, title) =>
      toast(
        result.uptime_human
          ? `${t("connectedPg", { version: result.pg_version })} · ${t("form.uptime", { uptime: result.uptime_human })}`
          : t("connectedPg", { version: result.pg_version }),
        { tone: "healthy", title }
      ),
    failed: (message) => toast(message || t("couldNotConnect"), { tone: "critical", title: t("couldNotConnect") }),
    saved: (message) => toast(message, { tone: "healthy" }),
    error: (message) => toast(message, { tone: "critical" }),
  };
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
  // "Add another connection" opens the form at the bottom of the list, so
  // scroll it into view (only on that click, not on a fresh install).
  const [scrollToForm, setScrollToForm] = useState(false);
  const formRef = useRef(null);

  useEffect(() => {
    if (!scrollToForm || !formRef.current) return;
    formRef.current.scrollIntoView({ behavior: "smooth", block: "end" });
    formRef.current.querySelector("input")?.focus({ preventScroll: true });
    setScrollToForm(false);
  }, [scrollToForm]);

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
        <div ref={formRef} className={styles.formBlock}>
          <ConnectionForm
            onSaved={(created) => {
              onCreated(created);
              setShowForm(false);
            }}
            onCancel={targets.length > 0 ? () => setShowForm(false) : undefined}
          />
        </div>
      ) : (
        <button
          type="button"
          className={`button-secondary ${styles.addButton}`}
          onClick={() => {
            setShowForm(true);
            setScrollToForm(true);
          }}
        >
          <Plus size={14} aria-hidden="true" />
          {t("addAnother")}
        </button>
      )}
    </div>
  );
}

// The fields of a connection, shared by the new-connection and the edit
// forms. `editing`: the password may stay blank (keeps the stored one).
function ConnectionFields({ form, onField, editing = false, schemas, onSchemasChange, loadSchemas, schemaSource }) {
  const { t } = useTranslation("connections");
  const set = (field) => (e) => onField(field, e.target.value);
  const noSchemas = schemas?.length === 0;
  return (
    <>
      <Field label={t("form.nickname")}>
        <input value={form.name} onChange={set("name")} placeholder="analytics-primary" autoComplete="off" />
      </Field>

      <div className={styles.hostRow}>
        <Field label={t("form.host")} hint={<Trans t={t} i18nKey="form.hostHint" components={{ b: <b /> }} />}>
          <input value={form.host} onChange={set("host")} placeholder="10.0.4.22" autoComplete="off" />
        </Field>
        <Field label={t("form.port")}>
          <input value={form.port} onChange={set("port")} placeholder="5432" inputMode="numeric" autoComplete="off" />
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
          <input
            type="password"
            value={form.password}
            onChange={set("password")}
            placeholder={editing ? t("card.newPasswordKeep") : undefined}
            autoComplete="new-password"
          />
        </Field>
      </div>

      <Field label={t("form.schemas")} hint={t("form.schemasHint")} error={noSchemas ? t("picker.pickOne") : undefined}>
        <SchemaPicker key={schemaSource} value={schemas} onChange={onSchemasChange} loadSchemas={loadSchemas} />
      </Field>
    </>
  );
}

function ConnectionForm({ onSaved, onCancel }) {
  const { t } = useTranslation("connections");
  const notify = useConnectionToast();
  const [form, setForm] = useState(EMPTY_FORM);
  const [allowedSchemas, setAllowedSchemas] = useState(null);
  const [busy, setBusy] = useState(false);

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

  // One click: check the connection, and save it only when it works.
  const handleSubmit = async (e) => {
    e.preventDefault();
    setBusy(true);
    try {
      const payload = asPayload();
      const result = await api.testNewConnection(payload);
      if (!result.ok) {
        notify.failed(result.message);
        return;
      }
      const created = await api.createTarget(payload);
      notify.connected(result, t("form.savedToast", { name: created.name }));
      onSaved(created);
    } catch (err) {
      notify.error(err.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card title={t("form.title")}>
      <form onSubmit={handleSubmit} className={styles.form}>
        <ConnectionFields
          form={form}
          onField={(field, value) => setForm((prev) => ({ ...prev, [field]: value }))}
          schemas={allowedSchemas}
          onSchemasChange={setAllowedSchemas}
          loadSchemas={() => api.listNewConnectionSchemas(asPayload())}
          schemaSource={schemaSource}
        />

        <Alert tone="info" compact>
          <Trans t={t} i18nKey="form.rolesNote" components={{ b: <b /> }} />
        </Alert>

        <div className={styles.formActions}>
          <button type="submit" className="button-primary" disabled={busy || noSchemas}>
            {busy ? t("checking") : t("form.checkAndSave")}
          </button>
          {onCancel && (
            <button type="button" className="button-secondary" onClick={onCancel} disabled={busy}>
              {t("common:actions.cancel")}
            </button>
          )}
        </div>
      </form>
    </Card>
  );
}

// Edits every field of a saved connection. The backend checks a changed
// address or login before saving it, and keeps the working one otherwise.
function EditConnectionForm({ target, onSaved, onCancel }) {
  const { t } = useTranslation("connections");
  const notify = useConnectionToast();
  const [form, setForm] = useState(() => formFromTarget(target));
  const [schemas, setSchemas] = useState(() => pickerValue(target.allowed_schemas));
  const [busy, setBusy] = useState(false);

  const port = parseInt(form.port, 10) || target.port;
  const addressChanged =
    form.host.trim() !== target.host ||
    port !== target.port ||
    form.dbname.trim() !== target.dbname ||
    form.username.trim() !== target.username ||
    form.sslmode !== target.sslmode;
  const schemaSource = [form.host, form.port, form.dbname, form.username, form.sslmode].join("|");
  // The schema list is read through the saved connection, unless the
  // address changed and a password is given to reach the new one.
  const loadSchemas = () =>
    addressChanged && form.password
      ? api.listNewConnectionSchemas({ ...form, port })
      : api.listTargetSchemas(target.id);

  const handleSubmit = async (e) => {
    e.preventDefault();
    const changes = {};
    if (form.name.trim() && form.name.trim() !== target.name) changes.name = form.name.trim();
    if (form.host.trim() !== target.host) changes.host = form.host.trim();
    if (port !== target.port) changes.port = port;
    if (form.dbname.trim() !== target.dbname) changes.dbname = form.dbname.trim();
    if (form.sslmode !== target.sslmode) changes.sslmode = form.sslmode;
    if (form.username.trim() !== target.username) changes.username = form.username.trim();
    if (form.password) changes.password = form.password;
    // An empty list clears the allowlist: every schema.
    if (!sameSchemas(schemas, target.allowed_schemas)) changes.allowed_schemas = schemas ?? [];
    if (Object.keys(changes).length === 0) {
      onCancel();
      return;
    }
    setBusy(true);
    try {
      const updated = await api.updateTarget(target.id, changes);
      const checked = "host" in changes || "port" in changes || "dbname" in changes || "sslmode" in changes ||
        "username" in changes || "password" in changes;
      if (checked) {
        notify.connected({ pg_version: updated.detected_pg_version }, t("card.savedToast", { name: updated.name }));
      } else {
        notify.saved(t("card.savedToast", { name: updated.name }));
      }
      onSaved(updated);
    } catch (err) {
      notify.error(err.message);
    } finally {
      setBusy(false);
    }
  };

  const incomplete = !form.host.trim() || !form.dbname.trim() || !form.username.trim();

  return (
    <form onSubmit={handleSubmit} className={`${styles.form} ${styles.editForm}`}>
      <h3 className={styles.editTitle}>{t("card.editTitle")}</h3>
      <ConnectionFields
        form={form}
        onField={(field, value) => setForm((prev) => ({ ...prev, [field]: value }))}
        editing
        schemas={schemas}
        onSchemasChange={setSchemas}
        loadSchemas={loadSchemas}
        schemaSource={schemaSource}
      />
      <div className={styles.formActions}>
        <button type="submit" className="button-primary" disabled={busy || incomplete || schemas?.length === 0}>
          {busy ? t("checking") : t("form.checkAndSave")}
        </button>
        <button type="button" className="button-secondary" onClick={onCancel} disabled={busy}>
          {t("common:actions.cancel")}
        </button>
      </div>
    </form>
  );
}

// The superuser warning: one line by default, the reason and the fix on
// request.
function SuperuserWarning({ target }) {
  const { t } = useTranslation("connections");
  const [open, setOpen] = useState(false);
  const detailsId = useId();
  return (
    <Alert tone="attention" title={t("card.superuserTitle")}>
      {open && (
        <div id={detailsId}>
          <p>{t("card.superuserBody", { user: target.username })}</p>
          <RoleSql sql={monitorRoleSql(target.dbname)} />
        </div>
      )}
      <button
        type="button"
        className={`button-link ${styles.detailsToggle}`}
        aria-expanded={open}
        aria-controls={open ? detailsId : undefined}
        onClick={() => setOpen((prev) => !prev)}
      >
        {open ? t("card.hideDetails") : t("card.showDetails")}
      </button>
    </Alert>
  );
}

function ConnectionCard({ target, isActive, isAdmin, onSelect, onRemoved, onUpdated }) {
  const { t } = useTranslation("connections");
  const confirm = useConfirm();
  const notify = useConnectionToast();
  const [expanded, setExpanded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState(false);
  const bodyId = useId();

  // Runs a card action; its error lands in the toast corner.
  const run = async (action) => {
    setBusy(true);
    try {
      await action();
    } catch (err) {
      notify.error(err.message);
    } finally {
      setBusy(false);
    }
  };

  const handleRetest = () =>
    run(async () => {
      const result = await api.retestTarget(target.id);
      onUpdated({
        detected_pg_version: result.pg_version,
        last_test_ok: result.ok,
        last_test_message: result.message,
        // A failed test can't see the role: keep what was known.
        role_is_superuser: result.is_superuser ?? target.role_is_superuser,
        role_has_pg_monitor: result.has_pg_monitor ?? target.role_has_pg_monitor,
      });
      if (result.ok) notify.connected(result, target.name);
      else notify.failed(result.message);
    });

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
    try {
      await api.deleteTarget(target.id);
      notify.saved(t("card.removedToast", { name: target.name }));
      onRemoved();
    } catch (err) {
      notify.error(err.message);
      setBusy(false);
    }
  };

  const handleTogglePaused = () =>
    run(async () => {
      const updated = await api.updateTarget(target.id, { is_active: !target.is_active });
      onUpdated(updated);
      notify.saved(updated.is_active ? t("card.resumedToast", { name: target.name }) : t("card.pausedToast", { name: target.name }));
    });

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
    await run(async () => {
      const updated = await api.updateTarget(target.id, { read_only: !target.read_only });
      onUpdated(updated);
      notify.saved(updated.read_only ? t("card.readOnlyOn") : t("card.readOnlyOff"));
    });
  };

  const ok = target.last_test_ok;
  const { Icon: StatusIcon } = severityMeta(ok ? "healthy" : "critical");

  return (
    <Card className={styles.connectionCard} aria-current={isActive ? "true" : undefined}>
      <div className={styles.cardHeader}>
        <button
          type="button"
          className={styles.expandButton}
          aria-expanded={expanded}
          aria-controls={expanded ? bodyId : undefined}
          onClick={() => setExpanded((prev) => !prev)}
        >
          <ChevronRight size={16} className={styles.chevron} aria-hidden="true" />
          <span className={styles.identity}>
            <span className={styles.nameRow}>
              <span className={styles.name}>{target.name}</span>
              <Badge tone={ok ? "healthy" : "critical"} icon={StatusIcon}>
                {ok ? t("card.connectedShort", { version: target.detected_pg_version }) : t("common:nav.notConnected")}
              </Badge>
              {!target.is_active && <Badge tone="neutral">{t("card.paused")}</Badge>}
              {target.read_only && <Badge tone="info">{t("card.readOnlyBadge")}</Badge>}
              {target.role_is_superuser && <Badge tone="attention">{t("card.superuserBadge")}</Badge>}
            </span>
            <span className={styles.address}>
              {target.username}@{target.host}:{target.port}/{target.dbname}
            </span>
          </span>
        </button>

        {isActive ? (
          <Badge tone="info" className={styles.headerAction}>
            {t("card.currentlyViewing")}
          </Badge>
        ) : (
          <button type="button" className={`button-secondary button-sm ${styles.headerAction}`} onClick={onSelect}>
            {t("card.switchTo")}
            <span className="sr-only">: {target.name}</span>
          </button>
        )}
      </div>

      {expanded && (
        <div id={bodyId} className={styles.cardBody}>
          {!ok && (
            <div className={`${styles.status} ${tone.critical}`}>
              <StatusIcon size={16} className={styles.statusIcon} aria-hidden="true" />
              <div className={styles.statusText}>
                <span className={styles.statusTitle}>{t("common:nav.notConnected")}</span>
                {target.last_test_message && <span className={styles.statusMessage}>{target.last_test_message}</span>}
              </div>
            </div>
          )}

          {ok && target.role_is_superuser && <SuperuserWarning target={target} />}
          {ok && target.role_is_superuser === false && target.role_has_pg_monitor === false && (
            <Alert tone="info" compact>
              <p>{t("card.noMonitorBody", { user: target.username })}</p>
              <RoleSql sql={`GRANT pg_monitor TO ${quoteIdent(target.username)};`} />
            </Alert>
          )}

          {editing ? (
            <EditConnectionForm
              target={target}
              onSaved={(updated) => {
                onUpdated(updated);
                setEditing(false);
              }}
              onCancel={() => setEditing(false)}
            />
          ) : (
            <>
              {isAdmin && (
                <div className={styles.actions}>
                  <button type="button" className="button-secondary" onClick={handleRetest} disabled={busy}>
                    {busy ? t("card.working") : t("testAgain")}
                  </button>
                  <button type="button" className="button-secondary" onClick={() => setEditing(true)} disabled={busy}>
                    {t("card.editConnection")}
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
              <span className={styles.schemas}>
                {target.allowed_schemas && target.allowed_schemas.length > 0
                  ? t("card.watching", { schemas: target.allowed_schemas.join(", ") })
                  : t("card.watchingAll")}
              </span>
            </>
          )}

          {isAdmin && (
            <div className={styles.optionalGroups}>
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
            </div>
          )}
        </div>
      )}
    </Card>
  );
}
