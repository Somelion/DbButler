import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { SearchCode } from "lucide-react";
import { api } from "./api";
import { formatBytes, formatMs } from "./format";
import HeaderHint from "./HeaderHint";
import { useReadOnly } from "./queries";
import { targetKey } from "./queryClient";
import { Alert, Badge, Card, EmptyState, Skeleton, SortHeader, useConfirm } from "./components";
import tableStyles from "./components/Table.module.css";
import styles from "./QueryIntelligence.module.css";

const POLL_INTERVAL_MS = 15000;
// `text` names the translation keys intelligence.columns.<text>.{label,help}.
const COLUMNS = [
  { key: "query", text: "query" },
  { key: "calls", text: "calls", numeric: true },
  { key: "total_exec_ms", text: "total", numeric: true },
  { key: "db_time_pct", text: "dbTime", numeric: true },
  { key: "mean_exec_ms", text: "mean", numeric: true },
  { key: "read_bytes", text: "diskRead", numeric: true },
  { key: "temp_bytes", text: "tempSpill", numeric: true },
  { key: "rows", text: "rows", numeric: true },
  { key: "rows_per_call", text: "rowsPerCall", numeric: true },
];

// Rows per call (Sprint 10): a total of 0 next to many calls is easier to
// read as "this statement returns nothing" (or "counted elsewhere", see the
// column help) than a bare 0.
const rowsPerCall = (q) => (q.calls > 0 ? q.rows / q.calls : 0);
const formatRowsPerCall = (value) =>
  value === 0 ? "0" : value < 10 ? value.toFixed(value < 1 ? 2 : 1) : Math.round(value).toLocaleString();

// Sprint 13: block counts as bytes (block_size from the server, normally
// 8 KB). null when the extension version doesn't report the column.
const blocksToBytes = (blocks, blockSize) => (blocks == null ? null : blocks * (blockSize || 8192));
const formatPct = (value) => (value == null ? "—" : value < 0.1 ? "<0.1%" : `${value.toFixed(1)}%`);

// "Unpredictable latency": the standard deviation is at least the mean, over
// enough calls for that to mean something. Such a statement's mean hides
// slow outliers — the detail page shows min/max and the spread over time.
const VARIABLE_MIN_CALLS = 20;
const isVariable = (q) =>
  q.stddev_exec_ms != null && q.calls >= VARIABLE_MIN_CALLS && q.mean_exec_ms > 0 && q.stddev_exec_ms >= q.mean_exec_ms;

