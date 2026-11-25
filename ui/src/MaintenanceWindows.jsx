import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Wrench } from "lucide-react";
import { api } from "./api";
import { targetKey } from "./queryClient";
import { Alert, Dialog, Field } from "./components";
import { useCan } from "./CurrentUser";
import styles from "./MaintenanceWindows.module.css";

const windowsKey = (targetId) => targetKey(targetId, "maintenance-windows");

// <input type="datetime-local"> value for a Date, in local time.
function localInputValue(date) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function inHours(hours) {
  const date = new Date();
  date.setSeconds(0, 0);
  date.setMinutes(date.getMinutes() + hours * 60);
  return localInputValue(date);
}

const fmt = (iso) => new Date(iso).toLocaleString([], { dateStyle: "medium", timeStyle: "short" });

function useMaintenanceWindows(targetId) {
  return useQuery({
    queryKey: windowsKey(targetId),
    queryFn: ({ signal }) => api.getMaintenanceWindows(targetId, { signal }),
    refetchInterval: 60_000,
  });
}

// Shown on the Dashboard while a window is open: alerts are muted.
export function MaintenanceBanner({ targetId }) {
  const { t } = useTranslation("priorities");
  const { data } = useMaintenanceWindows(targetId);
  const open = data?.windows.find((w) => w.active);
  if (!open) return null;
  return (
    <Alert tone="info">
      {t("maintenance.activeBanner", { until: fmt(open.ends_at) })}
      {open.reason ? ` — ${open.reason}` : ""}
    </Alert>
  );
}

// Toolbar button + dialog: list, add and end maintenance windows for this
// target (Sprint 11). During a window no finding alert is sent; collection
// and findings history carry on.
export default function MaintenanceWindowsButton({ targetId }) {
  const { t } = useTranslation("priorities");
  const [open, setOpen] = useState(false);
  const { data } = useMaintenanceWindows(targetId);
  const active = Boolean(data?.active);
  // Planning a window needs the dba role (Sprint 16); the banner above
  // still tells everyone a window is open.
  const canWrite = useCan("dba");
  if (!canWrite) return null;
  return (
    <>
      <button
        type="button"
        className={`button-secondary button-sm ${active ? styles.activeButton : ""}`}
        onClick={() => setOpen(true)}
      >
        <Wrench size={13} aria-hidden="true" />
        {active ? t("maintenance.buttonActive") : t("maintenance.button")}
      </button>
      {open && <MaintenanceDialog targetId={targetId} windows={data?.windows ?? []} onClose={() => setOpen(false)} />}
    </>
  );
}

function MaintenanceDialog({ targetId, windows, onClose }) {
  const { t } = useTranslation("priorities");
  const queryClient = useQueryClient();
  const [startsAt, setStartsAt] = useState(() => inHours(0));
  const [endsAt, setEndsAt] = useState(() => inHours(2));
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  const refresh = () => queryClient.invalidateQueries({ queryKey: windowsKey(targetId) });

  const create = (event) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    api
      .createMaintenanceWindow(targetId, {
        starts_at: new Date(startsAt).toISOString(),
        ends_at: new Date(endsAt).toISOString(),
        reason: reason.trim() || null,
      })
      .then(() => {
        setReason("");
        refresh();
      })
      .catch((err) => setError(err.message))
      .finally(() => setBusy(false));
  };

  const remove = (id) => {
    setError(null);
    api
      .deleteMaintenanceWindow(targetId, id)
      .then(refresh)
      .catch((err) => setError(err.message));
  };

  return (
    <Dialog open onClose={onClose} title={t("maintenance.title")} description={t("maintenance.description")}>
      <div className={styles.body}>
        {windows.length === 0 ? (
          <p className={styles.empty}>{t("maintenance.none")}</p>
        ) : (
          <ul className={styles.list}>
            {windows.map((w) => {
              const ended = !w.active && new Date(w.ends_at) <= new Date();
              return (
                <li key={w.id} className={styles.item}>
                  <div>
                    <div className={styles.when}>
                      {fmt(w.starts_at)} – {fmt(w.ends_at)}
                      <span className={styles.status}>
                        {w.active ? t("maintenance.statusActive") : ended ? t("maintenance.statusEnded") : t("maintenance.statusPlanned")}
                      </span>
                    </div>
                    {w.reason && <div className={styles.reason}>{w.reason}</div>}
                  </div>
                  {!ended && (
                    <button type="button" className="button-secondary button-sm" onClick={() => remove(w.id)}>
                      {w.active ? t("maintenance.endNow") : t("common:actions.remove")}
                    </button>
                  )}
                </li>
              );
            })}
          </ul>
        )}

        <form className={styles.form} onSubmit={create}>
          <h3 className={styles.formTitle}>{t("maintenance.add")}</h3>
          <div className={styles.row}>
            <Field label={t("maintenance.starts")}>
              <input type="datetime-local" value={startsAt} onChange={(e) => setStartsAt(e.target.value)} required />
            </Field>
            <Field label={t("maintenance.ends")}>
              <input type="datetime-local" value={endsAt} onChange={(e) => setEndsAt(e.target.value)} required />
            </Field>
          </div>
          <Field label={t("maintenance.reason")}>
            <input type="text" value={reason} maxLength={200} onChange={(e) => setReason(e.target.value)} />
          </Field>
          {error && <Alert tone="critical">{error}</Alert>}
          <div className={styles.actions}>
            <button type="submit" disabled={busy || !startsAt || !endsAt}>
              {busy ? t("common:actions.saving") : t("maintenance.schedule")}
            </button>
          </div>
        </form>
      </div>
    </Dialog>
  );
}
