import { useCallback, useMemo } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./api";
import { formatBytes } from "./format";
import { targetKey } from "./queryClient";
import { screenPath } from "./routes";

// Sprint 11: what the Advisor, Dashboard and Archive share about a
// finding's priority and lifecycle (snooze, acknowledgement, owner, note).

const EMPTY = {};

export const findingStatesKey = (targetId) => targetKey(targetId, "finding-states");

// This target's saved states keyed by finding id. Best-effort like
// useFirstSeenMap: a failed fetch just means no owner/snooze lines show.
export function useFindingStates(targetId) {
  const { data } = useQuery({
    queryKey: findingStatesKey(targetId),
    queryFn: ({ signal }) => api.getFindingStates(targetId, { signal }),
    staleTime: 60_000,
    retry: false,
  });
  return useMemo(() => {
    if (!data) return EMPTY;
    return Object.fromEntries(data.states.map((state) => [state.finding_id, state]));
  }, [data]);
}

// After a snooze, archive or state change: every list that hides or shows
// findings by their state reloads on next view.
export function useInvalidateFindingViews(targetId) {
  const queryClient = useQueryClient();
  return useCallback(() => {
    for (const part of ["finding-states", "priorities", "advisor", "dashboard", "table-health", "plan-regressions"]) {
      queryClient.invalidateQueries({ queryKey: targetKey(targetId, part) });
    }
    queryClient.invalidateQueries({ queryKey: targetKey(targetId, "archived-findings") });
  }, [queryClient, targetId]);
}

export function isSnoozed(state, now = Date.now()) {
  return Boolean(state?.snoozed_until) && new Date(state.snoozed_until).getTime() > now;
}

const RISK_CLASSES_NAMED = new Set(["durability", "availability", "security", "hygiene"]);

// "risk of an outage · 2.1 GB to reclaim · quick fix", translated.
export function priorityReason(priority, t) {
  if (!priority) return "";
  const parts = [];
  // Plain performance findings name no risk: their size or time says it.
  if (RISK_CLASSES_NAMED.has(priority.risk_class)) parts.push(t(`priorities:risk.${priority.risk_class}`));
  if (priority.impact_bytes) parts.push(t("priorities:reason.reclaim", { size: formatBytes(priority.impact_bytes) }));
  if (priority.db_time_pct) parts.push(t("priorities:reason.dbTime", { pct: Math.round(priority.db_time_pct) }));
  parts.push(t(`priorities:effort.${priority.effort}`));
  return parts.join(" · ");
}

const ADVISOR_TAB_BY_CATEGORY = {
  "index advisor": "index",
  "schema lint": "schema",
  "configuration advisor": "config",
  "replication advisor": "replication",
  "backup advisor": "backup",
  "pre-upgrade advisor": "pre-upgrade",
  "security advisor": "security",
  "extension advisor": "extensions",
};

const SCREEN_BY_CATEGORY = {
  connections: "activity",
  locks: "activity",
  "xmin horizon": "activity",
  "query intelligence": "query-intelligence",
  cache: "trends",
  checkpoints: "trends",
  "plan regression": "plan-regressions",
};

const TABLE_CATEGORIES = new Set(["table health", "dead rows", "bloat", "autovacuum", "wraparound"]);

// Where a finding is looked at and acted on. An Advisor finding opens its
// tab with ?finding=<id>, so the Advisor opens its group and scrolls to it.
export function findingPath(targetId, category, finding) {
  const tab = ADVISOR_TAB_BY_CATEGORY[category];
  if (tab) {
    const id = finding?.finding_id ?? finding?.id;
    return screenPath("advisor", targetId, tab, id ? { finding: id } : undefined);
  }
  if (TABLE_CATEGORIES.has(category)) {
    const table = finding?.schema_name && finding?.table_name ? `${finding.schema_name}.${finding.table_name}` : null;
    return screenPath("table-health", targetId, null, table ? { table } : undefined);
  }
  return screenPath(SCREEN_BY_CATEGORY[category] ?? "dashboard", targetId);
}

