import { useId, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { FlaskConical } from "lucide-react";
import styles from "./IndexTesting.module.css";
import { api } from "./api";
import { useReadOnly } from "./queries";
import { targetKey } from "./queryClient";
import { Alert, Badge, Card, EmptyState, Skeleton, useConfirm } from "./components";
import { formatBytes, formatRelativeTime } from "./format";

// Verdict pill: text label plus tone, so it never relies on colour alone.
// label is a translation key, translated at render.
const VERDICT = {
  being_used: { label: "verdicts.being_used", tone: "healthy" },
  not_used_yet: { label: "verdicts.not_used_yet", tone: "attention" },
  too_early: { label: "verdicts.too_early", tone: "neutral" },
};

export default function IndexTesting({ targetId }) {
  const { t } = useTranslation("indexTesting");
  const readOnly = useReadOnly(targetId);
  const { data, error, isPending, refetch } = useQuery({
    queryKey: targetKey(targetId, "index-testing"),
    queryFn: ({ signal }) => api.getIndexTesting(targetId, { signal }),
  });
  const indexes = data?.indexes ?? null;

  return (
    <div className={styles.screen}>
      <Card title={t("title")} description={t("description")}>
        {error && (
          <Alert tone="critical" onRetry={refetch}>
            {error.message}
          </Alert>
        )}

        {isPending && <Skeleton lines={4} label={t("loading")} />}

        {indexes && indexes.length === 0 && (
          <EmptyState icon={FlaskConical} title={t("empty.title")}>
            {t("empty.body")}
          </EmptyState>
        )}

        {indexes && indexes.length > 0 && (
          <div className={styles.list}>
            {indexes.map((idx) => (
              <TrackedIndexCard key={idx.id} idx={idx} targetId={targetId} readOnly={readOnly} />
            ))}
          </div>
        )}
      </Card>
      <DroppedIndexes targetId={targetId} readOnly={readOnly} />
    </div>
  );
}

// Status pill for a saved DROP (applied_actions). label is a translation key.
const ACTION_STATUS = {
  applied: { label: "dropped.status.applied", tone: "attention" },
  pending: { label: "dropped.status.pending", tone: "unknown" },
  failed: { label: "dropped.status.failed", tone: "neutral" },
  undone: { label: "dropped.status.undone", tone: "healthy" },
};

// Every index DROP run from DbButler (Index Advisor Apply, Drop below), with
// the saved CREATE INDEX CONCURRENTLY that recreates it.
function DroppedIndexes({ targetId, readOnly }) {
  const { t } = useTranslation("indexTesting");
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const [busyId, setBusyId] = useState(null);
  const [undoError, setUndoError] = useState(null);
  const actionsKey = targetKey(targetId, "applied-actions");
  const { data, error, isPending, refetch } = useQuery({
    queryKey: actionsKey,
    queryFn: ({ signal }) => api.getAppliedActions(targetId, { signal }),
  });
  const actions = data?.actions ?? null;

  const handleUndo = async (action) => {
    const confirmed = await confirm({
      title: t("dropped.undoTitle", { name: action.object_name }),
      message: (
        <div className={styles.confirmBody}>
          <p>{t("dropped.undoMessage")}</p>
          <pre className={styles.code}>{action.rollback_ddl}</pre>
        </div>
      ),
      confirmLabel: t("dropped.undoConfirm"),
    });
    if (!confirmed) return;
    setBusyId(action.id);
    setUndoError(null);
    try {
      await api.undoAppliedAction(targetId, action.id);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: actionsKey }),
        queryClient.invalidateQueries({ queryKey: targetKey(targetId, "index-testing") }),
      ]);
    } catch (err) {
      setUndoError(err.message);
    } finally {
      setBusyId(null);
    }
  };

  return (
    <Card title={t("dropped.title")} description={t("dropped.description")}>
      {error && (
        <Alert tone="critical" onRetry={refetch}>
          {error.message}
        </Alert>
      )}
      {undoError && <Alert tone="critical">{undoError}</Alert>}
      {isPending && <Skeleton lines={2} label={t("dropped.loading")} />}
      {actions && actions.length === 0 && <p className={styles.meta}>{t("dropped.empty")}</p>}
      {actions && actions.length > 0 && (
        <ul className={styles.list}>
          {actions.map((action) => {
            const status = ACTION_STATUS[action.status] ?? ACTION_STATUS.pending;
            return (
              <li key={action.id} className={styles.item}>
                <div className={styles.itemHeader}>
                  <div className={styles.itemTitle}>
                    <h3 className={styles.indexName}>{action.object_name}</h3>
                    <span className={styles.meta}>
                      {t("dropped.meta", {
                        table: `${action.schema_name}.${action.table_name ?? "?"}`,
                        time: formatRelativeTime(action.applied_at),
                        size: action.object_bytes != null ? formatBytes(action.object_bytes) : "—",
                      })}
                    </span>
                  </div>
                  <Badge tone={status.tone} className={styles.verdict}>
                    {t(status.label)}
                  </Badge>
                </div>
                {action.rollback_ddl && <pre className={styles.code}>{action.rollback_ddl}</pre>}
                {action.error && <span className={styles.meta}>{action.error}</span>}
                {action.can_undo && !readOnly && (
                  <button
                    type="button"
                    className={`button-secondary button-sm ${styles.drop}`}
                    onClick={() => handleUndo(action)}
                    disabled={busyId !== null}
                  >
                    {busyId === action.id ? t("dropped.undoing") : t("dropped.undo")}
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </Card>
  );
}

function TrackedIndexCard({ idx, targetId, readOnly }) {
  const { t } = useTranslation("indexTesting");
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const [dropping, setDropping] = useState(false);
  const [dropError, setDropError] = useState(null);
  const headingId = useId();
  const verdict = VERDICT[idx.verdict] ?? VERDICT.too_early;

  const handleDrop = async () => {
    const confirmed = await confirm({
      title: t("drop.confirmTitle", { name: idx.index_name }),
      message: t("drop.confirmMessage", {
        name: idx.index_name,
        table: `${idx.schema_name}.${idx.table_name}`,
      }),
      confirmLabel: t("drop.confirmLabel"),
      tone: "danger",
    });
    if (!confirmed) return;
    setDropping(true);
    setDropError(null);
    try {
      await api.dropTrackedIndex(targetId, idx.id);
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: targetKey(targetId, "index-testing") }),
        queryClient.invalidateQueries({ queryKey: targetKey(targetId, "applied-actions") }),
      ]);
    } catch (err) {
      setDropError(err.message);
    } finally {
      setDropping(false);
    }
  };

  return (
    <article className={styles.item} aria-labelledby={headingId}>
      <div className={styles.itemHeader}>
        <div className={styles.itemTitle}>
          <h3 id={headingId} className={styles.indexName}>
            {idx.index_name}
          </h3>
          <span className={styles.meta}>
            {t("meta", {
              table: `${idx.schema_name}.${idx.table_name}`,
              time: formatRelativeTime(idx.created_at),
            })}
          </span>
        </div>
        <Badge tone={verdict.tone} className={styles.verdict}>
          {t(verdict.label)}
        </Badge>
      </div>

      <dl className={styles.metrics}>
        <Metric label={t("metrics.scans")} value={idx.scans_since_added.toLocaleString()} />
        <Metric label={t("metrics.size")} value={formatBytes(idx.index_bytes)} />
        <Metric
          label={t("metrics.seqScans")}
          value={idx.seq_scans_since_added.toLocaleString()}
          hint={t("metrics.seqScansHint")}
        />
      </dl>

      {dropError && (
        <Alert tone="critical" compact>
          {dropError}
        </Alert>
      )}

      {!readOnly && (
        <button type="button" className={`button-danger button-sm ${styles.drop}`} onClick={handleDrop} disabled={dropping}>
          {dropping ? t("drop.dropping") : t("drop.label")}
        </button>
      )}
    </article>
  );
}

function Metric({ label, value, hint }) {
  return (
    <div className={styles.metric} title={hint}>
      <dt className={styles.metricLabel}>{label}</dt>
      <dd className={styles.metricValue}>{value}</dd>
    </div>
  );
}
