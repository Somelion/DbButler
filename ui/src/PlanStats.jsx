import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { formatBytes, formatMs } from "./format";
import { parsePlan } from "./planParser";
import { Badge, Stat } from "./components";
import tableStyles from "./components/Table.module.css";
import styles from "./PlanStats.module.css";

// PostgreSQL's page size; plans count buffers in pages.
const PAGE_BYTES = 8192;
// A row estimate this many times off is worth pointing at.
const MISESTIMATE_ATTENTION = 10;
const TOP_NODES = 5;

const pages = (count) => formatBytes(count * PAGE_BYTES);
const pct = (part, whole) => (whole > 0 && part != null ? (100 * part) / whole : null);
const formatPct = (value) => (value == null ? "—" : value < 0.1 ? "<0.1%" : `${value.toFixed(1)}%`);
const formatCount = (value) => (value == null ? "—" : Math.round(value).toLocaleString());

// Notes on one node: never executed, a bad row estimate, a spill to disk,
// rows thrown away by a filter.
function NodeNotes({ node }) {
  const { t } = useTranslation("common");
  const notes = [];
  if (node.neverExecuted) notes.push(<Badge key="never">{t("planStats.neverExecuted")}</Badge>);
  if (node.misestimate && node.misestimate.factor >= MISESTIMATE_ATTENTION) {
    notes.push(
      <Badge key="est" tone="attention">
        {t(node.misestimate.under ? "planStats.underestimated" : "planStats.overestimated", {
          factor: formatCount(node.misestimate.factor),
        })}
      </Badge>
    );
  }
  if (node.spill) {
    notes.push(
      <Badge key="spill" tone="attention">
        {t("planStats.spilled")}
      </Badge>
    );
  }
  if (node.rowsRemoved > 0) {
    notes.push(<Badge key="removed">{t("planStats.rowsRemoved", { count: node.rowsRemoved })}</Badge>);
  }
  return notes.length ? <span className={styles.notes}>{notes}</span> : null;
}

// The heaviest nodes by their own time (or own cost, without ANALYZE), as
// bars of the whole.
function Hotspots({ nodes, analyzed, total }) {
  const { t } = useTranslation("common");
  const weight = (n) => (analyzed ? n.selfMs : n.selfCost) ?? 0;
  const top = [...nodes]
    .filter((n) => weight(n) > 0)
    .sort((a, b) => weight(b) - weight(a))
    .slice(0, TOP_NODES);
  if (top.length === 0) return null;
  return (
    <section className={styles.section}>
      <h4 className={styles.heading}>{t(analyzed ? "planStats.whereTime" : "planStats.whereCost")}</h4>
      <ol className={styles.hotspots}>
        {top.map((node) => {
          const share = Math.min(100, pct(weight(node), total) ?? 0);
          return (
            <li key={node.id} className={styles.hotspot}>
              <span className={styles.hotspotLabel} title={node.label}>
                {node.label}
              </span>
              <span className={styles.bar} aria-hidden="true">
                <span className={styles.barFill} style={{ width: `${share}%` }} />
              </span>
              <span className={styles.hotspotValue}>
                {analyzed ? formatMs(node.selfMs) : formatCount(node.selfCost)} · {formatPct(share)}
              </span>
            </li>
          );
        })}
      </ol>
    </section>
  );
}