// "Copy as issue": Markdown that pastes cleanly into Jira (Markdown paste),
// GitLab and GitHub. English, like the finding texts themselves.
export function findingMarkdown(finding, { targetName, state, firstSeenAt } = {}) {
  const lines = [`## ${finding.title}`, ""];
  const facts = [
    `**Severity:** ${finding.severity}`,
    `**Category:** ${finding.category}`,
    targetName && `**Database:** ${targetName}`,
    finding.schema_name && finding.table_name && `**Object:** \`${finding.schema_name}.${finding.table_name}\``,
    finding.priority && `**Priority score:** ${finding.priority.score} / 100`,
    finding.priority?.impact_bytes && `**Space to reclaim:** ${formatBytes(finding.priority.impact_bytes)}`,
    firstSeenAt && `**Open since:** ${new Date(firstSeenAt).toISOString().slice(0, 10)}`,
    state?.owner && `**Owner:** ${state.owner}`,
  ].filter(Boolean);
  lines.push(...facts.map((fact) => `- ${fact}`), "", finding.summary, "", "### What to do", "", finding.suggested_action);
  if (finding.recommended_ddl) lines.push("", "```sql", finding.recommended_ddl, "```");
  if (finding.detail) lines.push("", "<details><summary>Technical detail</summary>", "", finding.detail, "", "</details>");
  if (state?.comment) lines.push("", "### Notes", "", state.comment);
  lines.push("", `_Finding id: \`${finding.id}\` — from DbButler_`);
  return lines.join("\n");
}

const CSV_COLUMNS = [
  ["id", (f) => f.id],
  ["severity", (f) => f.severity],
  ["category", (f) => f.category],
  ["title", (f) => f.title],
  ["schema", (f) => f.schema_name],
  ["table", (f) => f.table_name],
  ["priority_score", (f) => f.priority?.score],
  ["impact_bytes", (f) => f.priority?.impact_bytes],
  ["effort", (f) => f.priority?.effort],
  ["risk_class", (f) => f.priority?.risk_class],
  ["first_seen_at", (f, ctx) => ctx.firstSeen?.[f.id]],
  ["owner", (f, ctx) => ctx.states?.[f.id]?.owner],
  ["acknowledged_at", (f, ctx) => ctx.states?.[f.id]?.acknowledged_at],
  ["comment", (f, ctx) => ctx.states?.[f.id]?.comment],
  ["summary", (f) => f.summary],
  ["suggested_action", (f) => f.suggested_action],
  ["recommended_ddl", (f) => f.recommended_ddl],
];

function csvCell(value) {
  if (value == null) return "";
  let text = String(value);
  // A cell starting with = + - @ is run as a formula by spreadsheet apps.
  if (/^[=+\-@\t\r]/.test(text)) text = `'${text}`;
  return /[",\r\n]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

export function findingsCsv(findings, ctx = {}) {
  const rows = [CSV_COLUMNS.map(([name]) => name).join(",")];
  for (const finding of findings) rows.push(CSV_COLUMNS.map(([, get]) => csvCell(get(finding, ctx))).join(","));
  return rows.join("\r\n") + "\r\n";
}

export function downloadText(text, fileName, type) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const link = document.createElement("a");
  link.href = url;
  link.download = fileName;
  document.body.append(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

// Highest priority first; ties keep the server's order.
export function byPriority(a, b) {
  return (b.priority?.score ?? 0) - (a.priority?.score ?? 0);
}

// The date input's value (local yyyy-mm-dd) N days from today.
export function dateInputValue(daysFromToday) {
  const date = new Date();
  date.setDate(date.getDate() + daysFromToday);
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

// A snooze picked as a date ends at the start of that day, local time.
export function snoozeUntilIso(dateValue) {
  if (!dateValue) return null;
  const [year, month, day] = dateValue.split("-").map(Number);
  return new Date(year, month - 1, day, 0, 0, 0).toISOString();
}
