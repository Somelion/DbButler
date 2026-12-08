import { useId, useRef, useState } from "react";
import i18n from "./i18n";
import { useTranslation } from "react-i18next";
import styles from "./TrendChart.module.css";
import { formatMetricValue } from "./format";
import { findNearestPoint, useTimeChartInteraction } from "./useTimeChartInteraction";
import { useElementSize, useFullScreen } from "./useFullScreen";
import ChartTooltip, { chartTooltipStyles } from "./ChartTooltip";
import ChartFullScreenButton from "./ChartFullScreenButton";
import ChartWaiting, { MIN_CHART_POINTS } from "./ChartWaiting";
import { coverageText, segmentedPath, splitAtGaps } from "./chartGaps";

// Default layout, in viewBox units; in full screen the viewBox is the
// plot's real pixel size instead (so lines don't get scaled up).
const DEFAULT_W = 520;
const DEFAULT_H = 150;
const PAD_L = 6;
const PAD_R = 6;
const PAD_TOP = 10;
// Axis labels are HTML below/over the SVG (not <text> inside it): the SVG
// scales with its card's width, and text inside it scaled with it — on a
// full-width card the time labels came out at over twice the page's font.
const PAD_BOTTOM = 4;

function formatTick(ts) {
  return new Date(ts).toLocaleString(i18n.language, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

// `bare` skips the card wrapper (background/border/padding) so a caller that
// already renders its own card — Dashboard's cache-hit-rate widget — can
// embed the chart without nesting a card inside a card. `footer` is an
// optional caption below the chart (Trends' capacity-forecast text) — null
// for every other caller, so this is a no-op change for them. `windowHours`
// is the range the screen asked for, used by the "data covers …" line under
// the chart (without it the window runs from the first sample to now).
// `live`: the screen polls for new samples, so a chart still waiting for
// enough of them says it will fill in by itself (ChartWaiting).
export default function TrendChart({
  label,
  unit,
  points,
  thresholdMin,
  thresholdMax,
  bare = false,
  footer = null,
  windowHours = null,
  showCoverage = true,
  baseline = null,
  live = false,
}) {
  const { t } = useTranslation("trends");
  const latest = points.length ? points[points.length - 1].value : null;
  const latestText = formatMetricValue(latest, unit);
  // Off for series that only get a sample when something happened (Query
  // History skips idle intervals), where "covers 35 min" would read as an
  // outage.
  const coverage = showCoverage && points.length >= 2 ? coverageText([points], windowHours) : null;
  const rootRef = useRef(null);
  const fullScreen = useFullScreen(rootRef);
  const rootClass = [bare ? styles.bare : styles.card, fullScreen.on && styles.fullscreen].filter(Boolean).join(" ");

  return (
    <div
      ref={rootRef}
      className={rootClass}
      role={fullScreen.on ? "dialog" : undefined}
      aria-modal={fullScreen.on ? "true" : undefined}
      aria-label={fullScreen.on ? label : undefined}
    >
      <div className={styles.header}>
        <span className={styles.label}>{label}</span>
        <span className={styles.headerEnd}>
          <span className={styles.latest}>{latestText}</span>
          {points.length >= 2 && <ChartFullScreenButton fullScreen={fullScreen} />}
        </span>
      </div>

      {points.length < MIN_CHART_POINTS ? (
        <ChartWaiting points={points} live={live} className={styles.placeholder} />
      ) : (
        <Chart
          label={label}
          latestText={latestText}
          points={points}
          unit={unit}
          thresholdMin={thresholdMin}
          thresholdMax={thresholdMax}
          baseline={baseline}
          fullScreen={fullScreen.on}
        />
      )}

      {baseline?.length > 0 && points.length >= 2 && (
        <span className={styles.baselineCaption}>
          <span className={styles.baselineSwatch} aria-hidden="true" />
          {t("chart.baselineCaption")}
        </span>
      )}

      {coverage && (
        <span className={coverage.partial ? `${styles.coverage} ${styles.coveragePartial}` : styles.coverage}>
          {coverage.text}
        </span>
      )}

      {footer}
    </div>
  );
}

const HOUR_MS = 3600 * 1000;

// The seasonal baseline (Sprint 13) as one shaded band per run of
// consecutive hours: an hour without enough history leaves a gap rather
// than a band drawn across it.
function baselineSegments(band) {
  const segments = [];
  let current = [];
  for (const point of band) {
    const t = new Date(point.ts).getTime();
    if (current.length && t - new Date(current[current.length - 1].ts).getTime() > HOUR_MS * 1.5) {
      segments.push(current);
      current = [];
    }
    current.push(point);
  }
  if (current.length) segments.push(current);
  return segments;
}

function Chart({ label, latestText, points, unit, thresholdMin, thresholdMax, baseline, fullScreen }) {
  const { t } = useTranslation("trends");
  const fullMin = new Date(points[0].ts).getTime();
  const fullMax = new Date(points[points.length - 1].ts).getTime();

  const [wrapEl, setWrapEl] = useState(null);
  const size = useElementSize(wrapEl, fullScreen);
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

  const visible = points.filter((p) => {
    const t = new Date(p.ts).getTime();
    return t >= min && t <= max;
  });

  const xAt = (t) => PAD_L + ((t - min) / Math.max(max - min, 1)) * (W - PAD_L - PAD_R);
  const tAt = (p) => new Date(p.ts).getTime();

  if (visible.length < 2) {
    return (
      <div className={styles.placeholder}>
        <span className={styles.placeholderText}>{t("chart.noDataInRange")}</span>
        {isZoomed && (
          <button type="button" className="button-secondary button-sm" onClick={resetZoom}>
            {t("chart.resetZoom")}
          </button>
        )}
      </div>
    );
  }

  const values = visible.map((p) => p.value);
  const hasBand = thresholdMin != null && thresholdMax != null;
  // Baseline hours overlapping the visible range (an hour starting just
  // before `min` still covers part of it).
  const visibleBaseline = (baseline ?? []).filter((b) => {
    const t = new Date(b.ts).getTime();
    return t + HOUR_MS >= min && t <= max;
  });
  const baselineValues = visibleBaseline.flatMap((b) => [b.low, b.high]);
  const dataMin = Math.min(...values, hasBand ? thresholdMin : Infinity, ...baselineValues);
  const dataMax = Math.max(...values, hasBand ? thresholdMax : -Infinity, ...baselineValues);
  const pad = (dataMax - dataMin) * 0.1 || Math.abs(dataMax) * 0.1 || 1;
  // Never pad non-negative data below 0 (calls, ms, %), so no negative axis label.
  // A value zoom (drag a box) replaces this fitted range.
  const { yMin, yMax, handlers } = withYScale(dataMin >= 0 ? Math.max(0, dataMin - pad) : dataMin - pad, dataMax + pad);
  const yAt = (v) => BOTTOM_Y - ((v - yMin) / Math.max(yMax - yMin, 0.0001)) * (BOTTOM_Y - PAD_TOP);
  // Lowest/highest value actually on screen, for the dashed marker lines —
  // under a value zoom, only the samples inside the zoomed band.
  const shownValues = isYZoomed ? values.filter((v) => v >= yMin && v <= yMax) : values;
  const dataMinValue = shownValues.length ? Math.min(...shownValues) : null;
  const dataMaxValue = shownValues.length ? Math.max(...shownValues) : null;
  const clip = isYZoomed ? `url(#${clipId})` : undefined;
  const markerValues = dataMinValue == null ? [] : dataMinValue === dataMaxValue ? [dataMaxValue] : [dataMaxValue, dataMinValue];

  // Split at collection gaps (chartGaps.js): one line + area per segment,
  // and the gaps themselves shaded, so an outage never reads as a smooth
  // straight line. The usual step comes from the whole series so a zoom
  // doesn't change what counts as a gap.
  const { step } = splitAtGaps(points);
  const { segments, gaps } = splitAtGaps(visible, step);
  const lineD = segmentedPath(segments, xAt, yAt);
  const areaD = segments
    .filter((segment) => segment.length > 1)
    .map((segment) => {
      const coords = segment.map((p) => `${xAt(tAt(p)).toFixed(1)},${yAt(p.value).toFixed(1)}`);
      const first = xAt(tAt(segment[0])).toFixed(1);
      const last = xAt(tAt(segment[segment.length - 1])).toFixed(1);
      return `M ${first},${BOTTOM_Y} L ${coords.join(" L ")} L ${last},${BOTTOM_Y} Z`;
    })
    .join(" ");
  const lonePoints = segments.filter((segment) => segment.length === 1).map((segment) => segment[0]);

  // Each baseline hour is drawn as a step across its hour, clipped to the
  // visible range, so the band lines up with the line it sits behind.
  const clampX = (t) => xAt(Math.min(Math.max(t, min), max));
  const baselineD = baselineSegments(visibleBaseline)
    .map((segment) => {
      const top = [];
      const bottom = [];
      for (const b of segment) {
        const start = new Date(b.ts).getTime();
        const x1 = clampX(start).toFixed(1);
        const x2 = clampX(start + HOUR_MS).toFixed(1);
        top.push(`${x1},${yAt(b.high).toFixed(1)}`, `${x2},${yAt(b.high).toFixed(1)}`);
        bottom.unshift(`${x2},${yAt(b.low).toFixed(1)}`, `${x1},${yAt(b.low).toFixed(1)}`);
      }
      return `M ${top.join(" L ")} L ${bottom.join(" L ")} Z`;
    })
    .join(" ");

  const bandY = hasBand ? yAt(thresholdMax) : 0;
  const bandHeight = hasBand ? Math.max(yAt(thresholdMin) - yAt(thresholdMax), 0) : 0;

  const lastPoint = visible[visible.length - 1];
  const hoverPoint = hoverT != null ? findNearestPoint(visible, hoverT) : null;

  // The SVG is one image to assistive tech; this sentence stands in for the
  // line (the hover tooltip is a pointer-only extra on top of it).
  const summary = t("chart.summary", {
    label,
    from: formatTick(min),
    to: formatTick(max),
    latest: latestText,
    low: formatMetricValue(Math.min(...values), unit),
    high: formatMetricValue(Math.max(...values), unit),
  });

  return (
    <div className={styles.plot}>
      {isZoomed && (
        <button type="button" className={`button-secondary ${styles.resetZoom}`} onClick={resetZoom}>
          {t("chart.resetZoom")}
        </button>
      )}
      <div ref={setWrapEl} className={styles.svgWrap}>
      <svg ref={svgRef} viewBox={`0 0 ${W} ${H}`} className={styles.svg} role="img" aria-label={summary} {...handlers}>
        <defs>
          {/* Under a value zoom the line runs past the plot; keep it inside.
              Only then — unzoomed, a sample at 0 sits on the bottom edge and
              clipping would cut its dot in half. */}
          <clipPath id={clipId}>
            <rect x={PAD_L} y={PAD_TOP} width={W - PAD_L - PAD_R} height={BOTTOM_Y - PAD_TOP} />
          </clipPath>
        </defs>
        <g clipPath={clip}>
        {hasBand && (
          <rect
            x={PAD_L}
            y={bandY}
            width={W - PAD_L - PAD_R}
            height={bandHeight}
            fill="var(--healthy-solid)"
            opacity="0.08"
          />
        )}
        {baselineD && <path d={baselineD} className={styles.baseline} />}
        {gaps.map(([from, to]) => (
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
        <line x1={PAD_L} y1={BOTTOM_Y} x2={W - PAD_R} y2={BOTTOM_Y} stroke="var(--chart-grid)" strokeWidth="1" />
        {markerValues.map((v, i) => (
          <line
            key={i}
            x1={PAD_L}
            y1={yAt(v)}
            x2={W - PAD_R}
            y2={yAt(v)}
            stroke="var(--chart-grid)"
            strokeWidth="1"
            strokeDasharray="3,3"
            vectorEffect="non-scaling-stroke"
          />
        ))}
        {areaD && <path d={areaD} fill="var(--chart-1)" opacity="0.08" />}
        <path d={lineD} fill="none" stroke="var(--chart-1)" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />
        {lonePoints.map((p) => (
          <circle key={p.ts} cx={xAt(tAt(p))} cy={yAt(p.value)} r="2" fill="var(--chart-1)" />
        ))}
        <circle
          cx={xAt(tAt(lastPoint))}
          cy={yAt(lastPoint.value)}
          r="4"
          fill="var(--chart-1)"
          stroke="var(--card)"
          strokeWidth="2"
        />
        </g>

        {hoverPoint && (
          <g>
            <line
              x1={xAt(tAt(hoverPoint))}
              y1={PAD_TOP}
              x2={xAt(tAt(hoverPoint))}
              y2={BOTTOM_Y}
              stroke="var(--text-muted)"
              strokeWidth="1"
              strokeDasharray="3,3"
            />
            <circle
              cx={xAt(tAt(hoverPoint))}
              cy={yAt(hoverPoint.value)}
              clipPath={clip}
              r="4.5"
              fill="var(--chart-1)"
              stroke="var(--card)"
              strokeWidth="2"
            />
          </g>
        )}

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

      </svg>

      {/* The y scale is fitted to the data, so without these a dip from
          100% to 98.9% looks like a collapse: the lowest and highest
          visible values, marked by the dashed lines above. */}
      {markerValues.map((v, i) => (
        <span key={i} className={styles.yLabel} style={{ top: `${(yAt(v) / H) * 100}%` }}>
          {formatMetricValue(v, unit)}
        </span>
      ))}
      </div>

      <div className={styles.xAxis}>
        <span>{formatTick(min)}</span>
        <span>{formatTick(max)}</span>
      </div>

      {hoverPoint && (
        <ChartTooltip xPercent={(xAt(tAt(hoverPoint)) / W) * 100}>
          <span className={chartTooltipStyles.time}>{formatTick(hoverPoint.ts)}</span>
          <span className={chartTooltipStyles.value}>{formatMetricValue(hoverPoint.value, unit)}</span>
        </ChartTooltip>
      )}
    </div>
  );
}