export default function QueryIntelligence({ targetId, onExplain, onAnalyzeWithAi, onOpenDetail }) {
  const { t } = useTranslation("queries");
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const readOnly = useReadOnly(targetId);
  const [resetting, setResetting] = useState(false);
  const [resetError, setResetError] = useState(null);
  const [sortKey, setSortKey] = useState("total_exec_ms");
  const [sortDir, setSortDir] = useState("desc");

  const statsKey = targetKey(targetId, "query-stats");
  const { data, error, isPending } = useQuery({
    queryKey: statsKey,
    queryFn: ({ signal }) => api.getQueryStats(targetId, { signal }),
    refetchInterval: POLL_INTERVAL_MS,
  });

  const handleReset = async () => {
    const ok = await confirm({
      title: t("intelligence.resetConfirmTitle"),
      message: t("intelligence.resetConfirmMessage"),
      confirmLabel: t("intelligence.resetConfirmLabel"),
      tone: "danger",
    });
    if (!ok) return;
    setResetting(true);
    setResetError(null);
    try {
      await api.resetQueryStats(targetId);
      await queryClient.invalidateQueries({ queryKey: statsKey });
    } catch (err) {
      setResetError(err.message);
    } finally {
      setResetting(false);
    }
  };

  const handleSort = (key) => {
    if (key === sortKey) {
      setSortDir((dir) => (dir === "asc" ? "desc" : "asc"));
    } else {
      setSortKey(key);
      setSortDir(key === "query" ? "asc" : "desc");
    }
  };

  const sorted = useMemo(() => {
    if (!data?.queries) return [];
    const copy = data.queries.map((q) => ({
      ...q,
      rows_per_call: rowsPerCall(q),
      read_bytes: blocksToBytes(q.shared_blks_read, data.block_size),
      temp_bytes: blocksToBytes(q.temp_blks_written, data.block_size),
    }));
    copy.sort((a, b) => {
      // A column the extension doesn't report sorts below every real value.
      const av = a[sortKey] ?? -1;
      const bv = b[sortKey] ?? -1;
      if (typeof av === "string") return sortDir === "asc" ? av.localeCompare(bv) : bv.localeCompare(av);
      return sortDir === "asc" ? av - bv : bv - av;
    });
    return copy;
  }, [data, sortKey, sortDir]);

  // The screen's <h1> already says "Query Intelligence", so the card is
  // named for what it lists.
  return (
    <Card
      title={t("intelligence.title")}
      actions={
        data?.enabled && !readOnly && (
          <button type="button" className="button-secondary button-sm" onClick={handleReset} disabled={resetting}>
            {resetting ? t("intelligence.resetting") : t("intelligence.reset")}
          </button>
        )
      }
    >
      {error && <Alert tone="critical">{error.message}</Alert>}
      {resetError && <Alert tone="critical">{resetError}</Alert>}

      {isPending && <Skeleton lines={5} label={t("intelligence.loading")} />}

      {data && !data.enabled && (
        <Alert tone="info" compact>
          {data.message}
        </Alert>
      )}

      {data && data.enabled && data.queries.length === 0 && (
        <EmptyState icon={SearchCode} title={t("intelligence.empty")}>
          {t("intelligence.emptyHint")}
        </EmptyState>
      )}

      {data && data.enabled && data.queries.length > 0 && (
        <div className={tableStyles.wrap}>
          <table className={tableStyles.table}>
            <thead>
              <tr>
                {COLUMNS.map((col) => (
                  <SortHeader
                    key={col.key}
                    column={col.key}
                    sortKey={sortKey}
                    sortDir={sortDir}
                    onSort={handleSort}
                    numeric={col.numeric}
                    hint={<HeaderHint text={t(`intelligence.columns.${col.text}.help`)} />}
                  >
                    {t(`intelligence.columns.${col.text}.label`)}
                  </SortHeader>
                ))}
                <th scope="col" className={tableStyles.th}>
                  <span className="sr-only">{t("intelligence.actions")}</span>
                </th>
              </tr>
            </thead>
            <tbody className={styles.body}>
              {sorted.map((q, i) => (
                <tr key={i} className={tableStyles.row}>
                  <td title={q.query} className={`${tableStyles.td} ${tableStyles.mono} ${styles.queryCell}`}>
                    {q.queryid && onOpenDetail ? (
                      <button type="button" className={styles.queryLink} onClick={() => onOpenDetail(q.queryid)}>
                        {q.query}
                      </button>
                    ) : (
                      q.query
                    )}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {q.calls.toLocaleString()}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {formatMs(q.total_exec_ms)}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {formatPct(q.db_time_pct)}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    <span className={styles.meanCell}>
                      {isVariable(q) && (
                        <Badge
                          tone="attention"
                          className={styles.variableBadge}
                          title={t("intelligence.variableTitle", { stddev: formatMs(q.stddev_exec_ms) })}
                        >
                          ±
                        </Badge>
                      )}
                      {formatMs(q.mean_exec_ms)}
                    </span>
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {q.read_bytes == null ? "—" : formatBytes(q.read_bytes)}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {q.temp_bytes == null ? "—" : q.temp_bytes === 0 ? "0" : formatBytes(q.temp_bytes)}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {q.rows.toLocaleString()}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {formatRowsPerCall(q.rows_per_call)}
                  </td>
                  <td className={tableStyles.td}>
                    <div className={styles.rowActions}>
                      {q.queryid && onOpenDetail && (
                        <button
                          type="button"
                          className="button-secondary button-sm"
                          onClick={() => onOpenDetail(q.queryid)}
                        >
                          {t("intelligence.details")}
                        </button>
                      )}
                      {onExplain && (
                        <button type="button" className="button-secondary button-sm" onClick={() => onExplain(q.query)}>
                          {t("intelligence.loadIntoExplain")}
                        </button>
                      )}
                      {onAnalyzeWithAi && (
                        <button
                          type="button"
                          className="button-secondary button-sm"
                          onClick={() => onAnalyzeWithAi(q.query)}
                        >
                          {t("intelligence.analyzeWithAi")}
                        </button>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}
