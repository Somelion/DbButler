import { Link } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { ListChecks } from "lucide-react";
import { api } from "./api";
import { targetKey } from "./queryClient";
import { formatRelativeTime } from "./format";
import { useMode } from "./ModeContext";
import { findingPath, priorityReason } from "./findingLifecycle";
import { Alert, Card, EmptyState, SeverityBadge, Skeleton } from "./components";
import styles from "./TopPriorities.module.css";

const TOP = 5;
// The nightly deep scan re-confirms what's still open once a day; past
// this, the finding is from a scan that hasn't run since (backend down at
// 02:00) and may no longer hold, so its age is shown.
const STALE_AFTER_MS = 26 * 3600 * 1000;

const isStale = (item) =>
  item.last_seen_at != null && Date.now() - new Date(item.last_seen_at).getTime() > STALE_AFTER_MS;

// "What should I do this week?" (Sprint 11): the five highest-priority open
// findings across every advisor, from the stored findings history the
// nightly deep scan and the one-minute live cycle keep. Archived and
// snoozed findings are left out.
export default function TopPriorities({ targetId }) {
  const { t } = useTranslation("priorities");
  // The priority score is Advanced; Simple keeps the reason and the age.
  const advanced = useMode() === "advanced";
  const { data, error, isPending } = useQuery({
    queryKey: targetKey(targetId, "priorities", TOP),
    queryFn: ({ signal }) => api.getPriorities(targetId, TOP, { signal }),
    refetchInterval: 60_000,
  });

  const items = data?.items ?? [];

  return (
    <Card
      title={t("top.title")}
      description={t("top.description")}
      actions={
        data && (
          <span className={styles.meta}>
            {t("top.openTotal", { count: data.open_total })}
            {data.hidden_count > 0 && ` · ${t("top.hidden", { count: data.hidden_count })}`}
          </span>
        )
      }
    >
      {error && <Alert tone="critical">{error.message}</Alert>}
      {isPending && <Skeleton lines={3} label={t("top.loading")} />}
      {data && items.length === 0 && (
        <EmptyState icon={ListChecks} title={t("top.emptyTitle")}>
          {t("top.emptyBody")}
        </EmptyState>
      )}
      {items.length > 0 && (
        <ol className={styles.list}>
          {items.map((item, index) => (
            <li key={item.finding_id} className={styles.item}>
              <span className={styles.rank} aria-hidden="true">
                {index + 1}
              </span>
              <div className={styles.body}>
                <div className={styles.line}>
                  <SeverityBadge severity={item.severity} />
                  <Link to={findingPath(targetId, item.category, item)} className={styles.title}>
                    {item.title}
                  </Link>
                </div>
                <p className={styles.reason}>
                  {advanced && (
                    <>
                      <span className={styles.score} title={t("scoreHelp")}>
                        {t("scoreShort", { score: Math.round(item.priority.score) })}
                      </span>
                      {" · "}
                    </>
                  )}
                  {priorityReason(item.priority, t)}
                  {" · "}
                  {t("top.openFor", { time: formatRelativeTime(item.first_seen_at) })}
                  {isStale(item) && (
                    <span className={styles.stale} title={t("top.staleHelp")}>
                      {" · "}
                      {t("top.lastChecked", { time: formatRelativeTime(item.last_seen_at) })}
                    </span>
                  )}
                  {item.owner && ` · ${t("state.ownerIs", { owner: item.owner })}`}
                </p>
              </div>
            </li>
          ))}
        </ol>
      )}
    </Card>
  );
}
