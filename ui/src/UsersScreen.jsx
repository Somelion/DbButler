import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { UserPlus } from "lucide-react";
import styles from "./UsersScreen.module.css";
import tableStyles from "./components/Table.module.css";
import { api } from "./api";
import { formatRelativeTime } from "./format";
import { useCurrentUser } from "./CurrentUser";
import { Alert, Badge, Card, Dialog, Field, Skeleton, TableScroll, useConfirm, useToast } from "./components";

const USERS_KEY = ["users"];
const ROLES = ["viewer", "dba", "admin"];

// Users (Sprint 16), admin only: create users, change roles, disable users
// and reset passwords. A new or reset password is a one-time password: the
// user must change it at the next login. There's no delete — a disabled
// user can't log in, and their name stays readable in the audit log.
export default function UsersScreen() {
  const { t } = useTranslation("users");
  const queryClient = useQueryClient();
  const toast = useToast();
  const confirm = useConfirm();
  const session = useCurrentUser();
  const me = session?.user;
  const [creating, setCreating] = useState(false);
  const [resetting, setResetting] = useState(null);

  const users = useQuery({ queryKey: USERS_KEY, queryFn: ({ signal }) => api.listUsers({ signal }) });
  const update = useMutation({
    mutationFn: ({ id, payload }) => api.updateUser(id, payload),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: USERS_KEY }),
    onError: (err) => toast(err.message, { tone: "critical" }),
  });

  const toggleDisabled = async (user) => {
    if (!user.disabled) {
      const ok = await confirm({
        title: t("disableTitle", { name: user.username }),
        message: t("disableMessage"),
        confirmLabel: t("disable"),
        tone: "danger",
      });
      if (!ok) return;
    }
    update.mutate({ id: user.id, payload: { disabled: !user.disabled } });
  };

  return (
    <div className={styles.screen}>
      <Card
        title={t("title")}
        description={t("intro")}
        actions={
          <button type="button" className="button-primary button-sm" onClick={() => setCreating(true)}>
            <UserPlus size={14} aria-hidden="true" />
            {t("add")}
          </button>
        }
        flush
      >
        {users.isPending && <Skeleton lines={3} label={t("loading")} />}
        {users.error && (
          <Alert tone="critical" onRetry={users.refetch}>
            {users.error.message}
          </Alert>
        )}
        {users.data && (
          <TableScroll label={t("title")}>
            <table className={tableStyles.table}>
              <thead>
                <tr>
                  <th scope="col" className={tableStyles.th}>{t("col.user")}</th>
                  <th scope="col" className={tableStyles.th}>{t("col.role")}</th>
                  <th scope="col" className={tableStyles.th}>{t("col.lastLogin")}</th>
                  <th scope="col" className={tableStyles.th}>{t("col.actions")}</th>
                </tr>
              </thead>
              <tbody>
                {users.data.users.map((user) => (
                  <tr key={user.id} className={tableStyles.row}>
                    <td className={tableStyles.td}>
                      <span className={styles.name}>{user.username}</span>
                      {user.display_name && <span className={styles.muted}> · {user.display_name}</span>}
                      <div className={styles.badges}>
                        {user.username === me?.username && <Badge tone="accent">{t("you")}</Badge>}
                        {user.disabled && <Badge tone="neutral">{t("disabled")}</Badge>}
                        {user.must_change_password && <Badge tone="attention">{t("mustChange")}</Badge>}
                      </div>
                    </td>
                    <td className={tableStyles.td}>
                      <select
                        aria-label={t("roleFor", { name: user.username })}
                        value={user.role}
                        disabled={update.isPending}
                        onChange={(e) => update.mutate({ id: user.id, payload: { role: e.target.value } })}
                      >
                        {ROLES.map((role) => (
                          <option key={role} value={role}>
                            {t(`common:roles.${role}`)}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td className={tableStyles.td}>
                      {user.last_login_at ? formatRelativeTime(user.last_login_at) : t("never")}
                    </td>
                    <td className={tableStyles.td}>
                      <div className={styles.actions}>
                        {user.username === me?.username ? (
                          <button type="button" className="button-secondary button-sm" onClick={session?.changePassword}>
                            {t("common:auth.changePassword")}
                          </button>
                        ) : (
                          <button type="button" className="button-secondary button-sm" onClick={() => setResetting(user)}>
                            {t("resetPassword")}
                          </button>
                        )}
                        {user.username !== me?.username && (
                          <button type="button" className="button-secondary button-sm" onClick={() => toggleDisabled(user)}>
                            {user.disabled ? t("enable") : t("disable")}
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </TableScroll>
        )}
      </Card>

      <Card title={t("rolesTitle")}>
        <ul className={styles.roles}>
          {ROLES.map((role) => (
            <li key={role}>
              <strong>{t(`common:roles.${role}`)}</strong> — {t(`roleHelp.${role}`)}
            </li>
          ))}
        </ul>
      </Card>

      <Dialog open={creating} onClose={() => setCreating(false)} title={t("add")}>
        {creating && (
          <CreateUserForm
            onDone={() => {
              setCreating(false);
              queryClient.invalidateQueries({ queryKey: USERS_KEY });
              toast(t("created"), { tone: "healthy" });
            }}
          />
        )}
      </Dialog>
      <Dialog
        open={Boolean(resetting)}
        onClose={() => setResetting(null)}
        title={t("resetTitle", { name: resetting?.username ?? "" })}
      >
        {resetting && (
          <ResetPasswordForm
            user={resetting}
            onDone={() => {
              setResetting(null);
              queryClient.invalidateQueries({ queryKey: USERS_KEY });
              toast(t("resetDone"), { tone: "healthy" });
            }}
          />
        )}
      </Dialog>
    </div>
  );
}

function CreateUserForm({ onDone }) {
  const { t } = useTranslation("users");
  const [form, setForm] = useState({ username: "", display_name: "", role: "viewer", password: "" });
  const [error, setError] = useState(null);
  const set = (key) => (e) => setForm((f) => ({ ...f, [key]: e.target.value }));
  const create = useMutation({
    mutationFn: () =>
      api.createUser({
        username: form.username.trim(),
        display_name: form.display_name.trim() || null,
        role: form.role,
        password: form.password,
      }),
    onSuccess: onDone,
    onError: (err) => setError(err.message),
  });

  return (
    <form
      className={styles.form}
      onSubmit={(e) => {
        e.preventDefault();
        setError(null);
        create.mutate();
      }}
    >
      <Field label={t("username")} hint={t("usernameHint")}>
        <input autoComplete="off" value={form.username} onChange={set("username")} />
      </Field>
      <Field label={t("displayName")}>
        <input value={form.display_name} onChange={set("display_name")} />
      </Field>
      <Field label={t("col.role")}>
        <select value={form.role} onChange={set("role")}>
          {ROLES.map((role) => (
            <option key={role} value={role}>
              {t(`common:roles.${role}`)}
            </option>
          ))}
        </select>
      </Field>
      <Field label={t("oneTimePassword")} hint={t("oneTimePasswordHint")} error={error}>
        <input type="password" autoComplete="new-password" value={form.password} onChange={set("password")} />
      </Field>
      <button
        type="submit"
        className="button-primary"
        disabled={create.isPending || !form.username.trim() || !form.password}
      >
        {t("create")}
      </button>
    </form>
  );
}

function ResetPasswordForm({ user, onDone }) {
  const { t } = useTranslation("users");
  const [password, setPassword] = useState("");
  const [error, setError] = useState(null);
  const reset = useMutation({
    mutationFn: () => api.resetUserPassword(user.id, password),
    onSuccess: onDone,
    onError: (err) => setError(err.message),
  });
  return (
    <form
      className={styles.form}
      onSubmit={(e) => {
        e.preventDefault();
        setError(null);
        reset.mutate();
      }}
    >
      <p className={styles.muted}>{t("resetIntro")}</p>
      <Field label={t("oneTimePassword")} hint={t("oneTimePasswordHint")} error={error}>
        <input type="password" autoComplete="new-password" value={password} onChange={(e) => setPassword(e.target.value)} />
      </Field>
      <button type="submit" className="button-primary" disabled={reset.isPending || !password}>
        {t("resetPassword")}
      </button>
    </form>
  );
}
