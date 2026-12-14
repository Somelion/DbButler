import { useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useSearchParams } from "react-router";
import { ChevronRight, ListChecks } from "lucide-react";
import { api } from "./api";
import { useCan } from "./CurrentUser";
import ExplainResult from "./ExplainResult";
import { formatMs, formatRelativeTime } from "./format";
import { explainRunsQuery, pollWhileExplainPending } from "./queries";
import { targetKey } from "./queryClient";
import { Alert, Badge, Card, EmptyState, Skeleton, useConfirm } from "./components";
import tableStyles from "./components/Table.module.css";
import listStyles from "./AiAnalysisScreen.module.css";
import styles from "./ExplainView.module.css";

const STATUS_TONE = { pending: "attention", done: "healthy", error: "critical", cancelled: "neutral" };

// Every EXPLAIN ANALYZE run on this database (kept 30 days), newest first.
// ?run=<id> — where the "EXPLAIN finished" toast links — opens that run
// and scrolls to it. A run still going can be stopped (dba, like starting
// one): its statement is cancelled on the database, freeing its place
// under the limit of EXPLAINs at once.
export default function ExplainHistoryScreen({ targetId }) {
  const { t } = useTranslation("queries");
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const canStop = useCan("dba");
  const [searchParams] = useSearchParams();
  const linkedRunId = searchParams.get("run");
  const runsQuery = explainRunsQuery(targetId);
  const { data, error, isPending } = useQuery({
    ...runsQuery,
    refetchInterval: pollWhileExplainPending,
  });
  const runs = data?.runs;

  const stopMutation = useMutation({
    mutationFn: (runId) => api.stopExplainRun(targetId, runId),
    onSettled: () => queryClient.invalidateQueries({ queryKey: runsQuery.queryKey }),
  });
  const stoppingId = stopMutation.isPending ? stopMutation.variables : null;

  const handleStop = async (run) => {
    const confirmed = await confirm({
      title: t("explainHistory.stop.confirmTitle"),
      message: t("explainHistory.stop.confirmMessage"),
      confirmLabel: t("explainHistory.stop.confirm"),
      cancelLabel: t("explainHistory.stop.keep"),
      tone: "danger",
    });
    if (confirmed) stopMutation.mutate(run.id);
  };

  return (
    <Card title={t("explainHistory.title")} description={t("explainHistory.description")}>
      {error && <Alert tone="critical">{error.message}</Alert>}
      {stopMutation.error && (
        <Alert tone="critical">{t("explainHistory.stop.failed", { message: stopMutation.error.message })}</Alert>
      )}
      {isPending && <Skeleton lines={4} label={t("explainHistory.loading")} />}
      {runs && runs.length === 0 && (
        <EmptyState icon={ListChecks} title={t("explainHistory.emptyTitle")}>
          {t("explainHistory.emptyText")}
        </EmptyState>
      )}
      {runs && linkedRunId && !runs.some((run) => run.id === linkedRunId) && (
        <Alert tone="info" compact>
          {t("explainHistory.linkedGone")}
        </Alert>
      )}
      {runs && runs.length > 0 && (
        <ul className={listStyles.list}>
          {runs.map((run) => (
            // Keyed with the link, so following a new link reopens its row.
            <RunRow
              key={`${run.id}-${run.id === linkedRunId}`}
              targetId={targetId}
              run={run}
              linked={run.id === linkedRunId}
              onStop={canStop && run.status === "pending" ? handleStop : undefined}
              stopping={stoppingId === run.id}
            />
          ))}
        </ul>
      )}
    </Card>
  );
}

function RunRow({ targetId, run, linked, onStop, stopping }) {
  const { t } = useTranslation("queries");
  const [expanded, setExpanded] = useState(linked);
  const detailsId = useId();
  const rowRef = useRef(null);

  // The full run (plan and findings) is only read when the row is open; it
  // changes no more once it's finished.
  const detail = useQuery({
    queryKey: targetKey(targetId, "explain-run", run.id),
    queryFn: ({ signal }) => api.getExplainRun(targetId, run.id, { signal }),
    enabled: expanded && run.status !== "pending",
    staleTime: Infinity,
  });
  const full = detail.data?.status === run.status ? detail.data : null;

  // A linked run is brought into view once, when it opens.
  useEffect(() => {
    if (!linked) return undefined;
    const frame = requestAnimationFrame(() => rowRef.current?.scrollIntoView({ block: "start" }));
    return () => cancelAnimationFrame(frame);
  }, [linked]);

  const facts = [
    run.created_by,
    run.execution_time_ms != null && formatMs(run.execution_time_ms),
    run.findings_count != null && t("explainHistory.findings", { count: run.findings_count }),
  ].filter(Boolean);

  return (
    <li ref={rowRef} className={`${listStyles.row} ${styles.resultAnchor}`}>
      <div className={listStyles.rowHeader}>
        <h3 className={listStyles.rowHeading}>
          <button
            type="button"
            className={listStyles.rowButton}
            aria-expanded={expanded}
            aria-controls={expanded ? detailsId : undefined}
            onClick={() => setExpanded((prev) => !prev)}
          >
            <ChevronRight size={14} className={tableStyles.chevron} aria-hidden="true" />
            <span title={run.query} className={listStyles.rowQuery}>
              {run.query}
            </span>
            <span className={listStyles.rowTime}>
              {[formatRelativeTime(run.created_at), ...facts].join(" · ")}
            </span>
            <Badge tone={STATUS_TONE[run.status] ?? "neutral"} className={listStyles.status}>
              {t(`explainHistory.status.${run.status}`, { defaultValue: run.status })}
            </Badge>
          </button>
        </h3>
        {/* Outside the row's toggle button: a button can't contain another. */}
        {onStop && (
          <button
            type="button"
            className={`button-danger button-sm ${listStyles.stopButton}`}
            onClick={() => onStop(run)}
            disabled={stopping}
          >
            {stopping ? t("explainHistory.stop.stopping") : t("explainHistory.stop.button")}
          </button>
        )}
      </div>

      {expanded && (
        <div id={detailsId} className={listStyles.details}>
          <pre className={styles.detailQuery}>{run.query}</pre>
          {run.status === "pending" && <p className={listStyles.note}>{t("explainHistory.stillRunning")}</p>}
          {run.status === "error" && (
            <Alert tone="critical" compact>
              {run.error}
            </Alert>
          )}
          {run.status === "cancelled" && (
            <Alert tone="info" compact>
              {run.error ?? t("explainHistory.stop.stopped")}
            </Alert>
          )}
          {run.status === "done" && detail.isPending && <Skeleton lines={4} label={t("explainHistory.loadingRun")} />}
          {detail.error && (
            <Alert tone="critical" compact onRetry={detail.refetch}>
              {detail.error.message}
            </Alert>
          )}
          {full?.status === "done" && <ExplainResult result={full} />}
        </div>
      )}
    </li>
  );
}
