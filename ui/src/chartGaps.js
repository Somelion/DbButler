import i18n from "./i18n";

// Honest time-series lines (Sprint 10): a chart must not draw a straight
// line across a stretch where nothing was collected — the backend was down,
// the target was unreachable, or the collector was switched off. Each chart
// splits its points into segments wherever the gap between two samples is
// more than GAP_FACTOR times the series' usual step, draws each segment on
// its own and shades the gaps between them.
//
// The usual step is the median distance between samples, so the same rule
// works for raw 30-second samples and for the bucketed Time Machine lanes
// without the chart having to know the collector's cadence.
export const GAP_FACTOR = 3;

const toMs = (p) => new Date(p.ts).getTime();

export function typicalStep(times) {
  const diffs = [];
  for (let i = 1; i < times.length; i += 1) {
    const d = times[i] - times[i - 1];
    if (d > 0) diffs.push(d);
  }
  if (diffs.length === 0) return null;
  diffs.sort((a, b) => a - b);
  return diffs[Math.floor(diffs.length / 2)];
}

// points must be sorted by time. Returns { segments: [[point, ...], ...],
// gaps: [[startMs, endMs], ...], step }.
export function splitAtGaps(points, step = null) {
  if (points.length === 0) return { segments: [], gaps: [], step };
  const times = points.map(toMs);
  const usualStep = step ?? typicalStep(times);
  if (usualStep == null) return { segments: [points], gaps: [], step: usualStep };

  const limit = usualStep * GAP_FACTOR;
  const segments = [[points[0]]];
  const gaps = [];
  for (let i = 1; i < points.length; i += 1) {
    if (times[i] - times[i - 1] > limit) {
      gaps.push([times[i - 1], times[i]]);
      segments.push([]);
    }
    segments[segments.length - 1].push(points[i]);
  }
  return { segments, gaps, step: usualStep };
}

// Gaps shared by every series of a multi-line chart: a stretch is shaded
// only when *no* series has data in it (one quiet series isn't an outage).
export function commonGaps(seriesPoints) {
  const all = seriesPoints
    .flat()
    .map(toMs)
    .sort((a, b) => a - b);
  if (all.length < 2) return [];
  // Steps per series, so several series sampled at the same instant don't
  // drag the median down to zero.
  const steps = seriesPoints.map((points) => typicalStep(points.map(toMs))).filter((s) => s != null);
  if (steps.length === 0) return [];
  const step = Math.max(...steps);
  const gaps = [];
  for (let i = 1; i < all.length; i += 1) {
    if (all[i] - all[i - 1] > step * GAP_FACTOR) gaps.push([all[i - 1], all[i]]);
  }
  return gaps;
}

// How much of [windowStart, windowEnd] (epoch ms) the samples cover: each
// segment counts from its first to its last sample plus one step (a lone
// sample still stands for one collection interval).
export function coveredMs(points, windowStart, windowEnd) {
  const inWindow = points.filter((p) => {
    const ms = toMs(p);
    return ms >= windowStart && ms <= windowEnd;
  });
  const { segments, step } = splitAtGaps(inWindow);
  const oneStep = step ?? 0;
  let covered = 0;
  for (const segment of segments) {
    if (segment.length === 0) continue;
    covered += toMs(segment[segment.length - 1]) - toMs(segment[0]) + oneStep;
  }
  return Math.min(covered, Math.max(windowEnd - windowStart, 0));
}

// Short, language-aware duration: "45 s", "35 min", "3.5 h", "12 d".
export function formatDuration(ms) {
  const t = i18n.t.bind(i18n);
  const seconds = Math.max(0, Math.round(ms / 1000));
  if (seconds < 60) return t("common:duration.seconds", { value: seconds });
  const minutes = seconds / 60;
  if (minutes < 60) return t("common:duration.minutes", { value: Math.round(minutes) });
  const hours = minutes / 60;
  if (hours < 48) return t("common:duration.hours", { value: Math.round(hours * 10) / 10 });
  return t("common:duration.days", { value: Math.round((hours / 24) * 10) / 10 });
}

// "Data covers 35 min of the last 24 h" — under every chart. windowHours is
// the range the screen asked for; without one (the Dashboard's latest-N
// samples) the window runs from the first sample to now.
export function coverageText(seriesPoints, windowHours) {
  const all = seriesPoints.flat();
  if (all.length === 0) return null;
  const now = Date.now();
  const firstMs = Math.min(...all.map(toMs));
  const windowStart = windowHours ? now - windowHours * 3600 * 1000 : firstMs;
  // A multi-line chart's coverage is its best-covered series.
  const covered = Math.max(...seriesPoints.map((points) => coveredMs(points, windowStart, now)));
  const windowMs = now - windowStart;
  if (windowMs <= 0) return null;
  const pct = Math.round((covered / windowMs) * 100);
  return {
    text: i18n.t("common:coverage.text", { covered: formatDuration(covered), window: formatDuration(windowMs) }),
    partial: pct < 90,
    pct,
  };
}

// SVG path for one series, broken into separate subpaths at gaps.
export function segmentedPath(segments, xOf, yOf) {
  return segments
    .filter((segment) => segment.length > 0)
    .map(
      (segment) => `M ${segment.map((p) => `${xOf(toMs(p)).toFixed(1)},${yOf(p.value).toFixed(1)}`).join(" L ")}`
    )
    .join(" ");
}
