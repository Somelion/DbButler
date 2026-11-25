import i18n from "./i18n";

export function formatBytes(bytes) {
  if (bytes == null) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = bytes;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  return `${value.toFixed(unitIndex === 0 ? 0 : 1)} ${units[unitIndex]}`;
}

// In the current UI language (common:time.*). Called during render; the
// app remounts on a language switch (main.jsx), so these re-run then.
export function formatRelativeTime(isoString) {
  const t = i18n.t.bind(i18n);
  if (!isoString) return t("common:time.never");
  const diffSeconds = Math.max(0, Math.floor((Date.now() - new Date(isoString).getTime()) / 1000));
  if (diffSeconds < 60) return t("common:time.secondsAgo", { count: diffSeconds });
  const diffMinutes = Math.floor(diffSeconds / 60);
  if (diffMinutes < 60) return t("common:time.minutesAgo", { count: diffMinutes });
  const diffHours = Math.floor(diffMinutes / 60);
  if (diffHours < 24) return t("common:time.hoursAgo", { count: diffHours });
  return t("common:time.daysAgo", { count: Math.floor(diffHours / 24) });
}

// A full date and time in the UI language — the same "Nov 25, 2026,
// 05:10:06 PM" shape everywhere, instead of the browser's own locale
// default ("11/25/2026, 5:10:06 PM"), which ignored the EN/ET switch.
export function formatDateTime(value) {
  if (!value) return "—";
  return new Date(value).toLocaleString(i18n.language, {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function formatMs(ms) {
  if (ms == null) return "—";
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)}s`;
  return `${ms.toFixed(1)}ms`;
}

export function formatMetricValue(value, unit) {
  if (value == null) return "—";
  if (unit === "%") return `${value.toFixed(1)}%`;
  if (unit === "bytes") return formatBytes(value);
  if (unit === "ms") return formatMs(value);
  // DB time as "busy sessions" (Sprint 13): mostly fractions, so rounding
  // to a whole number would read 0 most of the time.
  if (unit === "sessions") return value.toFixed(value < 10 ? 2 : 1);
  // Sprint 14 (Trends' Host and I/O cards).
  if (unit === "bytes/s") return `${formatBytes(value)}/s`;
  if (unit === "/s") return `${value < 10 ? value.toFixed(1) : Math.round(value).toLocaleString()}/s`;
  if (unit === "per hour") return `${value.toFixed(1)}/h`;
  return Math.round(value).toLocaleString();
}
