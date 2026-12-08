import { useNavigate } from "react-router";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { TriangleAlert } from "lucide-react";
import styles from "./SuperuserBadge.module.css";
import tone from "./components/tone.module.css";
import { api } from "./api";
import { Popover, useToast } from "./components";
import { useCurrentUser } from "./CurrentUser";

export const NOTICE_SNOOZES_KEY = ["notice-snoozes"];
const NOTICE = "superuser";

// The superuser warning, compact (UX3, F11). It used to be a three-line
// banner on every database screen; a warning that never goes away teaches
// people to skip banners, including the ones that matter. Now: a small
// badge next to the database switcher, with the details and the fix one
// click away. "Remind me in 7 days" hides it for this user and this
// database only, and is written to the audit log (routers/notices.py).
// While hidden, an icon-only button keeps "Show again" reachable.
// Fleet and Connections still show the full warning.
export default function SuperuserBadge({ target }) {
  const { t, i18n } = useTranslation();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const toast = useToast();
  const session = useCurrentUser();
  const canSnooze = session?.user?.kind === "user";

  const snoozesQuery = useQuery({
    queryKey: NOTICE_SNOOZES_KEY,
    queryFn: ({ signal }) => api.getNoticeSnoozes({ signal }),
    enabled: canSnooze,
    staleTime: 5 * 60_000,
  });
  const snooze = snoozesQuery.data?.snoozes.find((s) => s.target_id === target.id && s.notice === NOTICE);
  const snoozedUntil = snooze && new Date(snooze.until) > new Date() ? new Date(snooze.until) : null;

  const onError = (error) => toast(t("superuser.snoozeFailed", { message: error.message }), { tone: "critical" });
  const onSuccess = () => queryClient.invalidateQueries({ queryKey: NOTICE_SNOOZES_KEY });
  const snoozeMutation = useMutation({ mutationFn: () => api.snoozeNotice(target.id, NOTICE, 7), onSuccess, onError });
  const showMutation = useMutation({ mutationFn: () => api.unsnoozeNotice(target.id, NOTICE), onSuccess, onError });

  const dateText = snoozedUntil?.toLocaleDateString(i18n.language, { day: "numeric", month: "long" });

  return (
    <Popover
      ariaLabel={t("superuser.badgeAria", { name: target.name })}
      panelLabel={t("shell.superuserTitle")}
      buttonClassName={`${styles.badge} ${tone.attention} ${snoozedUntil ? styles.quiet : ""}`}
      panelClassName={styles.panel}
      label={
        <>
          <TriangleAlert size={14} aria-hidden="true" />
          {!snoozedUntil && <span className={styles.text}>{t("superuser.badge")}</span>}
        </>
      }
    >
      {({ close }) => (
        <>
          <p className={styles.title}>{t("shell.superuserTitle")}</p>
          <p className={styles.body}>{t("shell.superuserBody", { name: target.name, user: target.username })}</p>
          {snoozedUntil && <p className={styles.body}>{t("superuser.snoozed", { date: dateText })}</p>}
          <div className={styles.actions}>
            <button
              type="button"
              className="button-primary button-sm"
              onClick={() => {
                close();
                navigate("/connections");
              }}
            >
              {t("superuser.fix")}
            </button>
            {canSnooze && !snoozedUntil && (
              <button
                type="button"
                className="button-secondary button-sm"
                disabled={snoozeMutation.isPending}
                onClick={() => snoozeMutation.mutate(undefined, { onSuccess: close })}
              >
                {t("superuser.snooze")}
              </button>
            )}
            {canSnooze && snoozedUntil && (
              <button
                type="button"
                className="button-secondary button-sm"
                disabled={showMutation.isPending}
                onClick={() => showMutation.mutate(undefined, { onSuccess: close })}
              >
                {t("superuser.showAgain")}
              </button>
            )}
          </div>
        </>
      )}
    </Popover>
  );
}
