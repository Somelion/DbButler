import { useId, useRef, useState } from "react";
import i18n from "./i18n";
import { useTranslation } from "react-i18next";
import styles from "./MultiTrendChart.module.css";
import { formatMetricValue } from "./format";
import { findNearestPoint, useTimeChartInteraction } from "./useTimeChartInteraction";
import { useElementSize, useFullScreen } from "./useFullScreen";
import ChartTooltip, { chartTooltipStyles } from "./ChartTooltip";
import ChartFullScreenButton from "./ChartFullScreenButton";
import { commonGaps, coverageText, segmentedPath, splitAtGaps } from "./chartGaps";

// Default layout, in viewBox units; in full screen the viewBox is the
// plot's real pixel size instead, so lines and axis text keep their size
// rather than being scaled up with the window.
const DEFAULT_W = 640;
const DEFAULT_H = 220;
const PAD_L = 46;
const PAD_R = 12;
const PAD_TOP = 12;
const PAD_BOTTOM = 28;
// Axis text, in viewBox units (≈ px at the chart's usual width). 11 is the
// app's type floor (UX2); it was 9.5 / 10.
const TICK_FONT = 11;

// Fixed categorical order, never cycled — matches the app's severity
// vocabulary in spirit (identity, not magnitude), assigned by selection
// order. Selection is capped at this length so colors never repeat. The
// values are the theme's data-series tokens, so each line holds contrast in
// light and dark alike.
export const MULTI_TREND_PALETTE = [
  "var(--chart-1)", // blue
  "var(--chart-2)", // orange
  "var(--chart-3)", // green
  "var(--chart-4)", // magenta
  "var(--chart-5)", // teal
  "var(--chart-6)", // red
];

