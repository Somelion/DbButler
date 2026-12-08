import { useTranslation } from "react-i18next";
import i18n from "./i18n";
import styles from "./ChartWaiting.module.css";

// A line needs this many samples.
export const MIN_CHART_POINTS = 2;

// The chart's place while it doesn't have enough samples to draw a line:
// how many there are so far (and when the last one came), how many it
// needs, and whether the screen fills it in by itself (`live`: the screen
// polls) — so nobody stares at a bare "Collecting data…" wondering whether
// anything will happen.
//   points: the samples the chart has (any array of { ts })
export default function ChartWaiting({ points = [], live = false, className, children }) {
  const { t } = useTranslation("trends");
  const count = points.length;
  const last = count > 0 ? points[count - 1].ts : null;
  const lastText = last
    ? new Date(last).toLocaleString(i18n.language, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })
    : null;
  return (
    <div className={[styles.waiting, className].filter(Boolean).join(" ")} role="status">
      <span className={styles.title}>
        {live && <span className={styles.pulse} aria-hidden="true" />}
        {count === 0
          ? t("chart.waitingNone", { needed: MIN_CHART_POINTS })
          : t("chart.waitingSome", { count, needed: MIN_CHART_POINTS, time: lastText })}
      </span>
      <span className={styles.note}>{live ? t("chart.waitingLive") : t("chart.waitingLater")}</span>
      {children}
    </div>
  );
}
