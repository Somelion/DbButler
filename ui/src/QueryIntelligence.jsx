import { useMemo, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { SearchCode } from "lucide-react";
import { api } from "./api";
import { formatMs } from "./format";
import HeaderHint from "./HeaderHint";
import { useReadOnly } from "./queries";
import { targetKey } from "./queryClient";
import { Alert, Card, EmptyState, Skeleton, SortHeader, useConfirm } from "./components";
import tableStyles from "./components/Table.module.css";
import styles from "./QueryIntelligence.module.css";

const POLL_INTERVAL_MS = 15000;
// `text` names the translation keys intelligence.columns.<text>.{label,help}.
const COLUMNS = [
  { key: "query", text: "query" },
  { key: "calls", text: "calls", numeric: true },
  { key: "total_exec_ms", text: "total", numeric: true },
  { key: "mean_exec_ms", text: "mean", numeric: true },
  { key: "rows", text: "rows", numeric: true },
  { key: "rows_per_call", text: "rowsPerCall", numeric: true },
];

// Rows per call (Sprint 10): a total of 0 next to many calls is easier to
// read as "this statement returns nothing" (or "counted elsewhere", see the
// column help) than a bare 0.
const rowsPerCall = (q) => (q.calls > 0 ? q.rows / q.calls : 0);
const formatRowsPerCall = (value) =>
  value === 0 ? "0" : value < 10 ? value.toFixed(value < 1 ? 2 : 1) : Math.round(value).toLocaleString();

export default function QueryIntelligence({ targetId, onExplain, onAnalyzeWithAi }) {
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
    const copy = data.queries.map((q) => ({ ...q, rows_per_call: rowsPerCall(q) }));
    copy.sort((a, b) => {
      const av = a[sortKey];
      const bv = b[sortKey];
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
        <EmptyState icon={SearchCode} title={t("intelligence.empty")} />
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
                    {q.query}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {q.calls.toLocaleString()}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {formatMs(q.total_exec_ms)}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {formatMs(q.mean_exec_ms)}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {q.rows.toLocaleString()}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric} ${styles.secondaryCell}`}>
                    {formatRowsPerCall(q.rows_per_call)}
                  </td>
                  <td className={tableStyles.td}>
                    <div className={styles.rowActions}>
                      <button type="button" className="button-secondary button-sm" onClick={() => onExplain?.(q.query)}>
                        {t("intelligence.loadIntoExplain")}
                      </button>
                      <button
                        type="button"
                        className="button-secondary button-sm"
                        onClick={() => onAnalyzeWithAi?.(q.query)}
                      >
                        {t("intelligence.analyzeWithAi")}
                      </button>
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
