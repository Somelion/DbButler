import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Archive as ArchiveIcon } from "lucide-react";
import styles from "./Archive.module.css";
import { api } from "./api";
import { targetKey } from "./queryClient";
import { Alert, Card, EmptyState, Skeleton } from "./components";
import FindingCard from "./FindingCard";
import { findingStatesKey, isSnoozed, useInvalidateFindingViews } from "./findingLifecycle";

// Findings snoozed until a later date (Sprint 11), from the snapshot saved
// with the snooze. "Wake up" ends the snooze and keeps owner and note.
function Snoozed({ targetId }) {
  const { t } = useTranslation("priorities");
  const invalidate = useInvalidateFindingViews(targetId);
  const [actionError, setActionError] = useState(null);
  const { data, error, refetch } = useQuery({
    queryKey: findingStatesKey(targetId),
    queryFn: ({ signal }) => api.getFindingStates(targetId, { signal }),
  });
  const snoozed = (data?.states ?? []).filter((state) => isSnoozed(state) && state.finding);
  if (error) {
    return (
      <Alert tone="critical" onRetry={refetch}>
        {error.message}
      </Alert>
    );
  }
  if (snoozed.length === 0) return null;

  const wake = (state) => {
    setActionError(null);
    const keep = state.owner || state.comment || state.acknowledged_at;
    const request = keep
      ? api.saveFindingState(targetId, state.finding_id, {
          snoozed_until: null,
          acknowledged: Boolean(state.acknowledged_at),
          owner: state.owner,
          comment: state.comment,
        })
      : api.clearFindingState(targetId, state.finding_id);
    request.then(invalidate).catch((err) => setActionError(err.message));
  };

  return (
    <Card
      title={t("snoozed.title")}
      description={t("snoozed.description")}
      actions={<span className={styles.count}>{t("snoozed.count", { count: snoozed.length })}</span>}
    >
      {actionError && <Alert tone="critical">{actionError}</Alert>}
      <div className={styles.list}>
        {snoozed.map((state) => (
          <FindingCard
            key={state.finding_id}
            finding={state.finding}
            state={state}
            actions={
              <button type="button" className="button-secondary button-sm" onClick={() => wake(state)}>
                {t("snoozed.wake")}
              </button>
            }
          />
        ))}
      </div>
    </Card>
  );
}

export default function Archive({ targetId }) {
  return (
    <div className={styles.screen}>
      <Snoozed targetId={targetId} />
      <Archived targetId={targetId} />
    </div>
  );
}

function Archived({ targetId }) {
  const { t } = useTranslation("archive");
  const queryClient = useQueryClient();
  const [restoreError, setRestoreError] = useState(null);
  const archivedKey = targetKey(targetId, "archived-findings");

  const { data, error, isPending, refetch } = useQuery({
    queryKey: archivedKey,
    queryFn: ({ signal }) => api.getArchivedFindings(targetId, { signal }),
  });
  const archived = data?.findings ?? null;

  // A restored finding drops off this list right away, and the screens it
  // came from (Advisor, Plan Regressions, Table Health) are marked stale so
  // it shows up there again on next visit.
  const handleRestore = (entry) => {
    setRestoreError(null);
    api
      .restoreFinding(targetId, entry.finding_id)
      .then(() => {
        queryClient.setQueryData(archivedKey, (prev) =>
          prev ? { ...prev, findings: prev.findings.filter((a) => a.finding_id !== entry.finding_id) } : prev
        );
        queryClient.invalidateQueries({ queryKey: targetKey(targetId, "advisor") });
        queryClient.invalidateQueries({ queryKey: targetKey(targetId, "plan-regressions") });
        queryClient.invalidateQueries({ queryKey: targetKey(targetId, "table-health") });
      })
      .catch((err) => setRestoreError(err.message));
  };

  return (
    <Card
      title={t("title")}
      actions={archived && <span className={styles.count}>{t("count", { count: archived.length })}</span>}
    >
      {error && (
        <Alert tone="critical" onRetry={refetch}>
          {error.message}
        </Alert>
      )}
      {restoreError && <Alert tone="critical">{restoreError}</Alert>}

      {isPending && <Skeleton lines={4} label={t("loading")} />}

      {archived && archived.length === 0 && (
        <EmptyState icon={ArchiveIcon} title={t("emptyTitle")}>
          {t("emptyBody")}
        </EmptyState>
      )}

      {archived && archived.length > 0 && (
        <div className={styles.list}>
          {archived.map((entry) => (
            <FindingCard
              key={entry.id}
              finding={entry.finding}
              archivedAt={entry.archived_at}
              onRestore={() => handleRestore(entry)}
            />
          ))}
        </div>
      )}
    </Card>
  );
}
