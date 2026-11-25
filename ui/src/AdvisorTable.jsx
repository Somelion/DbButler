import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "./api";
import { useCan } from "./CurrentUser";
import { formatBytes, formatRelativeTime } from "./format";
import { dateInputValue, priorityReason, snoozeUntilIso, useInvalidateFindingViews } from "./findingLifecycle";
import { Alert, SeverityBadge, SortHeader, TableScroll, useConfirm } from "./components";
import tableStyles from "./components/Table.module.css";
import styles from "./AdvisorTable.module.css";

const SORTERS = {
  score: (f) => f.priority?.score ?? 0,
  size: (f) => f.priority?.impact_bytes ?? -1,
  age: (f, firstSeen) => (firstSeen[f.id] ? -new Date(firstSeen[f.id]).getTime() : -Infinity),
  title: (f) => f.title.toLowerCase(),
};

function sortFindings(findings, sortKey, sortDir, firstSeen) {
  const get = SORTERS[sortKey];
  const sign = sortDir === "asc" ? 1 : -1;
  return [...findings].sort((a, b) => {
    const x = get(a, firstSeen);
    const y = get(b, firstSeen);
    if (x < y) return -1 * sign;
    if (x > y) return 1 * sign;
    return 0;
  });
}

// The Advisor's table view (Sprint 11): one row per finding — what, where,
// how much space, impact score, how long open — with a selection for bulk
// snooze or archive (e.g. all 152 unused indexes on a reporting schema).
export default function AdvisorTable({ targetId, findings, firstSeen, states, onRemoved }) {
  const { t } = useTranslation("priorities");
  const confirm = useConfirm();
  const canWrite = useCan("dba");
  const invalidate = useInvalidateFindingViews(targetId);
  const [sortKey, setSortKey] = useState("score");
  const [sortDir, setSortDir] = useState("desc");
  const [selected, setSelected] = useState(() => new Set());
  const [snoozeDate, setSnoozeDate] = useState(() => dateInputValue(30));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  const rows = sortFindings(findings, sortKey, sortDir, firstSeen);
  const visibleIds = new Set(rows.map((f) => f.id));
  // A selection only ever covers what's on screen (a filter change drops
  // hidden rows from it).
  const chosen = rows.filter((f) => selected.has(f.id));
  const allChosen = rows.length > 0 && chosen.length === rows.length;

  const handleSort = (column) => {
    if (column === sortKey) setSortDir(sortDir === "asc" ? "desc" : "asc");
    else {
      setSortKey(column);
      setSortDir(column === "title" ? "asc" : "desc");
    }
  };

  const toggle = (id) => {
    const next = new Set([...selected].filter((x) => visibleIds.has(x)));
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setSelected(next);
  };

  const toggleAll = () => setSelected(allChosen ? new Set() : new Set(rows.map((f) => f.id)));

  const run = (payload) => {
    setBusy(true);
    setError(null);
    return api
      .bulkFindingAction(targetId, payload)
      .then(() => {
        onRemoved(chosen.map((f) => f.id));
        setSelected(new Set());
        invalidate();
      })
      .catch((err) => setError(err.message))
      .finally(() => setBusy(false));
  };

  const snooze = () => run({ action: "snooze", findings: chosen, snoozed_until: snoozeUntilIso(snoozeDate) });

  const archive = async () => {
    const ok = await confirm({
      title: t("bulk.archiveTitle", { count: chosen.length }),
      message: t("bulk.archiveMessage"),
      confirmLabel: t("common:actions.archive"),
    });
    if (ok) run({ action: "archive", findings: chosen });
  };

  return (
    <div className={styles.wrap}>
      {/* Snooze and archive need the dba role (Sprint 16). */}
      {canWrite && (
      <div className={styles.bulkBar} aria-live="polite">
        <span className={styles.selectedCount}>{t("bulk.selected", { count: chosen.length })}</span>
        <label className={styles.snoozeLabel}>
          {t("bulk.snoozeUntil")}
          <input
            type="date"
            value={snoozeDate}
            min={dateInputValue(1)}
            onChange={(e) => setSnoozeDate(e.target.value)}
          />
        </label>
        <button
          type="button"
          className="button-secondary button-sm"
          onClick={snooze}
          disabled={busy || chosen.length === 0 || !snoozeDate}
        >
          {t("bulk.snooze")}
        </button>
        <button type="button" className="button-secondary button-sm" onClick={archive} disabled={busy || chosen.length === 0}>
          {t("bulk.archive")}
        </button>
      </div>
      )}
      {error && <Alert tone="critical">{error}</Alert>}
      <TableScroll label={t("table.label")}>
        <table className={tableStyles.table}>
          <thead>
            <tr>
              <th scope="col" className={`${tableStyles.th} ${styles.checkCol}`}>
                <input
                  type="checkbox"
                  checked={allChosen}
                  onChange={toggleAll}
                  aria-label={t("bulk.selectAll")}
                />
              </th>
              <SortHeader column="title" sortKey={sortKey} sortDir={sortDir} onSort={handleSort}>
                {t("table.finding")}
              </SortHeader>
              <th scope="col" className={tableStyles.th}>
                {t("table.object")}
              </th>
              <SortHeader column="size" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} numeric>
                {t("table.size")}
              </SortHeader>
              <SortHeader column="score" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} numeric>
                {t("table.impact")}
              </SortHeader>
              <SortHeader column="age" sortKey={sortKey} sortDir={sortDir} onSort={handleSort}>
                {t("table.age")}
              </SortHeader>
              <th scope="col" className={tableStyles.th}>
                {t("table.owner")}
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.map((finding) => {
              const isChosen = selected.has(finding.id);
              const object =
                finding.schema_name && finding.table_name ? `${finding.schema_name}.${finding.table_name}` : "—";
              return (
                <tr key={finding.id} className={isChosen ? tableStyles.selected : undefined}>
                  <td className={`${tableStyles.td} ${styles.checkCol}`}>
                    <input
                      type="checkbox"
                      checked={isChosen}
                      onChange={() => toggle(finding.id)}
                      aria-label={t("bulk.selectOne", { title: finding.title })}
                    />
                  </td>
                  <td className={tableStyles.td}>
                    <div className={styles.findingCell}>
                      <SeverityBadge severity={finding.severity} />
                      <span className={styles.title}>{finding.title}</span>
                    </div>
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.mono} ${styles.object}`} title={object}>
                    {object}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric}`}>
                    {finding.priority?.impact_bytes ? formatBytes(finding.priority.impact_bytes) : "—"}
                  </td>
                  <td
                    className={`${tableStyles.td} ${tableStyles.numeric}`}
                    title={priorityReason(finding.priority, t)}
                  >
                    {finding.priority ? Math.round(finding.priority.score) : "—"}
                  </td>
                  <td className={tableStyles.td}>
                    {firstSeen[finding.id] ? formatRelativeTime(firstSeen[finding.id]) : "—"}
                  </td>
                  <td className={tableStyles.td}>{states[finding.id]?.owner ?? ""}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </TableScroll>
    </div>
  );
}
