// In the Docker deployment, nginx serves this build and reverse-proxies
// /api/* to the backend (see ui/nginx.conf), so a relative base keeps every
// request same-origin — no CORS, no hardcoded backend host/port. Local
// `npm run dev` (no nginx in front) still needs an absolute backend URL,
// defaulted to the docker-compose default port.
const API_BASE = import.meta.env.VITE_API_BASE || (import.meta.env.PROD ? "" : "http://localhost:8000");

// Sprint 16: people log in as local users. The session lives in an
// HttpOnly cookie the backend sets, so no secret is kept in JavaScript;
// every request sends it (credentials) and carries X-DbButler-Request, which
// the backend requires on writes so another site can't forge one.
let unauthorizedHandler = null;

// AuthGate registers itself here so a 401 surfacing from ANY screen's
// request (the session ended: idle timeout, logout elsewhere, a changed
// role) bounces the whole app back to the login screen.
export function onUnauthorized(handler) {
  unauthorizedHandler = handler;
}

// Raised for any non-2xx response, carrying the HTTP status so callers (and
// the query client's retry policy) can tell a 4xx from a network blip.
export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function send(path, options = {}) {
  const { headers: extraHeaders, ...rest } = options;
  const headers = {
    "Content-Type": "application/json",
    "X-DbButler-Request": "1",
    ...extraHeaders,
  };

  const res = await fetch(`${API_BASE}${path}`, { ...rest, headers, credentials: "include" });

  if (res.status === 401 && !path.startsWith("/api/auth/")) {
    const body = await res.json().catch(() => ({}));
    unauthorizedHandler?.();
    throw new ApiError(body.detail || "Log in to continue.", 401);
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new ApiError(body.detail || `Request failed (${res.status})`, res.status);
  }
  return res;
}

async function request(path, options = {}) {
  const res = await send(path, options);
  return res.status === 204 ? null : res.json();
}

// For the few endpoints that answer with a document rather than JSON (the
// weekly report's HTML).
async function requestText(path, options = {}) {
  const res = await send(path, options);
  return res.text();
}

const APPLY_JOB_POLL_MS = 2000;
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Starts an Index Advisor Apply job and polls it until it's done: resolves
// with its ActionRunResult, or rejects with the reason it failed. A poll
// that fails on the network is retried; the job keeps running server-side.
async function runIndexApplyJob(targetId, body) {
  let job = await request(`/api/targets/${targetId}/index-advisor/apply-jobs`, {
    method: "POST",
    body: JSON.stringify(body),
  });
  let networkFailures = 0;
  while (job.status === "running") {
    await sleep(APPLY_JOB_POLL_MS);
    try {
      job = await request(`/api/targets/${targetId}/index-advisor/apply-jobs/${encodeURIComponent(job.job_id)}`);
      networkFailures = 0;
    } catch (err) {
      // A 4xx (the job is gone, the session ended) won't change by asking again.
      if (err?.status >= 400 && err?.status < 500) throw err;
      networkFailures += 1;
      if (networkFailures >= 5) throw err;
    }
  }
  if (job.status === "error") throw new Error(job.error || "Apply failed.");
  return job.result;
}

