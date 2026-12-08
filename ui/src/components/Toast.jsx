import i18n from "../i18n";
import { createContext, useCallback, useContext, useRef, useState } from "react";
import { X } from "lucide-react";
import { severityMeta } from "./Badge";
import styles from "./Toast.module.css";
import tone from "./tone.module.css";

// App-wide toasts, always in the bottom-right corner — every short "it
// worked" / "it failed" notice lands in the same spot. The live region is
// always mounted, so screen readers announce a toast the moment it is added.
//
//   const toast = useToast();
//   toast("An AI query analysis is ready.");
//   toast("Saved", { tone: "healthy" });
//   toast("Couldn't connect: …", { tone: "critical" });
//
// tone: healthy | critical | attention | info, or none (a plain note).
// A critical toast stays twice as long, so there's time to read the reason.
// action: { label, onClick } adds a button (e.g. "Show result"); clicking
// it also closes the toast.
const ToastContext = createContext(null);
const DEFAULT_DURATION_MS = 6000;

export function ToastProvider({ children }) {
  const [toasts, setToasts] = useState([]);
  const nextId = useRef(0);

  const dismiss = useCallback((id) => setToasts((list) => list.filter((t) => t.id !== id)), []);

  const show = useCallback(
    (message, { tone: toneName, title, duration, action } = {}) => {
      nextId.current += 1;
      const id = nextId.current;
      setToasts((list) => [...list, { id, message, title, tone: toneName, action }]);
      // A toast with a button stays longer: there's something to do.
      const base = toneName === "critical" || action ? DEFAULT_DURATION_MS * 2 : DEFAULT_DURATION_MS;
      const ms = duration ?? base;
      if (ms > 0) setTimeout(() => dismiss(id), ms);
      return id;
    },
    [dismiss]
  );

  return (
    <ToastContext.Provider value={show}>
      {children}
      <div className={styles.region} role="status" aria-live="polite">
        {toasts.map((t) => {
          const Icon = t.tone ? severityMeta(t.tone).Icon : null;
          return (
            <div
              key={t.id}
              className={[styles.toast, t.tone && styles.toned, t.tone && tone[t.tone]].filter(Boolean).join(" ")}
            >
              {Icon && <Icon size={16} className={styles.icon} aria-hidden="true" />}
              <span className={styles.message}>
                {t.title && <span className={styles.title}>{t.title}</span>}
                {t.message}
                {t.action && (
                  <button
                    type="button"
                    className={`button-secondary button-sm ${styles.action}`}
                    onClick={() => {
                      dismiss(t.id);
                      t.action.onClick();
                    }}
                  >
                    {t.action.label}
                  </button>
                )}
              </span>
              <button
                type="button"
                className={styles.dismiss}
                onClick={() => dismiss(t.id)}
                aria-label={i18n.t("common:actions.dismiss")}
              >
                <X size={14} aria-hidden="true" />
              </button>
            </div>
          );
        })}
      </div>
    </ToastContext.Provider>
  );
}

export function useToast() {
  const show = useContext(ToastContext);
  if (!show) throw new Error("useToast must be used inside <ToastProvider>");
  return show;
}
