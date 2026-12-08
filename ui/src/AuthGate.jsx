import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import styles from "./AuthGate.module.css";
import { api, onUnauthorized } from "./api";
import { Alert, Checkbox, Dialog, Field, Skeleton, usePageTitle, useToast } from "./components";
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
  const [user, setUser] = useState(null);
  const [loadError, setLoadError] = useState(null);
  const [passwordDialog, setPasswordDialog] = useState(false);

  const applyStatus = useCallback((next) => {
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
  if (status === "login") return <LoginForm onDone={signedIn} />;
  if (status === "change") {
    return (
      <main className={styles.page}>
        <PageTitle title={t("auth.changeTitle")} />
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
              toast(t("auth.passwordChanged"), { tone: "healthy" });
            }}
          />
        )}
      </Dialog>
    </CurrentUserContext.Provider>
  );
}

// The Log in button is never disabled: a disabled button can't say what's
// missing, and some password managers fill the fields without firing input
// events, which left the old button stuck. Missing fields are reported on
// submit, next to the field, and focus moves there.
function LoginForm({ onDone }) {
  const { t } = useTranslation();
  usePageTitle(t("auth.pageTitle"));
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [error, setError] = useState(null);
  const [missing, setMissing] = useState({ username: false, password: false });
  const [submitting, setSubmitting] = useState(false);
  const firstRef = useRef(null);
  const passwordRef = useRef(null);
  useEffect(() => firstRef.current?.focus(), []);

  const submit = (e) => {
    e.preventDefault();
    if (submitting) return;
    // Read the DOM values: autofill may not have updated React state.
    const name = (firstRef.current?.value ?? username).trim();
    const secret = passwordRef.current?.value ?? password;
    const nextMissing = { username: !name, password: !secret };
    setMissing(nextMissing);
    if (nextMissing.username || nextMissing.password) {
      (nextMissing.username ? firstRef : passwordRef).current?.focus();
      return;
    }
    setSubmitting(true);
    setError(null);
    api
      .login(name, secret)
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
        <Field label={t("auth.username")} error={missing.username ? t("auth.missingUsername") : null}>
          <input
            ref={firstRef}
            name="username"
            autoComplete="username"
            autoCapitalize="none"
            spellCheck={false}
            value={username}
            onChange={(e) => {
              setUsername(e.target.value);
              setMissing((m) => ({ ...m, username: false }));
            }}
          />
        </Field>
        <Field label={t("auth.password")} error={missing.password ? t("auth.missingPassword") : error}>
          <input
            ref={passwordRef}
            name="password"
            type={showPassword ? "text" : "password"}
            autoComplete="current-password"
            value={password}
            onChange={(e) => {
              setPassword(e.target.value);
              setMissing((m) => ({ ...m, password: false }));
            }}
          />
        </Field>
        <Checkbox checked={showPassword} onChange={(e) => setShowPassword(e.target.checked)}>
          {t("auth.showPassword")}
        </Checkbox>
        <button type="submit" className="button-primary" aria-disabled={submitting || undefined}>
          {submitting ? t("auth.checking") : t("auth.login")}
        </button>
        <p className={styles.description}>{t("auth.forgotPassword")}</p>
      </form>
    </main>
  );
}

// Hook wrapper for the branches of AuthGate that render conditionally.
function PageTitle({ title }) {
  usePageTitle(title);
  return null;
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
