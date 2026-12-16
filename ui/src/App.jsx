import { lazy, Suspense, useEffect, useState } from "react";
import { Link, Navigate, Outlet, Route, Routes, useNavigate, useOutletContext, useParams } from "react-router";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import styles from "./App.module.css";
import i18n from "./i18n";
import NavRail from "./NavRail";
import ScreenHeader from "./ScreenHeader";
import SectionTabs from "./SectionTabs";
import SuperuserBadge from "./SuperuserBadge";
import CommandPalette, { ShortcutsDialog, useGlobalShortcuts } from "./CommandPalette";
import TargetSwitcher from "./TargetSwitcher";
import { ModeContext, MODE_STORAGE_KEY } from "./ModeContext";
import { Unplug } from "lucide-react";
import { Alert, EmptyState, ErrorBoundary, Skeleton, usePageTitle, useToast } from "./components";
import {
  TARGETS_KEY,
  explainRunsQuery,
  extensionStatusQuery,
  pollWhileExplainPending,
  queryAnalysesQuery,
  useTargets,
} from "./queries";
import { HISTORY_SCREENS, SCREEN_BY_KEY, screenAvailable, screenPath, useCurrentScreen } from "./routes";
import ConnectionsScreen from "./ConnectionsScreen";
import DashboardScreen from "./DashboardScreen";
import ActivityScreen from "./ActivityScreen";
import TableHealthScreen from "./TableHealthScreen";
import QueryIntelligenceScreen from "./QueryIntelligenceScreen";
import QueryHistoryScreen from "./QueryHistoryScreen";
import ExplainHistoryScreen from "./ExplainHistoryScreen";
import PlanRegressionsScreen from "./PlanRegressionsScreen";
import AiAnalysisScreen from "./AiAnalysisScreen";
import AdvisorScreen from "./AdvisorScreen";
import IndexTestingScreen from "./IndexTestingScreen";
import ArchiveScreen from "./ArchiveScreen";
import ConfigTuningScreen from "./ConfigTuningScreen";
import TrendsScreen from "./TrendsScreen";
import TimeMachineScreen from "./TimeMachineScreen";
import WhatIfScreen from "./WhatIfScreen";
import MigrationLintScreen from "./MigrationLintScreen";
import ReportsScreen from "./ReportsScreen";
import Settings from "./Settings";
import FleetScreen from "./FleetScreen";
import AuditLogScreen from "./AuditLogScreen";
import UsersScreen from "./UsersScreen";
import { useCan } from "./CurrentUser";

// The graph library (cytoscape + fcose) is the biggest dependency in the
// app; it loads only when someone opens the Workload Map.
const WorkloadMapScreen = lazy(() => import("./WorkloadMapScreen"));

function LazyWorkloadMap(props) {
  return (
    <Suspense fallback={<Skeleton height={420} label={i18n.t("common:shell.loadingWorkloadMap")} />}>
      <WorkloadMapScreen {...props} />
    </Suspense>
  );
}

const AI_ANALYSIS_POLL_MS = 8000;

// The database last looked at. Survives a reload, so "/" lands back on it;
// falls back to the first target if it no longer exists.
const ACTIVE_TARGET_STORAGE_KEY = "pgdba.activeTargetId";