function formatTick(ts) {
  return new Date(ts).toLocaleString(i18n.language, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

const colorAt = (i) => MULTI_TREND_PALETTE[i % MULTI_TREND_PALETTE.length];

// `windowHours`: the range the screen asked for, for the "data covers …"
// line (see chartGaps.js::coverageText). `title` names the chart in full
// screen, where the caller's own card heading is out of sight.
export default function MultiTrendChart({ unit, series, windowHours = null, showCoverage = true, title = null }) {
  const { t } = useTranslation("trends");
  const allPoints = series.flatMap((s) => s.points);

  if (allPoints.length < 2) {
    return (
      <div className={styles.placeholder}>
        <span className={styles.placeholderText}>{t("chart.notEnoughData")}</span>
      </div>
    );
  }

  const times = allPoints.map((p) => new Date(p.ts).getTime());
  const fullMin = Math.min(...times);
  const fullMax = Math.max(...times);

  return (
    <Chart
      unit={unit}
      series={series}
      fullMin={fullMin}
      fullMax={fullMax}
      windowHours={windowHours}
      showCoverage={showCoverage}
      title={title}
    />
  );
}

function Chart({ unit, series, fullMin, fullMax, windowHours, showCoverage, title }) {
  const { t } = useTranslation("trends");
  const rootRef = useRef(null);
  const fullScreen = useFullScreen(rootRef);
  const [plotEl, setPlotEl] = useState(null);
  const size = useElementSize(plotEl, fullScreen.on);
  const W = size?.width ?? DEFAULT_W;
  const H = size?.height ?? DEFAULT_H;
  const BOTTOM_Y = H - PAD_BOTTOM;

  const clipId = useId();
  const { svgRef, min, max, isZoomed, isYZoomed, resetZoom, dragBox, hoverT, withYScale } = useTimeChartInteraction({
    fullMin,
    fullMax,
    width: W,
    padLeft: PAD_L,
    padRight: PAD_R,
    padTop: PAD_TOP,
    bottomY: BOTTOM_Y,
  });

  const visibleSeries = series.map((s) => ({
    ...s,
    points: s.points.filter((p) => {
      const t = new Date(p.ts).getTime();
      return t >= min && t <= max;
    }),
  }));
  const visibleValues = visibleSeries.flatMap((s) => s.points.map((p) => p.value));
  // Each line breaks at its own collection gaps; only stretches where no
  // series has data are shaded (chartGaps.js). Steps come from the full
  // series so zooming doesn't change what counts as a gap.
  const seriesSteps = series.map((s) => splitAtGaps(s.points).step);
  const sharedGaps = commonGaps(visibleSeries.map((s) => s.points));
  const coverage = showCoverage
    ? coverageText(
        series.map((s) => s.points),
        windowHours
      )
    : null;

  const xAt = (t) => PAD_L + ((t - min) / Math.max(max - min, 1)) * (W - PAD_L - PAD_R);

  // One root for every state, so a zoom that empties the chart doesn't
  // swap the element out from under browser full screen.
  const frame = (body) => (
    <div
      ref={rootRef}
      className={fullScreen.on ? `${styles.root} ${styles.fullscreen}` : styles.root}
      role={fullScreen.on ? "dialog" : undefined}
      aria-modal={fullScreen.on ? "true" : undefined}
      aria-label={fullScreen.on ? (title ?? t("chart.fullScreen")) : undefined}
    >
      {fullScreen.on && title && <h2 className={styles.title}>{title}</h2>}
      <div className={styles.toolbar}>
        {isZoomed && (
          <button type="button" className={`button-secondary ${styles.resetZoom}`} onClick={resetZoom}>
            {t("chart.resetZoom")}
          </button>
        )}
        <ChartFullScreenButton fullScreen={fullScreen} className={styles.fullScreenButton} />
      </div>
      {body}
    </div>
  );

  if (visibleValues.length === 0) {
    return frame(
      <div className={styles.placeholder}>
        <span className={styles.placeholderText}>{t("chart.noDataInRange")}</span>
      </div>
    );
  }

  const vMin = Math.min(...visibleValues);
  const vMax = Math.max(...visibleValues);
  const vPad = (vMax - vMin) * 0.1 || Math.abs(vMax) * 0.1 || 1;
  // Anchor non-negative data at 0; padding below it would draw a meaningless
  // negative axis label (e.g. "-180,230 calls").
  // A value zoom (drag a box) replaces this fitted range.
  const { yMin, yMax, handlers } = withYScale(vMin >= 0 ? 0 : vMin - vPad, vMax + vPad);
  // Only clip under a value zoom — unzoomed, a sample at 0 sits on the
  // bottom edge and clipping would cut its line and dot in half.
  const clip = isYZoomed ? `url(#${clipId})` : undefined;
  const yAt = (v) => BOTTOM_Y - ((v - yMin) / Math.max(yMax - yMin, 0.0001)) * (BOTTOM_Y - PAD_TOP);

  const yTicks = [yMax, (yMin + yMax) / 2, yMin];

  // One nearest point per series at the hovered time, for a multi-line tooltip.
  const hoverPoints =
    hoverT != null
      ? visibleSeries
          .map((s, i) => {
            const point = s.points.length ? findNearestPoint(s.points, hoverT) : null;
            return point ? { name: s.name, point, color: colorAt(i) } : null;
          })
          .filter(Boolean)
      : [];
  const hoverAnchorX = hoverPoints.length ? xAt(new Date(hoverPoints[0].point.ts).getTime()) : null;

  // The SVG is one image to assistive tech; this sentence stands in for the
  // lines (the legend below repeats each series' latest value as text too).
  const latestBySeries = series.map((s) => {
    const last = s.points[s.points.length - 1];
    return `${s.name} ${last ? formatMetricValue(last.value, unit) : t("chart.noData")}`;
  });
  const summary = t("chart.multiSummary", {
    count: series.length,
    from: formatTick(min),
    to: formatTick(max),
    latest: latestBySeries.join(", "),
  });

  return frame(
    <>
      <div ref={setPlotEl} className={styles.plot}>
        <svg ref={svgRef} viewBox={`0 0 ${W} ${H}`} className={styles.svg} role="img" aria-label={summary} {...handlers}>
          <defs>
            <clipPath id={clipId}>
              <rect x={PAD_L} y={PAD_TOP} width={W - PAD_L - PAD_R} height={BOTTOM_Y - PAD_TOP} />
            </clipPath>
          </defs>
          {yTicks.map((v, i) => (
            <g key={i}>
              <line x1={PAD_L} y1={yAt(v)} x2={W - PAD_R} y2={yAt(v)} stroke="var(--chart-grid)" strokeWidth="1" />
              <text x={PAD_L - 6} y={yAt(v) + 3} textAnchor="end" fontSize={TICK_FONT} fill="var(--text-muted)">
                {formatMetricValue(v, unit)}
              </text>
            </g>
          ))}

          {sharedGaps.map(([from, to]) => (
            <rect
              key={from}
              x={xAt(from)}
              y={PAD_TOP}
              width={Math.max(xAt(to) - xAt(from), 1)}
              height={BOTTOM_Y - PAD_TOP}
              className={styles.gap}
            >
              <title>{t("chart.gapTitle", { from: formatTick(from), to: formatTick(to) })}</title>
            </rect>
          ))}

          {visibleSeries.map((s, i) => {
            if (s.points.length === 0) return null;
            const color = colorAt(i);
            const { segments } = splitAtGaps(s.points, seriesSteps[i]);
            const last = s.points[s.points.length - 1];
            return (
              <g key={s.name} clipPath={clip}>
                <path
                  d={segmentedPath(segments, xAt, yAt)}
                  fill="none"
                  stroke={color}
                  strokeWidth="2"
                  strokeLinejoin="round"
                  strokeLinecap="round"
                />
                {segments
                  .filter((segment) => segment.length === 1)
                  .map(([p]) => (
                    <circle key={p.ts} cx={xAt(new Date(p.ts).getTime())} cy={yAt(p.value)} r="2" fill={color} />
                  ))}
                <circle
                  cx={xAt(new Date(last.ts).getTime())}
                  cy={yAt(last.value)}
                  r="3.5"
                  fill={color}
                  stroke="var(--card)"
                  strokeWidth="1.5"
                />
              </g>
            );
          })}

          {hoverAnchorX != null && (
            <line
              x1={hoverAnchorX}
              y1={PAD_TOP}
              x2={hoverAnchorX}
              y2={BOTTOM_Y}
              stroke="var(--text-muted)"
              strokeWidth="1"
              strokeDasharray="3,3"
            />
          )}
          {hoverPoints.map(({ point, color }, i) => (
            <circle
              key={i}
              cx={xAt(new Date(point.ts).getTime())}
              cy={yAt(point.value)}
              clipPath={clip}
              r="4.5"
              fill={color}
              stroke="var(--card)"
              strokeWidth="2"
            />
          ))}

          {dragBox && (
            <rect
              x={dragBox.x1}
              y={dragBox.y1}
              width={dragBox.x2 - dragBox.x1}
              height={dragBox.y2 - dragBox.y1}
              fill="var(--accent)"
              opacity="0.12"
            />
          )}

          <text x={PAD_L} y={H - 6} fontSize={TICK_FONT} fill="var(--text-muted)">
            {formatTick(min)}
          </text>
          <text x={W - PAD_R} y={H - 6} textAnchor="end" fontSize={TICK_FONT} fill="var(--text-muted)">
            {formatTick(max)}
          </text>
        </svg>

        {hoverPoints.length > 0 && (
          <ChartTooltip xPercent={(hoverAnchorX / W) * 100}>
            <span className={chartTooltipStyles.time}>{formatTick(hoverPoints[0].point.ts)}</span>
            {hoverPoints.map(({ name, point, color }) => (
              <span key={name} className={styles.tooltipRow} style={{ "--series-color": color }}>
                <span className={styles.tooltipDot} />
                <span className={styles.seriesName}>{name}</span>
                <span className={chartTooltipStyles.value}>{formatMetricValue(point.value, unit)}</span>
              </span>
            ))}
          </ChartTooltip>
        )}
      </div>

      <ul className={styles.legend} aria-label={t("chart.legend")}>
        {series.map((s, i) => {
          const last = s.points[s.points.length - 1];
          return (
            <li key={s.name} className={styles.legendItem} style={{ "--series-color": colorAt(i) }}>
              <span className={styles.legendSwatch} aria-hidden="true" />
              <span className={styles.seriesName}>{s.name}</span>
              <span className={styles.legendValue}>{last ? formatMetricValue(last.value, unit) : "—"}</span>
            </li>
          );
        })}
      </ul>

      {coverage && (
        <span className={coverage.partial ? `${styles.coverage} ${styles.coveragePartial}` : styles.coverage}>
          {coverage.text}
        </span>
      )}
    </>
  );
}
