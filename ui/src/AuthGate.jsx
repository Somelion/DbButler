import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Trans, useTranslation } from "react-i18next";
import styles from "./AuthGate.module.css";
import { api, onUnauthorized } from "./api";
import { Alert, Dialog, Field, Skeleton, useToast } from "./components";
import { CurrentUserContext } from "./CurrentUser";

// Gates the whole app behind a login (Sprint 16: local users with roles).
// The session is an HttpOnly cookie the backend sets; this component only
// knows who is logged in. Two screens before the app:
//   login   username and password (the first admin is admin / admin)
//   change  a one-time password from an admin must be replaced first
export default function AuthGate({ children }) {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const toast = useToast();
  const [status, setStatus] = useState("checking"); // checking | login | change | ok | error
  const [info, setInfo] = useState(null); // /api/auth/status
  const [user, setUser] = useState(null);
  const [loadError, setLoadError] = useState(null);
  const [passwordDialog, setPasswordDialog] = useState(false);

  const applyStatus = useCallback((next) => {
    setInfo(next);
    setUser(next.user);
    if (next.user) setStatus(next.user.must_change_password ? "change" : "ok");
    else setStatus("login");
  }, []);

  const load = useCallback(() => {
    api
      .authStatus()
      .then(applyStatus)
      .catch((err) => {
        setLoadError(err.message);
        setStatus("error");
      });
  }, [applyStatus]);

  useEffect(() => {
    // A 401 from any screen: the session ended. Drop every cached response
    // (it belongs to the old session) and show the login again.
    onUnauthorized(() => {
      queryClient.clear();
      setUser(null);
      setStatus("login");
    });
    load();
  }, [load, queryClient]);

  const signedIn = (nextUser) => {
    queryClient.clear();
    setUser(nextUser);
    setStatus(nextUser.must_change_password ? "change" : "ok");
  };

  const logout = useCallback(async () => {
    try {
      await api.logout();
    } finally {
      queryClient.clear();
      setUser(null);
      setStatus("login");
    }
  }, [queryClient]);

  const context = useMemo(
    () => ({ user, logout, changePassword: () => setPasswordDialog(true) }),
    [user, logout]
  );

  if (status === "checking") {
    return (
      <div className={styles.page}>
        <Skeleton lines={2} width="240px" label={t("auth.checkingAccess")} />
      </div>
    );
  }
  if (status === "error") {
    return (
      <main className={styles.page}>
        <div className={styles.card}>
          <Alert tone="critical">{loadError}</Alert>
          <button type="button" className="button-primary" onClick={load}>
            {t("auth.retry")}
          </button>
        </div>
      </main>
    );
  }
  if (status === "login") return <LoginForm defaultAdmin={info?.default_admin_pending} onDone={signedIn} />;
  if (status === "change") {
    return (
      <main className={styles.page}>
        <div className={styles.card}>
          <div className={styles.intro}>
            <h1 className={styles.title}>{t("auth.changeTitle")}</h1>
            <p className={styles.description}>{t("auth.changeIntro")}</p>
          </div>
          <PasswordForm
            onDone={() => {
              setUser((u) => ({ ...u, must_change_password: false }));
              setStatus("ok");
            }}
          />
        </div>
      </main>
    );
  }

  return (
    <CurrentUserContext.Provider value={context}>
      {children}
      <Dialog open={passwordDialog} onClose={() => setPasswordDialog(false)} title={t("auth.changeTitle")}>
        {passwordDialog && (
          <PasswordForm
            onDone={() => {
              setPasswordDialog(false);
              toast(t("auth.passwordChanged"));
            }}
          />
        )}
      </Dialog>
    </CurrentUserContext.Provider>
  );
}

function LoginForm({ defaultAdmin, onDone }) {
  const { t } = useTranslation();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState(null);
  const [submitting, setSubmitting] = useState(false);
  const firstRef = useRef(null);
  useEffect(() => firstRef.current?.focus(), []);

  const submit = (e) => {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    api
      .login(username.trim(), password)
      .then(onDone)
      .catch((err) => {
        setError(err.message);
        setPassword("");
      })
      .finally(() => setSubmitting(false));
  };

  return (
    <main className={styles.page}>
      <form onSubmit={submit} className={styles.card}>
        <div className={styles.intro}>
          <h1 className={styles.title}>DbButler</h1>
          <p className={styles.description}>{t("auth.loginIntro")}</p>
        </div>
        {defaultAdmin && (
          <Alert tone="info" compact>
            <Trans i18nKey="auth.defaultAdmin" components={{ code: <code /> }} />
          </Alert>
        )}
        <Field label={t("auth.username")}>
          <input ref={firstRef} autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} />
        </Field>
        <Field label={t("auth.password")} error={error}>
          <input
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </Field>
        <button type="submit" className="button-primary" disabled={submitting || !username.trim() || !password}>
          {submitting ? t("auth.checking") : t("auth.login")}
        </button>
      </form>
    </main>
  );
}

// Also used for the "Change password" dialog from the navigation rail.
function PasswordForm({ onDone }) {
  const { t } = useTranslation();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState(null);
  const [submitting, setSubmitting] = useState(false);
  const mismatch = confirm && next !== confirm;

  const submit = (e) => {
    e.preventDefault();
    if (mismatch) return;
    setSubmitting(true);
    setError(null);
    api
      .changePassword(current, next)
      .then(onDone)
      .catch((err) => setError(err.message))
      .finally(() => setSubmitting(false));
  };

  return (
    <form onSubmit={submit} className={styles.form}>
      <Field label={t("auth.currentPassword")}>
        <input type="password" autoComplete="current-password" value={current} onChange={(e) => setCurrent(e.target.value)} />
      </Field>
      <Field label={t("auth.newPassword")} hint={t("auth.passwordHint")}>
        <input type="password" autoComplete="new-password" value={next} onChange={(e) => setNext(e.target.value)} />
      </Field>
      <Field label={t("auth.confirmPassword")} error={mismatch ? t("auth.mismatch") : error}>
        <input type="password" autoComplete="new-password" value={confirm} onChange={(e) => setConfirm(e.target.value)} />
      </Field>
      <button type="submit" className="button-primary" disabled={submitting || !current || !next || mismatch}>
        {submitting ? t("auth.checking") : t("auth.savePassword")}
      </button>
    </form>
  );
}
