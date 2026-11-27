import { useTranslation } from "react-i18next";
import SegmentedControl from "./SegmentedControl";

// One time-range control for every time-based screen (UX3, F5): the same
// words everywhere ("24 hours", "7 days" — not "24h" on one screen and
// "24 hours" on the next), and the last range picked for a database is
// remembered for that database across screens and reloads.
//
//   const hours = pickTimeRange(searchParams.get("hours"), targetId, [24, 168, 720], 24);
//   <TimeRangePicker value={hours} options={[24, 168, 720]}
//     onChange={(h) => { rememberTimeRange(targetId, h); updateParams({ hours: h }); }} />
//
// A screen offers only the ranges it supports; a remembered range it
// doesn't offer maps to the nearest one it does.

export const TIME_RANGE_HOURS = [1, 6, 24, 168, 720];

const STORAGE_PREFIX = "dbbutler.timeRange.";

export function rememberTimeRange(targetId, hours) {
  if (!targetId) return;
  try {
    localStorage.setItem(STORAGE_PREFIX + targetId, String(hours));
  } catch {
    // Storage blocked — the range just won't carry over.
  }
}

function rememberedTimeRange(targetId) {
  if (!targetId) return null;
  try {
    const value = Number(localStorage.getItem(STORAGE_PREFIX + targetId));
    return TIME_RANGE_HOURS.includes(value) ? value : null;
  } catch {
    return null;
  }
}

// The closest offered range on a log scale (6 hours is nearer to 1 hour
// than to 24, 30 days becomes 7 days on a screen that stops there).
function nearest(hours, options) {
  return options.reduce((best, option) =>
    Math.abs(Math.log(option / hours)) < Math.abs(Math.log(best / hours)) ? option : best
  );
}

// The range to show: the URL's (a shared link wins), else the one
// remembered for this database, else the screen's default.
export function pickTimeRange(urlValue, targetId, options, fallback) {
  const fromUrl = Number(urlValue);
  if (urlValue != null && urlValue !== "" && options.includes(fromUrl)) return fromUrl;
  const remembered = rememberedTimeRange(targetId);
  return remembered ? nearest(remembered, options) : fallback;
}

export default function TimeRangePicker({ value, options, onChange, label, size, className }) {
  const { t } = useTranslation();
  return (
    <SegmentedControl
      label={label ?? t("timeRange.label")}
      size={size}
      className={className}
      options={options.map((hours) => ({ value: hours, label: t(`timeRange.h${hours}`) }))}
      value={value}
      onChange={onChange}
    />
  );
}
