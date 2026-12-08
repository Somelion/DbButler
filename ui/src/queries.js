import { useQuery } from "@tanstack/react-query";
import { api } from "./api";
import { useCan } from "./CurrentUser";
import { targetKey } from "./queryClient";

// Query definitions used by more than one component. Screen-local queries
// live in the screen itself, following the same key convention.

export const TARGETS_KEY = ["targets"];

export const targetsQuery = () => ({
  queryKey: TARGETS_KEY,
  queryFn: ({ signal }) => api.listTargets({ signal }),
  // Changes through this UI (create/rename/retest/remove) write the result
  // straight into the cache. The background jobs also update each
  // connection's status (reachable or not, last_test_ok), so it's reread
  // every minute for the database switcher's status dot.
  staleTime: Infinity,
  refetchInterval: 60_000,
});

export const useTargets = () => useQuery(targetsQuery());

// The saved connection with this id, or undefined while targets load.
export const useTarget = (targetId) => {
  const { data } = useTargets();
  return data?.find((target) => target.id === targetId);
};

// True when the connection is in read-only mode (Connections screen), or
// the logged-in user is a viewer (Sprint 16): every screen hides its write
// buttons (Apply, Vacuum, Analyze, Cancel, Terminate, Drop, Undo, stats
// resets). The backend refuses them too (403).
export const useReadOnly = (targetId) => {
  const target = useTarget(targetId);
  const canWrite = useCan("dba");
  return !canWrite || Boolean(target?.read_only);
};

// True for the bundled demo database (docker compose --profile demo):
// reached as the compose service from inside the stack, or as the "demo"
// database on this machine. Developer hints such as
// demo/stage-lock-incident.sh only make sense there (Sprint 10).
const DEMO_HOSTS = new Set(["pgdba-demo-target"]);
const LOCAL_HOSTS = new Set(["localhost", "127.0.0.1", "::1", "host.docker.internal"]);
export const isDemoTarget = (target) =>
  Boolean(target) && (DEMO_HOSTS.has(target.host) || (LOCAL_HOSTS.has(target.host) && target.dbname === "demo"));

export const useIsDemoTarget = (targetId) => isDemoTarget(useTarget(targetId));

export const queryAnalysesQuery = (targetId) => ({
  queryKey: targetKey(targetId, "query-analyses"),
  queryFn: ({ signal }) => api.getQueryAnalyses(targetId, { signal }),
});

// EXPLAIN History (newest first, without plans). Shared by the screen, the
// EXPLAIN form and the app-wide "EXPLAIN finished" watcher (App.jsx).
export const explainRunsQuery = (targetId) => ({
  queryKey: targetKey(targetId, "explain-runs"),
  queryFn: ({ signal }) => api.listExplainRuns(targetId, { signal }),
});
export const EXPLAIN_RUN_POLL_MS = 3000;
// Polled only while a run is still going.
export const pollWhileExplainPending = (query) =>
  query.state.data?.runs.some((run) => run.status === "pending") ? EXPLAIN_RUN_POLL_MS : false;

export const extensionStatusQuery = (targetId) => ({
  queryKey: targetKey(targetId, "extension-status"),
  queryFn: ({ signal }) => api.getExtensionStatus(targetId, { signal }),
  // Whether pg_stat_statements is installed rarely changes mid-session.
  staleTime: 5 * 60_000,
});

export const dashboardSettingsQuery = () => ({
  queryKey: ["dashboard-settings"],
  queryFn: ({ signal }) => api.getDashboardSettings({ signal }),
});
