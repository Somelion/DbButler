import { useMatch } from "react-router";
import {
  Activity,
  Archive,
  CalendarClock,
  Calculator,
  ChartLine,
  Database,
  FileCode,
  FileText,
  FlaskConical,
  GitCompare,
  HeartPulse,
  History,
  LayoutDashboard,
  Lightbulb,
  ListChecks,
  Network,
  Rewind,
  ScrollText,
  SearchCode,
  Server,
  Settings,
  SlidersHorizontal,
  Sparkles,
  Users,
} from "lucide-react";

// Every screen, in nav order. `scope: "target"` screens live under
// /t/:targetId/<key>; "global" ones are /<key>. `history: true` marks a
// per-database screen that reads only what DbButler has already collected
// (its own store), so it still works while the database can't be reached;
// the others need a live connection and say so instead (NeedsConnection in
// App.jsx). `showMode` marks a screen that has both a Simple and an Advanced
// view. `role` (Sprint 16) hides a screen from users below that role.
// `section` (UX3) puts the screen under one navigation entry with its
// siblings, shown as tabs at the top of the page (SECTIONS below). The
// "configure" group isn't in the navigation rail: it lives in the account
// menu (UserMenu.jsx). URLs don't change with either, so bookmarks keep
// working.
export const SCREENS = [
  { key: "fleet", label: "Fleet", group: "monitor", icon: Server, scope: "global", showMode: true },
  { key: "dashboard", label: "Dashboard", group: "monitor", icon: LayoutDashboard, scope: "target", showMode: true },
  { key: "activity", label: "Activity", group: "monitor", icon: Activity, scope: "target", showMode: true },
  {
    key: "trends",
    label: "Trends",
    group: "monitor",
    icon: ChartLine,
    scope: "target",
    section: "history",
    history: true,
  },
  {
    key: "time-machine",
    label: "Time Machine",
    group: "monitor",
    icon: Rewind,
    scope: "target",
    section: "history",
    history: true,
  },
  {
    key: "reports",
    label: "Weekly Reports",
    group: "monitor",
    icon: FileText,
    scope: "target",
    section: "history",
    history: true,
  },
  { key: "workload-map", label: "Workload Map", group: "analyze", icon: Network, scope: "target", history: true },
  { key: "table-health", label: "Table Health", group: "analyze", icon: HeartPulse, scope: "target", showMode: true },
  {
    key: "query-intelligence",
    label: "Query Intelligence",
    group: "analyze",
    icon: SearchCode,
    scope: "target",
    showMode: true,
    section: "queries",
  },
  // EXPLAIN ANALYZE runs started from Query Intelligence; works from the
  // store, so also while the database can't be reached.
  {
    key: "explain-history",
    label: "EXPLAIN History",
    group: "analyze",
    icon: ListChecks,
    scope: "target",
    section: "queries",
    history: true,
  },
  {
    key: "query-history",
    label: "Query History",
    group: "analyze",
    icon: History,
    scope: "target",
    section: "queries",
    history: true,
  },
  {
    key: "plan-regressions",
    label: "Plan Regressions",
    group: "analyze",
    icon: GitCompare,
    scope: "target",
    showMode: true,
    section: "queries",
    history: true,
  },
  { key: "ai-analysis", label: "AI Analysis", group: "analyze", icon: Sparkles, scope: "target", history: true },
  { key: "advisor", label: "Advisor", group: "advise", icon: Lightbulb, scope: "target", showMode: true },
  { key: "what-if", label: "What-if Indexes", group: "advise", icon: Calculator, scope: "target", section: "indexes" },
  { key: "migration-lint", label: "Migration Linter", group: "advise", icon: FileCode, scope: "target" },
  {
    key: "config-tuning",
    label: "Config Tuning",
    group: "advise",
    icon: SlidersHorizontal,
    scope: "target",
    showMode: true,
  },
  {
    key: "index-testing",
    label: "Index Testing",
    group: "advise",
    icon: FlaskConical,
    scope: "target",
    section: "indexes",
  },
  { key: "archive", label: "Archive", group: "advise", icon: Archive, scope: "target", showMode: true, history: true },
  { key: "connections", label: "Connections", group: "configure", icon: Database, scope: "global" },
  { key: "settings", label: "Settings", group: "configure", icon: Settings, scope: "global" },
  { key: "users", label: "Users", group: "configure", icon: Users, scope: "global", role: "admin" },
  { key: "audit-log", label: "Audit log", group: "configure", icon: ScrollText, scope: "global" },
];

// Navigation entries that stand for several screens (UX3). The entry links
// to the first of them; each of those pages shows all of them as tabs
// (SectionTabs.jsx).
export const SECTIONS = {
  history: { key: "history", icon: CalendarClock },
  queries: { key: "queries", icon: SearchCode },
  indexes: { key: "indexes", icon: FlaskConical },
};

export const sectionScreens = (sectionKey) => SCREENS.filter((s) => s.section === sectionKey);

// The groups in the navigation rail. "configure" (Connections, Settings,
// Users, Audit log) is in the account menu instead.
export const NAV_GROUPS = [
  { key: "monitor", label: "Monitor" },
  { key: "analyze", label: "Analyze" },
  { key: "advise", label: "Advise" },
];

// One group's rail entries, in order: a plain screen, or a section in the
// place of its first screen. Each entry: { key, icon, section?, screens }.
export function navEntries(groupKey) {
  const entries = [];
  for (const screen of SCREENS.filter((s) => s.group === groupKey)) {
    if (!screen.section) {
      entries.push({ key: screen.key, icon: screen.icon, screens: [screen] });
    } else if (!entries.some((e) => e.section === screen.section)) {
      const { key, icon } = SECTIONS[screen.section];
      entries.push({ key, icon, section: key, screens: sectionScreens(key) });
    }
  }
  return entries;
}

export const SCREEN_BY_KEY = Object.fromEntries(SCREENS.map((s) => [s.key, s]));

// The per-database screens that work from collected history alone.
export const HISTORY_SCREENS = SCREENS.filter((s) => s.history);

// Can this screen show something for this database right now? Global
// screens always; history screens whenever the database exists; the rest
// only while DbButler can reach it.
export const screenAvailable = (screen, target) =>
  screen.scope !== "target" || (Boolean(target) && (Boolean(target.last_test_ok) || Boolean(screen.history)));

// URL of a screen. `sub` is an optional extra path segment (the Advisor
// tab); `search` an optional query string object.
//   screenPath("advisor", id, "replication") -> /t/<id>/advisor/replication
export function screenPath(key, targetId, sub, search) {
  const screen = SCREEN_BY_KEY[key];
  let path =
    screen?.scope === "global" || !targetId
      ? `/${key}`
      : `/t/${encodeURIComponent(targetId)}/${key}${sub ? `/${encodeURIComponent(sub)}` : ""}`;
  if (search) {
    const params = new URLSearchParams(Object.entries(search).filter(([, v]) => v != null && v !== ""));
    const query = params.toString();
    if (query) path += `?${query}`;
  }
  return path;
}

// Which screen the current URL shows, plus the target id when it is a
// target-scoped one.
export function useCurrentScreen() {
  const targetMatch = useMatch("/t/:targetId/:screen/*");
  const globalMatch = useMatch("/:screen/*");
  if (targetMatch) {
    return { screenKey: targetMatch.params.screen, targetId: targetMatch.params.targetId };
  }
  const key = globalMatch?.params.screen;
  return { screenKey: SCREEN_BY_KEY[key]?.scope === "global" ? key : null, targetId: null };
}
