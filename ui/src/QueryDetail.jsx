import { useState } from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api } from "./api";
import { formatBytes, formatMs } from "./format";
import { targetKey } from "./queryClient";
import TrendChart from "./TrendChart";
import PlanStats from "./PlanStats";
import { useMode } from "./ModeContext";
import {
  Alert,
  CopyButton,
  Dialog,
  Skeleton,
  Stat,
  TimeRangePicker,
  pickTimeRange,
  rememberTimeRange,
} from "./components";
import styles from "./QueryDetail.module.css";

const RANGE_HOURS = [24, 24 * 7];
const DEFAULT_HOURS = 24 * 7;

const blocksToBytes = (blocks, blockSize) => (blocks == null ? null : blocks * (blockSize || 8192));
const pct = (value) => (value == null ? "—" : value < 0.1 ? "<0.1%" : `${value.toFixed(1)}%`);

// Points for one TrendChart from the Query History intervals, skipping
// intervals without the value (recorded before Sprint 13's extra columns).
function series(points, pick) {
  return points.filter((p) => pick(p) != null).map((p) => ({ ts: p.ts, value: pick(p) }));
}

// Slow runs of this statement found in the server log (Sprint 15), with
// their auto_explain plan (literals masked) shown as plan statistics.
function LogPlans({ targetId, queryid }) {
  const { t, i18n } = useTranslation("queries");
  const [openId, setOpenId] = useState(null);
  const { data, error } = useQuery({
    queryKey: targetKey(targetId, "log-plans", queryid),
    queryFn: ({ signal }) => api.getLogPlans(targetId, queryid, { signal }),
  });
  if (error) return <Alert tone="critical" compact>{error.message}</Alert>;
  if (!data || (!data.has_source && data.plans.length === 0)) return null;
  const format = new Intl.DateTimeFormat(i18n.language, { dateStyle: "medium", timeStyle: "medium" });
  const open = data.plans.find((p) => p.id === openId);
  return (
    <section aria-labelledby="query-detail-log-plans">
      <h3 id="query-detail-log-plans" className={styles.groupTitle}>
        {t("detail.logPlans")}
      </h3>
      {data.plans.length === 0 ? (
        <p className={styles.note}>{t("detail.noLogPlans")}</p>
      ) : (
        <ul className={styles.planList}>
          {data.plans.map((plan) => (
            <li key={plan.id} className={styles.planItem}>
              <span>
                {format.format(new Date(plan.at))} · {formatMs(plan.duration_ms)}
                {plan.matched_by === "shape" && <span className={styles.meta}> · {t("detail.matchedByShape")}</span>}
              </span>
              {plan.plan ? (
                <button
                  type="button"
                  className="button-secondary button-sm"
                  onClick={() => setOpenId(openId === plan.id ? null : plan.id)}
                  aria-expanded={openId === plan.id}
                >
                  {openId === plan.id ? t("detail.hidePlan") : t("detail.showPlan")}
                </button>
              ) : (
                <span className={styles.meta}>{t("detail.noPlan")}</span>
              )}
            </li>
          ))}
        </ul>
      )}
      {open?.plan && <PlanStats plan={open.plan} />}
    </section>
  );
}