function readStored(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeStored(key, value) {
  try {
    if (value) localStorage.setItem(key, value);
  } catch {
    // Storage blocked — the preference just won't persist.
  }
}

// URL layout:
//   /                         -> last-used database's dashboard (or Connections)
//   /connections, /settings   -> global screens
//   /t/:targetId/<screen>     -> everything else, per database
//   /t/:targetId/advisor/:tab -> one Advisor tab
// Screen-internal view state worth sharing (time range, selected table or
// query) lives in the query string, owned by each screen.
export default function App() {
  const targetsQuery = useTargets();

  if (targetsQuery.isPending) {
    return (
      <div className={styles.app}>
        <NavRail connected={false} activeTarget={null} />
        <main className={styles.main}>
          <Skeleton lines={4} label={i18n.t("common:shell.loadingConnections")} />
        </main>
      </div>
    );
  }

  const targets = targetsQuery.data ?? [];

  return (
    <Routes>
      <Route element={<Shell targets={targets} loadError={targetsQuery.error?.message} />}>
        <Route index element={<HomeRedirect />} />
        <Route
          path="connections"
          element={<ConnectionsRoute targets={targets} loadFailed={Boolean(targetsQuery.error)} />}
        />
        <Route path="settings" element={<Settings />} />
        <Route path="fleet" element={<FleetScreen />} />
        <Route path="audit-log" element={<AuditLogScreen />} />
        <Route path="users" element={<AdminOnly><UsersScreen /></AdminOnly>} />
        <Route path="t/:targetId" element={<TargetRoute />}>
          <Route index element={<Navigate to="dashboard" replace />} />
          <Route path="dashboard" element={<TargetScreen component={DashboardScreen} />} />
          <Route path="activity" element={<TargetScreen component={ActivityScreen} />} />
          <Route path="trends" element={<TargetScreen component={TrendsScreen} />} />
          <Route path="time-machine" element={<TargetScreen component={TimeMachineScreen} />} />
          <Route path="reports" element={<TargetScreen component={ReportsScreen} />} />
          <Route path="workload-map" element={<TargetScreen component={LazyWorkloadMap} />} />
          <Route path="table-health" element={<TargetScreen component={TableHealthScreen} />} />
          <Route path="query-intelligence" element={<TargetScreen component={QueryIntelligenceScreen} />} />
          <Route path="explain-history" element={<TargetScreen component={ExplainHistoryScreen} />} />
          <Route path="query-history" element={<TargetScreen component={QueryHistoryScreen} />} />
          <Route path="plan-regressions" element={<TargetScreen component={PlanRegressionsScreen} />} />
          <Route path="ai-analysis" element={<TargetScreen component={AiAnalysisScreen} />} />
          <Route path="advisor/:tab?" element={<TargetScreen component={AdvisorScreen} />} />
          <Route path="config-tuning" element={<TargetScreen component={ConfigTuningScreen} />} />
          <Route path="index-testing" element={<TargetScreen component={IndexTestingScreen} />} />
          <Route path="what-if" element={<TargetScreen component={WhatIfScreen} />} />
          <Route path="migration-lint" element={<TargetScreen component={MigrationLintScreen} />} />
          <Route path="archive" element={<TargetScreen component={ArchiveScreen} />} />
          <Route path="*" element={<TargetFallback />} />
        </Route>
        <Route path="*" element={<Navigate to="/" replace />} />
      </Route>
    </Routes>
  );
}

// Layout route: rail, banners, header, then the matched screen.
function Shell({ targets, loadError }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const toast = useToast();
  const { screenKey, targetId: urlTargetId } = useCurrentScreen();

  // The selected database: whatever the URL names, else the last one picked
  // (on /connections and /settings). On a per-database URL the URL always
  // wins — including after Back/Forward from a global screen where a
  // different database was picked — so the header can never disagree with
  // the screen. Synced during render (React's "adjust state on prop change"
  // pattern), not in an effect; every switch made on a per-database screen
  // navigates, so this never fights the user.
  const [selectedTargetId, setSelectedTargetId] = useState(
    () => urlTargetId ?? readStored(ACTIVE_TARGET_STORAGE_KEY)
  );
  if (urlTargetId && urlTargetId !== selectedTargetId) setSelectedTargetId(urlTargetId);

  useEffect(() => {
    writeStored(ACTIVE_TARGET_STORAGE_KEY, selectedTargetId);
  }, [selectedTargetId]);

  const target = targets.find((t) => t.id === selectedTargetId) ?? targets[0] ?? null;
  const connected = Boolean(target?.last_test_ok);
  const screen = SCREEN_BY_KEY[screenKey] ?? SCREEN_BY_KEY.connections;

  // Detail level: what this browser last picked; before any pick, Advanced
  // for dba and admin (they work with the technical detail) and Simple for
  // viewers.
  const canAct = useCan("dba");
  const [mode, setModeState] = useState(() => {
    const stored = readStored(MODE_STORAGE_KEY);
    if (stored === "advanced" || stored === "simple") return stored;
    return canAct ? "advanced" : "simple";
  });
  const setMode = (next) => {
    setModeState(next);
    writeStored(MODE_STORAGE_KEY, next);
  };

  // UX3: "Go to" (Ctrl/⌘+K) and the "?" shortcut list.
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  useGlobalShortcuts({ paletteOpen, setPaletteOpen, setShortcutsOpen });

  // "Your AI analysis is ready", surfaced on whatever screen the user is on.
  // Polls the same cached query the AI Analysis screen reads, and watches
  // the cache for pending -> done transitions (a cache subscription, so the
  // state update happens in a callback rather than synchronously in an
  // effect).
  const [aiAnalysisUnseen, setAiAnalysisUnseen] = useState(0);
  if (screenKey === "ai-analysis" && aiAnalysisUnseen !== 0) setAiAnalysisUnseen(0);

  useQuery({
    ...queryAnalysesQuery(target?.id),
    enabled: connected,
    refetchInterval: AI_ANALYSIS_POLL_MS,
  });

  useEffect(() => {
    if (!connected) return undefined;
    const watchedId = target.id;
    const seenStatuses = new Map();
    return queryClient.getQueryCache().subscribe((event) => {
      if (event.type !== "updated" || event.action?.type !== "success") return;
      const [scope, id, resource] = event.query.queryKey;
      if (scope !== "target" || id !== watchedId || resource !== "query-analyses") return;
      // A failure gets its own toast: it used to read as "ready". A stopped
      // analysis was the user's own doing, so it gets neither toast nor badge.
      let newlyDone = 0;
      let newlyFailed = 0;
      for (const analysis of event.query.state.data?.analyses ?? []) {
        const previous = seenStatuses.get(analysis.id);
        if (previous === "pending" && analysis.status === "done") newlyDone += 1;
        if (previous === "pending" && analysis.status === "error") newlyFailed += 1;
        seenStatuses.set(analysis.id, analysis.status);
      }
      if (newlyDone + newlyFailed > 0) setAiAnalysisUnseen((n) => n + newlyDone + newlyFailed);
      if (newlyDone > 0) toast(i18n.t("common:shell.aiReady", { count: newlyDone }), { tone: "healthy" });
      if (newlyFailed > 0) toast(i18n.t("common:shell.aiFailed", { count: newlyFailed }), { tone: "critical" });
    });
  }, [connected, target?.id, queryClient, toast]);

  // "EXPLAIN finished", on whatever screen the user is on, with a button to
  // the result in EXPLAIN History. The list is polled only while a run is
  // pending; the EXPLAIN form puts a new run in this cache as pending the
  // moment it starts, so even a run that finishes before the next poll is
  // seen going from pending to done.
  useQuery({
    ...explainRunsQuery(target?.id),
    enabled: Boolean(target),
    refetchInterval: pollWhileExplainPending,
  });

  const explainTargetId = target?.id;
  useEffect(() => {
    if (!explainTargetId) return undefined;
    const watchedId = explainTargetId;
    const seenStatuses = new Map();
    return queryClient.getQueryCache().subscribe((event) => {
      if (event.type !== "updated" || event.action?.type !== "success") return;
      const [scope, id, resource] = event.query.queryKey;
      if (scope !== "target" || id !== watchedId || resource !== "explain-runs") return;
      for (const run of event.query.state.data?.runs ?? []) {
        const previous = seenStatuses.get(run.id);
        seenStatuses.set(run.id, run.status);
        if (previous !== "pending" || run.status === "pending") continue;
        const showResult = {
          label: i18n.t("common:shell.explainShowResult"),
          onClick: () => navigate(screenPath("explain-history", watchedId, null, { run: run.id })),
        };
        if (run.status === "done") {
          toast(i18n.t("common:shell.explainReady"), { tone: "healthy", action: showResult });
        } else if (run.status === "cancelled") {
          toast(run.error || i18n.t("common:shell.explainStopped"), {
            tone: "info",
            title: i18n.t("common:shell.explainStopped"),
            action: showResult,
          });
        } else {
          toast(run.error || i18n.t("common:shell.explainFailed"), {
            tone: "critical",
            title: i18n.t("common:shell.explainFailed"),
            action: showResult,
          });
        }
      }
    });
  }, [explainTargetId, queryClient, toast, navigate]);

  // Every-screen banner for "this target has no pg_stat_statements" — the
  // Dashboard lists it as a finding, but that's invisible elsewhere.
  const extensionStatus = useQuery({ ...extensionStatusQuery(target?.id), enabled: connected });
  const extensionWarning =
    connected && extensionStatus.data && !extensionStatus.data.pg_stat_statements_enabled
      ? extensionStatus.data.message
      : null;

  // Switching database keeps you on the same screen when you're on a
  // per-database one — also for a database DbButler can't reach right now:
  // its history screens still work, and the others say they need a live
  // connection (NeedsConnection below).
  const handleSelectTarget = (id) => {
    setSelectedTargetId(id);
    if (screen.scope === "target") navigate(screenPath(screen.key, id));
  };

  const subtitle =
    screen.scope === "target" && target
      ? `${target.name} · ${target.host}:${target.port}/${target.dbname} · PostgreSQL ${target.detected_pg_version}`
      : undefined;

  const screenTitle = i18n.t(`common:screens.${screen.key}`, { defaultValue: screen.label });
  usePageTitle(screenTitle, screen.scope === "target" ? target?.name : null);

  const outletContext = { targets, selectedTargetId: target?.id ?? null, setSelectedTargetId };

  // The full superuser warning stays on Fleet (all of them, here) and
  // Connections (per card); database screens get the compact header badge.
  const superuserTargets = targets.filter((t) => t.role_is_superuser);
  const onTargetScreen = screen.scope === "target" && target;

  return (
    <div className={styles.app}>
      <a href="#main-content" className={styles.skipLink}>
        {i18n.t("common:nav.skipToContent")}
      </a>
      <NavRail connected={connected} activeTarget={target} badges={{ "ai-analysis": aiAnalysisUnseen }} />
      <main id="main-content" className={styles.main} tabIndex={-1}>
        <div className={styles.topbar}>
          <div className={styles.topbarInner}>
            <ScreenHeader
              title={screenTitle}
              subtitle={subtitle}
              mode={mode}
              onModeChange={setMode}
              screenHasModes={Boolean(screen.showMode)}
              notice={onTargetScreen && target.role_is_superuser ? <SuperuserBadge target={target} /> : null}
              onShowShortcuts={() => setShortcutsOpen(true)}
              focusKey={`${screenKey ?? ""}:${screen.scope === "target" ? (target?.id ?? "") : ""}`}
              targetSwitcher={
                <TargetSwitcher
                  targets={targets}
                  activeTargetId={target?.id ?? null}
                  onSelect={handleSelectTarget}
                  onManage={() => navigate("/connections")}
                />
              }
            />
          </div>
        </div>
        {/* Keyed by screen, so each screen fades in on navigation. */}
        <div className={styles.content} key={screenKey ?? "none"}>
          {loadError && (
            <Alert tone="critical" onRetry={() => queryClient.refetchQueries({ queryKey: TARGETS_KEY })}>
              {loadError}
            </Alert>
          )}
          {onTargetScreen && screen.section && (
            <SectionTabs section={screen.section} screenKey={screen.key} targetId={target.id} />
          )}
          {onTargetScreen && !connected && <OfflineBanner target={target} />}
          {extensionWarning && screen.scope === "target" && <Alert tone="attention">{extensionWarning}</Alert>}
          {screen.key === "fleet" && superuserTargets.length > 0 && (
            <Alert tone="attention" title={i18n.t("common:superuser.fleetTitle", { count: superuserTargets.length })}>
              {i18n.t("common:superuser.fleetBody", { names: superuserTargets.map((t) => t.name).join(", ") })}
            </Alert>
          )}
          {screen.scope === "target" && target?.read_only && (
            <Alert tone="info" compact>
              {i18n.t("common:shell.readOnly", { name: target.name })}
            </Alert>
          )}
          <ModeContext.Provider value={mode}>
            {/* A screen that throws shows an error here; the rail, header and
                other screens keep working. Cleared on navigation. */}
            <ErrorBoundary resetKey={`${screenKey}:${target?.id ?? ""}`}>
              <Outlet context={outletContext} />
            </ErrorBoundary>
          </ModeContext.Provider>
        </div>
      </main>
      {paletteOpen && (
        <CommandPalette
          onClose={() => setPaletteOpen(false)}
          targets={targets}
          activeTarget={target}
          connected={connected}
          onSelectTarget={handleSelectTarget}
          mode={mode}
          setMode={setMode}
          onShowShortcuts={() => setShortcutsOpen(true)}
        />
      )}
      {shortcutsOpen && <ShortcutsDialog onClose={() => setShortcutsOpen(false)} />}
    </div>
  );
}

// The Users screen is admin only (the backend refuses the calls anyway).
function AdminOnly({ children }) {
  return useCan("admin") ? children : <Navigate to="/" replace />;
}

// Guards read the targets straight from the query cache rather than a prop
// from App's last render: right after a connection is created, the
// navigation can render before App does, and a stale list would bounce the
// brand-new database back to Connections.
function HomeRedirect() {
  const targets = useTargets().data ?? [];
  const stored = readStored(ACTIVE_TARGET_STORAGE_KEY);
  const landing = targets.find((t) => t.id === stored) ?? targets[0];
  if (!landing) return <Navigate to="/connections" replace />;
  // A database DbButler can't reach opens on its collected history.
  const first = landing.last_test_ok ? "dashboard" : HISTORY_SCREENS[0].key;
  return <Navigate to={screenPath(first, landing.id)} replace />;
}

// /t/:targetId — guards the per-database screens: an unknown id goes to
// Connections. A database that can't be reached right now is still let in:
// its history screens work, and TargetScreen explains the rest.
function TargetRoute() {
  const { targetId } = useParams();
  const parent = useOutletContext();
  const targets = useTargets().data ?? [];
  const target = targets.find((t) => t.id === targetId);
  if (!target) return <Navigate to="/connections" replace />;
  return <Outlet context={{ ...parent, target }} />;
}

// Above every per-database screen while DbButler can't reach the database:
// what's wrong, that what you see is collected history, and where to fix it.
function OfflineBanner({ target }) {
  const navigate = useNavigate();
  const neverConnected = target.last_test_ok == null;
  const checked = target.last_test_at ? new Date(target.last_test_at).toLocaleString(i18n.language) : null;
  return (
    <Alert
      tone="attention"
      title={i18n.t(neverConnected ? "common:offline.titleNever" : "common:offline.title", { name: target.name })}
    >
      <p>{i18n.t("common:offline.body")}</p>
      {!neverConnected && (target.last_test_message || checked) && (
        <p>
          {checked && i18n.t("common:offline.lastCheck", { time: checked })} {target.last_test_message}
        </p>
      )}
      <button type="button" className="button-link" onClick={() => navigate("/connections")}>
        {i18n.t("common:offline.openConnections")}
      </button>
    </Alert>
  );
}

// In place of a screen that needs live data while the database can't be
// reached: says so and offers the screens that work from history.
function NeedsConnection({ target, screen }) {
  const screenName = i18n.t(`common:screens.${screen.key}`);
  return (
    <EmptyState
      icon={Unplug}
      title={i18n.t("common:offline.screenTitle", { screen: screenName, name: target.name })}
      action={
        <ul className={styles.historyLinks}>
          {HISTORY_SCREENS.map((s) => (
            <li key={s.key}>
              <Link to={screenPath(s.key, target.id)} className="button-secondary button-sm">
                <s.icon size={14} aria-hidden="true" />
                {i18n.t(`common:screens.${s.key}`)}
              </Link>
            </li>
          ))}
        </ul>
      }
    >
      {i18n.t("common:offline.screenBody")}
    </EmptyState>
  );
}

// Unknown screen under /t/:targetId (typo, old bookmark). Absolute target:
// a relative "dashboard" inside a splat route resolves against the whole
// unmatched URL and would redirect forever (/t/x/typo/dashboard/...).
function TargetFallback() {
  const { targetId } = useParams();
  return <Navigate to={screenPath("dashboard", targetId)} replace />;
}

// Renders a per-database screen keyed by the target id, so switching
// database remounts it with fresh local state.
function TargetScreen({ component: Screen }) {
  const { target } = useOutletContext();
  const { screenKey } = useCurrentScreen();
  const screen = SCREEN_BY_KEY[screenKey];
  if (screen && !screenAvailable(screen, target)) return <NeedsConnection target={target} screen={screen} />;
  return <Screen key={target.id} targetId={target.id} target={target} />;
}

// Connections keeps its callback props; they now write straight into the
// targets query cache.
function ConnectionsRoute({ targets, loadFailed }) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { selectedTargetId, setSelectedTargetId } = useOutletContext();

  const updateTargets = (updater) => queryClient.setQueryData(TARGETS_KEY, (prev = []) => updater(prev));

  const handleCreated = (created) => {
    updateTargets((prev) => [...prev, created]);
    setSelectedTargetId(created.id);
    navigate(screenPath("dashboard", created.id));
  };

  const handleRemoved = (id) => {
    const remaining = targets.filter((t) => t.id !== id);
    updateTargets((prev) => prev.filter((t) => t.id !== id));
    queryClient.removeQueries({ queryKey: ["target", id] });
    if (selectedTargetId === id) setSelectedTargetId(remaining[0]?.id ?? null);
  };

  // Shared by retest, rename, pause/resume and the schema allowlist — all
  // "merge this partial update into the matching target by id," never a
  // full replace. A changed allowlist changes what every screen computes, so
  // that database's cached data is dropped to stale.
  const handleUpdated = (id, updated) => {
    const before = targets.find((t) => t.id === id);
    updateTargets((prev) => prev.map((t) => (t.id === id ? { ...t, ...updated } : t)));
    const schemasChanged =
      updated && "allowed_schemas" in updated &&
      JSON.stringify(updated.allowed_schemas ?? null) !== JSON.stringify(before?.allowed_schemas ?? null);
    if (schemasChanged) queryClient.invalidateQueries({ queryKey: ["target", id] });
  };

  return (
    <ConnectionsScreen
      targets={targets}
      activeTargetId={selectedTargetId}
      onCreated={handleCreated}
      onRemoved={handleRemoved}
      onUpdated={handleUpdated}
      onSelect={setSelectedTargetId}
      loadFailed={loadFailed}
    />
  );
}