// Every node of the plan as an indented table: own time and share, rows
// against the estimate, loops, buffers and notes.
function NodeTable({ nodes, analyzed, total, hasBuffers }) {
  const { t } = useTranslation("common");
  return (
    <section className={styles.section}>
      <h4 className={styles.heading}>{t("planStats.nodes")}</h4>
      <div className={tableStyles.wrap}>
        <table className={tableStyles.table}>
          <thead>
            <tr>
              <th className={tableStyles.th} scope="col">
                {t("planStats.node")}
              </th>
              <th className={`${tableStyles.th} ${tableStyles.numeric}`} scope="col">
                {t(analyzed ? "planStats.selfTime" : "planStats.selfCost")}
              </th>
              <th className={`${tableStyles.th} ${tableStyles.numeric}`} scope="col">
                {t("planStats.share")}
              </th>
              {analyzed && (
                <th className={`${tableStyles.th} ${tableStyles.numeric}`} scope="col">
                  {t("planStats.actualRows")}
                </th>
              )}
              <th className={`${tableStyles.th} ${tableStyles.numeric}`} scope="col">
                {t("planStats.estimatedRows")}
              </th>
              {analyzed && (
                <th className={`${tableStyles.th} ${tableStyles.numeric}`} scope="col">
                  {t("planStats.loops")}
                </th>
              )}
              {hasBuffers && (
                <th className={`${tableStyles.th} ${tableStyles.numeric}`} scope="col">
                  {t("planStats.buffers")}
                </th>
              )}
              <th className={tableStyles.th} scope="col">
                {t("planStats.notes")}
              </th>
            </tr>
          </thead>
          <tbody>
            {nodes.map((node) => {
              const self = analyzed ? node.selfMs : node.selfCost;
              return (
                <tr key={node.id} className={tableStyles.row}>
                  <td className={`${tableStyles.td} ${tableStyles.mono}`}>
                    <span className={styles.nodeLabel} style={{ paddingLeft: `${node.depth * 14}px` }}>
                      {node.depth > 0 && (
                        <span className={styles.branch} aria-hidden="true">
                          ↳{" "}
                        </span>
                      )}
                      {node.label}
                    </span>
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric}`}>
                    {analyzed ? formatMs(self) : formatCount(self)}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.numeric}`}>{formatPct(pct(self, total))}</td>
                  {analyzed && (
                    <td className={`${tableStyles.td} ${tableStyles.numeric}`}>{formatCount(node.actualRows)}</td>
                  )}
                  <td className={`${tableStyles.td} ${tableStyles.numeric}`}>{formatCount(node.planRows)}</td>
                  {analyzed && (
                    <td className={`${tableStyles.td} ${tableStyles.numeric}`}>{formatCount(node.loops)}</td>
                  )}
                  {hasBuffers && (
                    <td className={`${tableStyles.td} ${tableStyles.numeric}`}>
                      {node.selfBuffers
                        ? t("planStats.buffersCell", {
                            hit: formatCount(node.selfBuffers.hit),
                            read: formatCount(node.selfBuffers.read),
                          })
                        : "—"}
                    </td>
                  )}
                  <td className={tableStyles.td}>
                    <NodeNotes node={node} />
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {analyzed && <p className={styles.footnote}>{t("planStats.footnote")}</p>}
    </section>
  );
}

// Statistics of one EXPLAIN plan, worked out in the browser from the plan
// itself (planParser.js): summary tiles, where the time goes, and the node
// tree. `plan` is EXPLAIN text output or EXPLAIN (FORMAT JSON) text.
export default function PlanStats({ plan }) {
  const { t } = useTranslation("common");
  const parsed = useMemo(() => parsePlan(plan), [plan]);
  if (!parsed) return <p className={styles.footnote}>{t("planStats.unreadable")}</p>;

  const { nodes, summary } = parsed;
  const { analyzed, buffers, temp } = summary;
  const total = analyzed ? summary.executionMs : summary.totalCost;
  const shared = buffers ? buffers.hit + buffers.read : 0;
  const cacheHit = shared > 0 ? (100 * buffers.hit) / shared : null;
  const worst = nodes.reduce(
    (max, n) => (n.misestimate && n.misestimate.factor > (max?.misestimate.factor ?? 0) ? n : max),
    null
  );

  return (
    <div className={styles.root}>
      <div className={styles.stats}>
        {analyzed && <Stat label={t("planStats.executionTime")} value={formatMs(summary.executionMs)} />}
        {summary.planningMs != null && <Stat label={t("planStats.planningTime")} value={formatMs(summary.planningMs)} />}
        <Stat
          label={t(analyzed ? "planStats.rowsReturned" : "planStats.rowsEstimated")}
          value={formatCount(summary.rows)}
        />
        <Stat label={t("planStats.totalCost")} value={formatCount(summary.totalCost)} hint={t("planStats.costHint")} />
        {buffers && (
          <Stat
            label={t("planStats.cacheHit")}
            value={formatPct(cacheHit)}
            hint={t("planStats.cacheHitHint", { hit: pages(buffers.hit), read: pages(buffers.read) })}
            tone={cacheHit != null && cacheHit < 90 ? "attention" : undefined}
          />
        )}
        {temp && (
          <Stat
            label={t("planStats.tempFiles")}
            value={pages(temp.written + temp.read)}
            hint={t("planStats.tempHint", { written: pages(temp.written), read: pages(temp.read) })}
            tone="attention"
          />
        )}
        {worst && (
          <Stat
            label={t("planStats.worstEstimate")}
            value={`×${formatCount(worst.misestimate.factor)}`}
            hint={worst.label}
            tone={worst.misestimate.factor >= MISESTIMATE_ATTENTION ? "attention" : undefined}
          />
        )}
        <Stat label={t("planStats.nodeCount")} value={summary.nodeCount} />
        {summary.jitMs != null && (
          <Stat
            label={t("planStats.jit")}
            value={formatMs(summary.jitMs)}
            hint={t("planStats.jitHint", { count: summary.jitFunctions ?? 0 })}
          />
        )}
      </div>
      <Hotspots nodes={nodes} analyzed={analyzed} total={total} />
      <NodeTable nodes={nodes} analyzed={analyzed} total={total} hasBuffers={Boolean(buffers)} />
    </div>
  );
}