// Every read takes an optional trailing `opts` ({ signal }) — TanStack
// Query passes an AbortSignal, so switching database or leaving a screen
// cancels the in-flight request instead of letting a slow response from the
// old target land on the new one.
export const api = {
  // Sprint 16: login and the current user.
  authStatus: (opts) => request("/api/auth/status", opts),
  login: (username, password) =>
    request("/api/auth/login", { method: "POST", body: JSON.stringify({ username, password }) }),
  logout: () => request("/api/auth/logout", { method: "POST" }),
  changePassword: (currentPassword, newPassword) =>
    request("/api/auth/password", {
      method: "POST",
      body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
    }),
  listUsers: (opts) => request("/api/users", opts),
  createUser: (payload) => request("/api/users", { method: "POST", body: JSON.stringify(payload) }),
  updateUser: (id, payload) => request(`/api/users/${id}`, { method: "PATCH", body: JSON.stringify(payload) }),
  resetUserPassword: (id, password) =>
    request(`/api/users/${id}/reset-password`, { method: "POST", body: JSON.stringify({ password }) }),
  getAuditLog: (params, opts) => {
    const query = new URLSearchParams(Object.entries(params).filter(([, v]) => v != null && v !== "")).toString();
    return request(`/api/audit-log${query ? `?${query}` : ""}`, opts);
  },
  getFleet: (opts) => request("/api/fleet", opts),
  // UX3: "Remind me in 7 days" on a standing warning, per user (audited).
  getNoticeSnoozes: (opts) => request("/api/notices/snoozes", opts),
  snoozeNotice: (targetId, notice, days = 7) =>
    request(`/api/targets/${targetId}/notices/${notice}/snooze`, { method: "PUT", body: JSON.stringify({ days }) }),
  unsnoozeNotice: (targetId, notice) =>
    request(`/api/targets/${targetId}/notices/${notice}/snooze`, { method: "DELETE" }),
  getConfigDiff: (left, right, opts) =>
    request(`/api/fleet/config-diff?left=${encodeURIComponent(left)}&right=${encodeURIComponent(right)}`, opts),
  // The safe-action pipeline's preview: the statements Apply would run, the
  // rollback saved for each and the check after it. Nothing changes.
  previewIndexFinding: (targetId, findingId, analysisId) =>
    request(`/api/targets/${targetId}/index-advisor/preview`, {
      method: "POST",
      body: JSON.stringify(analysisId ? { analysis_id: analysisId } : { finding_id: findingId }),
    }),
  previewTableHealthFinding: (targetId, schemaName, tableName, findingId) =>
    request(`/api/targets/${targetId}/table-health/preview`, {
      method: "POST",
      body: JSON.stringify({ schema_name: schemaName, table_name: tableName, finding_id: findingId }),
    }),
  // In-app assistant: starts a background job; poll getAssistantAnswer.
  askAssistant: (targetId, question) =>
    request(`/api/targets/${targetId}/assistant`, {
      method: "POST",
      body: JSON.stringify({ question, tz_offset_minutes: -new Date().getTimezoneOffset() }),
    }),
  getAssistantAnswer: (targetId, jobId, opts) =>
    request(`/api/targets/${targetId}/assistant/${encodeURIComponent(jobId)}`, opts),
  checkAuth: (opts) => request("/api/auth/check", opts),
  // The running release (repo-root .version), shown at the bottom of the nav.
  getVersion: (opts) => request("/api/version", opts),
  listTargets: (opts) => request("/api/targets", opts),
  createTarget: (payload) => request("/api/targets", { method: "POST", body: JSON.stringify(payload) }),
  deleteTarget: (id) => request(`/api/targets/${id}`, { method: "DELETE" }),
  updateTarget: (id, payload) => request(`/api/targets/${id}`, { method: "PATCH", body: JSON.stringify(payload) }),
  testNewConnection: (payload) => request("/api/targets/test", { method: "POST", body: JSON.stringify(payload) }),
  retestTarget: (id) => request(`/api/targets/${id}/test`, { method: "POST" }),
  listTargetSchemas: (id) => request(`/api/targets/${id}/schemas`),
  listNewConnectionSchemas: (payload) =>
    request("/api/targets/schemas", { method: "POST", body: JSON.stringify(payload) }),
  getMetric: (targetId, metricName, opts) => request(`/api/targets/${targetId}/metrics/${metricName}`, opts),
  getActivity: (targetId, opts) => request(`/api/targets/${targetId}/activity`, opts),
  cancelQuery: (targetId, pid) => request(`/api/targets/${targetId}/activity/${pid}/cancel`, { method: "POST" }),
  terminateSession: (targetId, pid) =>
    request(`/api/targets/${targetId}/activity/${pid}/terminate`, { method: "POST" }),
  getTableHealth: (targetId, opts) => request(`/api/targets/${targetId}/table-health`, opts),
  getTableHealthFindings: (targetId, schemaName, tableName, opts) =>
    request(
      `/api/targets/${targetId}/table-health/${encodeURIComponent(schemaName)}/${encodeURIComponent(tableName)}/findings`,
      opts
    ),
  // The server always re-derives the DDL itself from schema_name/table_name
  // + finding_id — it never runs DDL text supplied by the client.
  applyTableHealthFinding: (targetId, schemaName, tableName, findingId) =>
    request(`/api/targets/${targetId}/table-health/apply`, {
      method: "POST",
      body: JSON.stringify({ schema_name: schemaName, table_name: tableName, finding_id: findingId }),
    }),
  getTableHealthDeepScanStatus: (targetId, opts) => request(`/api/targets/${targetId}/table-health/deep-scan`, opts),
  runTableHealthDeepScan: (targetId) =>
    request(`/api/targets/${targetId}/table-health/deep-scan`, { method: "POST" }),
  getDashboard: (targetId, opts) => request(`/api/targets/${targetId}/dashboard`, opts),
  getExtensionStatus: (targetId, opts) => request(`/api/targets/${targetId}/extension-status`, opts),
  getDashboardSettings: (opts) => request("/api/dashboard-settings", opts),
  updateDashboardSettings: (payload) =>
    request("/api/dashboard-settings", { method: "PUT", body: JSON.stringify(payload) }),
  getWaitEvents: (targetId, opts) => request(`/api/targets/${targetId}/wait-events`, opts),
  getWaitEventTrend: (targetId, hours, opts) =>
    request(`/api/targets/${targetId}/wait-events/trend?hours=${hours}`, opts),
  getQueryStats: (targetId, opts) => request(`/api/targets/${targetId}/query-stats`, opts),
  // One statement's live totals plus its Query History intervals (Sprint 13).
  getQueryDetail: (targetId, queryid, hours, opts) =>
    request(`/api/targets/${targetId}/query-stats/${encodeURIComponent(queryid)}?hours=${hours}`, opts),
  explainQuery: (targetId, query) =>
    request(`/api/targets/${targetId}/explain`, { method: "POST", body: JSON.stringify({ query }) }),
  // EXPLAIN ANALYZE in the background, kept in EXPLAIN History.
  startExplainRun: (targetId, query) =>
    request(`/api/targets/${targetId}/explain-runs`, { method: "POST", body: JSON.stringify({ query }) }),
  listExplainRuns: (targetId, opts) => request(`/api/targets/${targetId}/explain-runs`, opts),
  getExplainRun: (targetId, runId, opts) =>
    request(`/api/targets/${targetId}/explain-runs/${encodeURIComponent(runId)}`, opts),
  // Stops a run that is still going: its statement is cancelled on the database.
  stopExplainRun: (targetId, runId) =>
    request(`/api/targets/${targetId}/explain-runs/${encodeURIComponent(runId)}/stop`, { method: "POST" }),
  // Type, column and example values (from pg_stats) for each $N of a
  // normalized query. Nothing runs: the query is only prepared.
  getParamHints: (targetId, query) =>
    request(`/api/targets/${targetId}/param-hints`, { method: "POST", body: JSON.stringify({ query }) }),
  diagnose: (targetId, opts) => request(`/api/targets/${targetId}/diagnose`, opts),
  getIndexAdvisor: (targetId, opts) => request(`/api/targets/${targetId}/index-advisor`, opts),
  // Same story as applyTableHealthFinding — the server re-derives the DDL
  // from finding_id (or, for an AI covering-index suggestion, looks it up
  // by analysis_id from what it already generated and stored itself).
  //
  // Apply runs as a background job: a REINDEX or CONCURRENTLY build of a big
  // index takes minutes, longer than the proxy waits for one request. These
  // start the job and resolve with its result (ActionRunResult) once done.
  applyIndexFinding: (targetId, findingId) => runIndexApplyJob(targetId, { finding_id: findingId }),
  applyIndexCoverageAnalysis: (targetId, analysisId) => runIndexApplyJob(targetId, { analysis_id: analysisId }),
  getSchemaLint: (targetId, opts) => request(`/api/targets/${targetId}/schema-lint`, opts),
  getConfigAdvisor: (targetId, opts) => request(`/api/targets/${targetId}/config-advisor`, opts),
  getReplicationAdvisor: (targetId, opts) => request(`/api/targets/${targetId}/replication-advisor`, opts),
  getBackupAdvisor: (targetId, opts) => request(`/api/targets/${targetId}/backup-advisor`, opts),
  getPreUpgradeAdvisor: (targetId, opts) => request(`/api/targets/${targetId}/pre-upgrade-advisor`, opts),
  getSecurityAdvisor: (targetId, opts) => request(`/api/targets/${targetId}/security-advisor`, opts),
  getExtensionAdvisor: (targetId, opts) => request(`/api/targets/${targetId}/extension-advisor`, opts),
  getPgBouncerConnection: (targetId, opts) => request(`/api/targets/${targetId}/pgbouncer`, opts),
  testNewPgBouncerConnection: (targetId, payload) =>
    request(`/api/targets/${targetId}/pgbouncer/test`, { method: "POST", body: JSON.stringify(payload) }),
  savePgBouncerConnection: (targetId, payload) =>
    request(`/api/targets/${targetId}/pgbouncer`, { method: "POST", body: JSON.stringify(payload) }),
  retestPgBouncerConnection: (targetId) =>
    request(`/api/targets/${targetId}/pgbouncer/retest`, { method: "POST" }),
  deletePgBouncerConnection: (targetId) => request(`/api/targets/${targetId}/pgbouncer`, { method: "DELETE" }),
  // Sprint 14: host metrics source (node_exporter / Prometheus in your network).
  getHostSource: (targetId, opts) => request(`/api/targets/${targetId}/host-source`, opts),
  testHostSource: (targetId, payload) =>
    request(`/api/targets/${targetId}/host-source/test`, { method: "POST", body: JSON.stringify(payload) }),
  saveHostSource: (targetId, payload) =>
    request(`/api/targets/${targetId}/host-source`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteHostSource: (targetId) => request(`/api/targets/${targetId}/host-source`, { method: "DELETE" }),
  getHostTrends: (targetId, hours, opts) => request(`/api/targets/${targetId}/host-trends?hours=${hours}`, opts),
  // Sprint 15: server log source, upload and the plans found in the log.
  getLogSource: (targetId, opts) => request(`/api/targets/${targetId}/log-source`, opts),
  testLogSource: (targetId, payload) =>
    request(`/api/targets/${targetId}/log-source/test`, { method: "POST", body: JSON.stringify(payload) }),
  saveLogSource: (targetId, payload) =>
    request(`/api/targets/${targetId}/log-source`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteLogSource: (targetId) => request(`/api/targets/${targetId}/log-source`, { method: "DELETE" }),
  // The file goes up as the raw body (no multipart); the backend masks its
  // events and never keeps the file.
  uploadServerLog: (targetId, file, timezone) =>
    request(
      `/api/targets/${targetId}/server-logs/upload${timezone ? `?timezone=${encodeURIComponent(timezone)}` : ""}`,
      { method: "POST", body: file, headers: { "Content-Type": "application/octet-stream" } }
    ),
  getLogPlans: (targetId, queryid, opts) =>
    request(`/api/targets/${targetId}/server-logs/plans?queryid=${encodeURIComponent(queryid)}`, opts),
  // Sprint 15: backup tool exporter (pgBackRest / WAL-G).
  getBackupSource: (targetId, opts) => request(`/api/targets/${targetId}/backup-source`, opts),
  testBackupSource: (targetId, payload) =>
    request(`/api/targets/${targetId}/backup-source/test`, { method: "POST", body: JSON.stringify(payload) }),
  saveBackupSource: (targetId, payload) =>
    request(`/api/targets/${targetId}/backup-source`, { method: "PUT", body: JSON.stringify(payload) }),
  deleteBackupSource: (targetId) => request(`/api/targets/${targetId}/backup-source`, { method: "DELETE" }),
  getIoTrends: (targetId, hours, opts) => request(`/api/targets/${targetId}/io-trends?hours=${hours}`, opts),
  getIndexTesting: (targetId, opts) => request(`/api/targets/${targetId}/index-testing`, opts),
  getAppliedActions: (targetId, opts) => request(`/api/targets/${targetId}/applied-actions`, opts),
  undoAppliedAction: (targetId, actionId) =>
    request(`/api/targets/${targetId}/applied-actions/${actionId}/undo`, { method: "POST" }),
  dropTrackedIndex: (targetId, trackedId) =>
    request(`/api/targets/${targetId}/index-testing/${trackedId}/drop`, { method: "POST" }),
  archiveFinding: (targetId, finding) =>
    request(`/api/targets/${targetId}/advisor/archive`, { method: "POST", body: JSON.stringify(finding) }),
  getArchivedFindings: (targetId, opts) => request(`/api/targets/${targetId}/advisor/archive`, opts),
  restoreFinding: (targetId, findingId) =>
    request(`/api/targets/${targetId}/advisor/archive/${encodeURIComponent(findingId)}`, { method: "DELETE" }),
  // Sprint 11: the ranked to-do list and each finding's snooze / owner /
  // note. `finding` is the snapshot shown on the Archive screen's Snoozed list.
  getPriorities: (targetId, limit, opts) => request(`/api/targets/${targetId}/priorities?limit=${limit}`, opts),
  getFindingStates: (targetId, opts) => request(`/api/targets/${targetId}/finding-states`, opts),
  saveFindingState: (targetId, findingId, payload) =>
    request(`/api/targets/${targetId}/finding-states/${encodeURIComponent(findingId)}`, {
      method: "PUT",
      body: JSON.stringify(payload),
    }),
  clearFindingState: (targetId, findingId) =>
    request(`/api/targets/${targetId}/finding-states/${encodeURIComponent(findingId)}`, { method: "DELETE" }),
  // action: "snooze" (with snoozed_until) | "archive"
  bulkFindingAction: (targetId, payload) =>
    request(`/api/targets/${targetId}/finding-states/bulk`, { method: "POST", body: JSON.stringify(payload) }),
  getMaintenanceWindows: (targetId, opts) => request(`/api/targets/${targetId}/maintenance-windows`, opts),
  createMaintenanceWindow: (targetId, payload) =>
    request(`/api/targets/${targetId}/maintenance-windows`, { method: "POST", body: JSON.stringify(payload) }),
  deleteMaintenanceWindow: (targetId, windowId) =>
    request(`/api/targets/${targetId}/maintenance-windows/${encodeURIComponent(windowId)}`, { method: "DELETE" }),
  detectHardware: (targetId, opts) => request(`/api/targets/${targetId}/hardware-profile/detect`, opts),
  getHardwareProfile: (targetId, opts) => request(`/api/targets/${targetId}/hardware-profile`, opts),
  saveHardwareProfile: (targetId, payload) =>
    request(`/api/targets/${targetId}/hardware-profile`, { method: "POST", body: JSON.stringify(payload) }),
  getConfigTuning: (targetId, opts) => request(`/api/targets/${targetId}/config-tuning`, opts),
  analyzeTable: (targetId, schemaName, tableName) =>
    request(`/api/targets/${targetId}/maintenance/analyze`, {
      method: "POST",
      body: JSON.stringify({ schema_name: schemaName, table_name: tableName }),
    }),
  vacuumTable: (targetId, schemaName, tableName, analyze) =>
    request(`/api/targets/${targetId}/maintenance/vacuum`, {
      method: "POST",
      body: JSON.stringify({ schema_name: schemaName, table_name: tableName, analyze }),
    }),
  resetTableStats: (targetId, schemaName, tableName) =>
    request(`/api/targets/${targetId}/maintenance/reset-table-stats`, {
      method: "POST",
      body: JSON.stringify({ schema_name: schemaName, table_name: tableName }),
    }),
  // ANALYZE ("analyze") or VACUUM (ANALYZE) ("vacuum") every table in a
  // schema, as a background job: poll getSchemaJob until its status isn't
  // "running".
  startSchemaMaintenance: (targetId, operation, schemaName) =>
    request(`/api/targets/${targetId}/maintenance/${operation}-schema`, {
      method: "POST",
      body: JSON.stringify({ schema_name: schemaName }),
    }),
  getSchemaJob: (targetId, jobId, opts) =>
    request(`/api/targets/${targetId}/maintenance/schema-jobs/${encodeURIComponent(jobId)}`, opts),
  resetQueryStats: (targetId) =>
    request(`/api/targets/${targetId}/maintenance/reset-query-stats`, { method: "POST" }),
  getTrends: (targetId, hours, opts) => request(`/api/targets/${targetId}/trends?hours=${hours}`, opts),
  getTableTrendsSummary: (targetId, metric, opts) =>
    request(`/api/targets/${targetId}/table-trends/summary?metric=${metric}`, opts),
  getTableTrends: (targetId, metric, hours, tables, opts) => {
    const tableParams = tables.map((t) => `tables=${encodeURIComponent(t)}`).join("&");
    return request(`/api/targets/${targetId}/table-trends?metric=${metric}&hours=${hours}&${tableParams}`, opts);
  },
  getSchedulerJobs: (opts) => request("/api/scheduler/jobs", opts),
  updateSchedulerJob: (jobName, payload) =>
    request(`/api/scheduler/jobs/${encodeURIComponent(jobName)}`, { method: "PUT", body: JSON.stringify(payload) }),
  getDeepScanFindings: (targetId, status, opts) =>
    request(`/api/targets/${targetId}/deep-scan/findings${status ? `?status=${status}` : ""}`, opts),
  getAiSettings: (opts) => request("/api/ai/settings", opts),
  updateAiSettings: (payload) => request("/api/ai/settings", { method: "PUT", body: JSON.stringify(payload) }),
  // Severity thresholds (Settings → Thresholds): send only the changed ones.
  getThresholds: (opts) => request("/api/thresholds", opts),
  updateThresholds: (values) => request("/api/thresholds", { method: "PUT", body: JSON.stringify({ values }) }),
  getAlertSettings: (opts) => request("/api/alerts/settings", opts),
  updateAlertSettings: (payload) => request("/api/alerts/settings", { method: "PUT", body: JSON.stringify(payload) }),
  testAlertWebhook: () => request("/api/alerts/test", { method: "POST" }),
  anonymizeQueryPreview: (targetId, query, opts) =>
    request(`/api/targets/${targetId}/anonymize-preview`, { method: "POST", body: JSON.stringify({ query }), ...opts }),
  createQueryAnalysis: (targetId, payload) =>
    request(`/api/targets/${targetId}/query-analyses`, { method: "POST", body: JSON.stringify(payload) }),
  getQueryAnalyses: (targetId, opts) => request(`/api/targets/${targetId}/query-analyses`, opts),
  cancelQueryAnalysis: (targetId, analysisId) =>
    request(`/api/targets/${targetId}/query-analyses/${analysisId}/cancel`, { method: "POST" }),
  createIndexCoverageAnalysis: (targetId, findingId) =>
    request(`/api/targets/${targetId}/index-coverage-analyses`, {
      method: "POST",
      body: JSON.stringify({ finding_id: findingId }),
    }),
  getIndexCoverageAnalyses: (targetId, findingId, opts) =>
    request(`/api/targets/${targetId}/index-coverage-analyses?finding_id=${encodeURIComponent(findingId)}`, opts),
  getQueryHistorySummary: (targetId, opts) => request(`/api/targets/${targetId}/query-history/summary`, opts),
  getQueryHistory: (targetId, hours, queryids, opts) => {
    const idParams = queryids.map((id) => `queryids=${encodeURIComponent(id)}`).join("&");
    return request(`/api/targets/${targetId}/query-history?hours=${hours}&${idParams}`, opts);
  },
  getPlanRegressions: (targetId, opts) => request(`/api/targets/${targetId}/plan-regressions`, opts),
  getRefactoringAdvisor: (targetId, opts) => request(`/api/targets/${targetId}/refactoring-advisor`, opts),
  // Read-only: HypoPG plans with hypothetical indexes kept in the session's
  // memory; nothing is created on the target.
  runWhatIf: (targetId, candidates, hours) =>
    request(`/api/targets/${targetId}/what-if`, { method: "POST", body: JSON.stringify({ candidates, hours }) }),
  // queryidText is the decimal string from the finding's id, never a JSON
  // number — a 64-bit queryid would be rounded.
  getPlanHistory: (targetId, queryidText, opts) =>
    request(`/api/targets/${targetId}/plan-regressions/${encodeURIComponent(queryidText)}/plans`, opts),
  // `until` (ISO string, optional) ends the window in the past — the map's
  // time slider.
  getWorkloadGraph: (targetId, hours, opts, until) =>
    request(
      `/api/targets/${targetId}/workload-graph?hours=${hours}${until ? `&until=${encodeURIComponent(until)}` : ""}`,
      opts
    ),
  getTimeline: (targetId, hours, until, opts) =>
    request(
      `/api/targets/${targetId}/timeline?hours=${hours}${until ? `&until=${encodeURIComponent(until)}` : ""}`,
      opts
    ),
  getTimelineMoment: (targetId, at, opts) =>
    request(`/api/targets/${targetId}/timeline/moment?at=${encodeURIComponent(at)}`, opts),
  // Sends facts (counts, table/lock names, finding titles) — never query
  // text — to the configured AI provider. Starts a background job; poll
  // getTimelineExplanation until its status isn't "pending".
  explainTimeline: (targetId, start, end) =>
    request(`/api/targets/${targetId}/timeline/explain`, { method: "POST", body: JSON.stringify({ start, end }) }),
  getTimelineExplanation: (targetId, jobId, opts) =>
    request(`/api/targets/${targetId}/timeline/explain/${encodeURIComponent(jobId)}`, opts),
  // Nothing in `sql` is executed: the backend parses it with PostgreSQL's
  // grammar. With a targetId it also reads that database's live lock and
  // size information to predict the impact.
  lintMigration: (sql, targetId) =>
    request("/api/migration-lint", { method: "POST", body: JSON.stringify({ sql, target_id: targetId ?? null }) }),
  getReports: (targetId, opts) => request(`/api/targets/${targetId}/reports`, opts),
  createReport: (targetId) => request(`/api/targets/${targetId}/reports`, { method: "POST" }),
  getReport: (reportId, opts) => request(`/api/reports/${encodeURIComponent(reportId)}`, opts),
  getReportHtml: (reportId, opts) => requestText(`/api/reports/${encodeURIComponent(reportId)}/html`, opts),
  getIntegrations: (opts) => request("/api/integrations", opts),
  // Feature flags from the server's .env (APP_FEATURE_*).
  getFeatures: (opts) => request("/api/features", opts),
  getWorkloadTable: (targetId, schemaName, tableName, hours, opts, until) =>
    request(
      `/api/targets/${targetId}/workload-graph/tables/${encodeURIComponent(schemaName)}/${encodeURIComponent(tableName)}?hours=${hours}${until ? `&until=${encodeURIComponent(until)}` : ""}`,
      opts
    ),
};