// One statement (Sprint 13): its live totals with tail latency and I/O from
// pg_stat_statements, plus its Query History intervals as small charts.
// Opened from Query Intelligence; the queryid stays in the URL (?query=) so
// the view can be shared.
export default function QueryDetail({ targetId, queryid, onClose, onExplain, onAnalyzeWithAi }) {
  const { t } = useTranslation("queries");
  // Simple: the query, calls, mean, max and DB time, and the mean and calls
  // charts. Advanced adds the queryid, spread, tail, planning time, I/O,
  // the slow runs from the log and the other charts.
  const advanced = useMode() === "advanced";
  // Starts on the range last used for this database (UX3), within 24 h / 7 days.
  const [hours, setHours] = useState(() => pickTimeRange(null, targetId, RANGE_HOURS, DEFAULT_HOURS));

  const { data, error, isPending } = useQuery({
    queryKey: targetKey(targetId, "query-detail", queryid, hours),
    queryFn: ({ signal }) => api.getQueryDetail(targetId, queryid, hours, { signal }),
    placeholderData: keepPreviousData,
  });

  const live = data?.live;
  const blockSize = data?.block_size;
  const points = data?.points ?? [];
  const sharedTotal = live && live.shared_blks_hit != null ? live.shared_blks_hit + (live.shared_blks_read ?? 0) : null;
  const cacheHit = sharedTotal ? (100 * live.shared_blks_hit) / sharedTotal : null;
  const planMean = live?.total_plan_ms != null && live.calls ? live.total_plan_ms / live.calls : null;
  const tail = live?.stddev_exec_ms != null ? live.mean_exec_ms + 2 * live.stddev_exec_ms : null;

  const footer = live && (onExplain || onAnalyzeWithAi) && (
    <>
      {onExplain && (
        <button type="button" className="button-secondary" onClick={() => onExplain(live.query)}>
          {t("intelligence.loadIntoExplain")}
        </button>
      )}
      {onAnalyzeWithAi && (
        <button type="button" className="button-secondary" onClick={() => onAnalyzeWithAi(live.query)}>
          {t("intelligence.analyzeWithAi")}
        </button>
      )}
    </>
  );

  return (
    <Dialog open onClose={onClose} title={t("detail.title")} size="lg" footer={footer}>
      {error && <Alert tone="critical">{error.message}</Alert>}
      {isPending && <Skeleton lines={6} label={t("detail.loading")} />}

      {data && (
        <div className={styles.body}>
          {!data.enabled && data.message && (
            <Alert tone="info" compact>
              {data.message}
            </Alert>
          )}
          {data.enabled && !live && (
            <Alert tone="info" compact>
              {t("detail.notLive")}
            </Alert>
          )}

          {live && (
            <>
              <div className={styles.queryBox}>
                <pre className={styles.query}>{live.query}</pre>
                <CopyButton text={live.query} label={t("detail.copyQuery")} />
              </div>
              {advanced && <p className={styles.meta}>{t("detail.queryid", { id: data.queryid })}</p>}

              <section aria-labelledby="query-detail-latency">
                <h3 id="query-detail-latency" className={styles.groupTitle}>
                  {t("detail.latency")}
                </h3>
                <div className={styles.stats}>
                  <Stat label={t("detail.calls")} value={live.calls.toLocaleString()} />
                  <Stat label={t("detail.mean")} value={formatMs(live.mean_exec_ms)} />
                  {advanced && <Stat label={t("detail.stddev")} value={formatMs(live.stddev_exec_ms)} />}
                  {advanced && <Stat label={t("detail.min")} value={formatMs(live.min_exec_ms)} />}
                  <Stat label={t("detail.max")} value={formatMs(live.max_exec_ms)} hint={t("detail.maxHint")} />
                  {advanced && <Stat label={t("detail.tail")} value={formatMs(tail)} hint={t("detail.tailHint")} />}
                  {advanced && <Stat label={t("detail.plan")} value={formatMs(planMean)} />}
                  <Stat label={t("detail.dbTime")} value={pct(live.db_time_pct)} />
                </div>
              </section>

              {advanced && (
              <section aria-labelledby="query-detail-io">
                <h3 id="query-detail-io" className={styles.groupTitle}>
                  {t("detail.io")}
                </h3>
                <div className={styles.stats}>
                  <Stat label={t("detail.cacheHit")} value={pct(cacheHit)} />
                  <Stat
                    label={t("detail.diskRead")}
                    value={formatBytes(blocksToBytes(live.shared_blks_read, blockSize))}
                    hint={live.blk_read_ms != null ? t("detail.readTime", { time: formatMs(live.blk_read_ms) }) : null}
                  />
                  <Stat label={t("detail.tempWritten")} value={formatBytes(blocksToBytes(live.temp_blks_written, blockSize))} />
                  <Stat label={t("detail.wal")} value={formatBytes(live.wal_bytes)} />
                  <Stat
                    label={t("detail.rowsPerCall")}
                    value={live.calls ? (live.rows / live.calls).toFixed(1) : "—"}
                  />
                </div>
              </section>
              )}
            </>
          )}

          {advanced && <LogPlans targetId={targetId} queryid={queryid} />}

          <section aria-labelledby="query-detail-history" className={styles.history}>
            <div className={styles.historyHeader}>
              <h3 id="query-detail-history" className={styles.groupTitle}>
                {t("detail.history")}
              </h3>
              <TimeRangePicker
                size="sm"
                options={RANGE_HOURS}
                value={hours}
                onChange={(value) => {
                  rememberTimeRange(targetId, value);
                  setHours(value);
                }}
              />
            </div>
            {!data.tracked ? (
              <p className={styles.note}>{t("detail.notTracked")}</p>
            ) : (
              <div className={styles.charts}>
                <TrendChart
                  label={t("detail.chart.mean")}
                  unit="ms"
                  points={series(points, (p) => p.mean_exec_ms)}
                  showCoverage={false}
                />
                {advanced && (
                  <TrendChart
                    label={t("detail.chart.spread")}
                    unit="ms"
                    points={series(points, (p) => p.stddev_exec_ms)}
                    showCoverage={false}
                  />
                )}
                <TrendChart
                  label={t("detail.chart.calls")}
                  unit=""
                  points={series(points, (p) => p.calls)}
                  showCoverage={false}
                />
                {advanced && (
                  <TrendChart
                    label={t("detail.chart.diskRead")}
                    unit="bytes"
                    points={series(points, (p) => blocksToBytes(p.shared_blks_read, blockSize))}
                    showCoverage={false}
                  />
                )}
                {advanced && (
                  <TrendChart
                    label={t("detail.chart.tempWritten")}
                    unit="bytes"
                    points={series(points, (p) => blocksToBytes(p.temp_blks_written, blockSize))}
                    showCoverage={false}
                  />
                )}
              </div>
            )}
          </section>
        </div>
      )}
    </Dialog>
  );
}
