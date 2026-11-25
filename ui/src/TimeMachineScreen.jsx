import { useEffect, useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { Bot, ChevronLeft, ChevronRight, Pause, Play, Rewind, SkipBack, SkipForward, Upload } from "lucide-react";
import styles from "./TimeMachineScreen.module.css";
import tableStyles from "./components/Table.module.css";
import { api } from "./api";
import { formatMs } from "./format";
import { formatDuration as formatSpan } from "./chartGaps";
import { targetKey } from "./queryClient";
import { useIsDemoTarget } from "./queries";
import { screenPath } from "./routes";
import { Alert, Badge, Card, Dialog, EmptyState, Field, SegmentedControl, SeverityBadge, Skeleton } from "./components";
import LockTreeView from "./LockTreeView";
import AssistantPanel from "./AssistantPanel";
import { useCan } from "./CurrentUser";
import TimelineChart, { LOG_KINDS, MARKER_KINDS, OUTAGE_KINDS } from "./TimelineChart";

// labelKey is a key in the timeMachine namespace, translated at render.
const RANGE_OPTIONS = [
  { value: 1, labelKey: "ranges.1h" },
  { value: 6, labelKey: "ranges.6h" },
  { value: 24, labelKey: "ranges.24h" },
  { value: 168, labelKey: "ranges.7d" },
];
const DEFAULT_HOURS = 24;
const LIVE_REFRESH_MS = 60_000;
const REPLAY_STEP_MS = 1200;
// The backend's incident gap: a next snapshot further away than this
// belongs to another incident, so playback stops there.
const REPLAY_GAP_MS = 60_000;
const EXPLAIN_MARGIN_MS = 5 * 60_000;
const MARKER_LIST_LIMIT = 40;

// Date and time in the UI language; built per render so a language
// switch takes effect.
function useFormatDateTime() {
  const { i18n } = useTranslation();
  const format = new Intl.DateTimeFormat(i18n.language, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  return (value) => format.format(new Date(value));
}

const formatDuration = (ms, t) => {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return t("duration.seconds", { s });
  if (s < 3600) return t("duration.minutes", { m: Math.floor(s / 60), s: s % 60 });
  return t("duration.hours", { h: Math.floor(s / 3600), m: Math.floor((s % 3600) / 60) });
};

// An outage marker (collector down / database unreachable) is titled in the
// UI language with its own start and end; every other marker keeps the
// backend's title and detail.
function markerText(m, t, formatDateTime) {
  const outage = OUTAGE_KINDS[m.kind];
  if (outage && m.until) {
    return {
      title: t("outages.eventTitle", {
        label: t(outage.labelKey),
        from: formatDateTime(m.at),
        to: formatDateTime(m.until),
      }),
      detail: formatSpan(new Date(m.until) - new Date(m.at)),
    };
  }
  return { title: m.title, detail: m.detail };
}

function validDate(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

// View state in the URL, so a moment can be shared in a post-mortem:
//   ?hours=1|6|24|168   window length (24 by default)
//   ?until=<ISO>        window end (absent = now, refreshing live)
//   ?at=<ISO>           the moment being inspected
function useTimeParams() {
  const [searchParams, setSearchParams] = useSearchParams();
  const hoursParam = Number(searchParams.get("hours"));
  const hours = RANGE_OPTIONS.some((o) => o.value === hoursParam) ? hoursParam : DEFAULT_HOURS;
  const until = validDate(searchParams.get("until"));
  const at = validDate(searchParams.get("at"));
  // Functional update: the replay timer calls this from an earlier render,
  // and must not roll back a window change the user made in between.
  const update = (changes) =>
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        for (const [key, value] of Object.entries(changes)) {
          if (value == null) next.delete(key);
          else next.set(key, value instanceof Date ? value.toISOString() : String(value));
        }
        return next;
      },
      { replace: true }
    );
  return { hours, until, at, update };
}

// Who was at the head of the lock chain at the incident's worst moment
// (Sprint 12): pid, application, user, state and its (masked) query.
function RootBlocker({ root, t }) {
  if (root.pid === 0) {
    return <span className={styles.rootBlocker}>{t("incidents.rootPrepared", { count: root.blocked })}</span>;
  }
  const who = [root.application_name, root.usename && t("incidents.rootUser", { user: root.usename }), root.state]
    .filter(Boolean)
    .join(", ");
  return (
    <span className={styles.rootBlocker}>
      {t("incidents.root", { pid: root.pid, who: who || "—", count: root.blocked })}
      {root.query && (
        <code className={styles.rootQuery} title={root.query}>
          {root.query}
        </code>
      )}
    </span>
  );
}

function ExplainDialog({ result, error, pending, onClose, open }) {
  const { t } = useTranslation("timeMachine");
  return (
    <Dialog
      open={open}
      onClose={onClose}
      size="lg"
      title={t("explain.title")}
      description={t("explain.description")}
    >
      {pending && <Skeleton lines={5} label={t("explain.asking")} />}
      {error && <Alert tone="critical">{error.message}</Alert>}
      {result && (
        <>
          <p className={styles.narrative}>{result.narrative}</p>
          <details>
            <summary className={styles.factsSummary}>{t("explain.whatWasSent")}</summary>
            <pre className={styles.facts}>{result.facts}</pre>
          </details>
        </>
      )}
    </Dialog>
  );
}

// One server log event on the moment view (Sprint 15). A deadlock lists
// every process with what it waited for, who blocked it and its query;
// statements are stored with literals masked.
function LogEventView({ event }) {
  const { t } = useTranslation("timeMachine");
  const formatDateTime = useFormatDateTime();
  const kind = LOG_KINDS[event.kind];
  const detail = event.detail ?? {};
  const statement = detail.statement ?? detail.query;
  return (
    <li className={styles.logEvent}>
      <span className={styles.logEventHead}>
        <Badge tone={event.severity === "critical" ? "critical" : event.severity === "attention" ? "attention" : "neutral"}>
          {kind ? t(kind.labelKey) : event.kind}
        </Badge>
        <span>
          <span className={styles.markerTime}>{formatDateTime(event.at)}</span> {event.summary}
          {event.pid != null && <span className={styles.muted}> · {t("log.pid", { pid: event.pid })}</span>}
          {detail.application_name && <span className={styles.muted}> · {detail.application_name}</span>}
        </span>
      </span>
      {event.kind === "deadlock" &&
        (detail.processes ?? []).map((process) => (
          <div key={process.pid} className={styles.logProcess}>
            <span>
              {process.waits_for
                ? t("log.deadlockProcess", {
                    pid: process.pid,
                    mode: process.waits_for,
                    on: process.on,
                    blocker: process.blocked_by,
                  })
                : t("log.pid", { pid: process.pid })}
              {process.pid === event.pid && <span className={styles.muted}> · {t("log.cancelled")}</span>}
            </span>
            {process.query && <pre className={styles.logQuery}>{process.query}</pre>}
          </div>
        ))}
      {event.kind === "lock_wait" && detail.holders?.length > 0 && (
        <span className={styles.muted}>{t("log.holders", { pids: detail.holders.join(", ") })}</span>
      )}
      {event.kind !== "deadlock" && statement && <pre className={styles.logQuery}>{statement}</pre>}
    </li>
  );
}

// Upload a csvlog/jsonlog file (Sprint 15): parsed and masked on the
// server, which keeps only the events, never the file.
function UploadLogDialog({ targetId, open, onClose, onShow }) {
  const { t } = useTranslation("timeMachine");
  const formatDateTime = useFormatDateTime();
  const queryClient = useQueryClient();
  const [file, setFile] = useState(null);
  const [timezone, setTimezone] = useState("");
  const upload = useMutation({
    mutationFn: () => api.uploadServerLog(targetId, file, timezone.trim() || null),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: targetKey(targetId, "timeline") }),
  });
  const result = upload.data;
  const close = () => {
    upload.reset();
    setFile(null);
    onClose();
  };
  return (
    <Dialog open={open} onClose={close} title={t("upload.title")} description={t("upload.description")}>
      <form
        className={styles.uploadForm}
        onSubmit={(e) => {
          e.preventDefault();
          if (file) upload.mutate();
        }}
      >
        <Field label={t("upload.file")} hint={t("upload.fileHint")}>
          <input type="file" accept=".csv,.json,.log,.gz" onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
        </Field>
        <Field label={t("upload.timezone")} hint={t("upload.timezoneHint")}>
          <input value={timezone} onChange={(e) => setTimezone(e.target.value)} placeholder="Europe/Tallinn" />
        </Field>
        <div>
          <button type="submit" className="button-primary" disabled={!file || upload.isPending}>
            <Upload size={13} aria-hidden="true" />
            {upload.isPending ? t("upload.uploading") : t("upload.submit")}
          </button>
        </div>
        {upload.error && <Alert tone="critical">{upload.error.message}</Alert>}
        {result && (
          <Alert tone={result.events ? "healthy" : "info"}>
            {t("upload.result", {
              records: result.records,
              events: result.events,
              newEvents: result.new_events,
              format: result.format,
              timezone: result.timezone,
            })}
            {result.unreadable > 0 && ` ${t("upload.unreadable", { count: result.unreadable })}`}
            {Object.keys(result.by_kind).length > 0 && (
              <span>
                {" "}
                (
                {Object.entries(result.by_kind)
                  .map(([kind, n]) => `${LOG_KINDS[kind] ? t(LOG_KINDS[kind].labelKey) : kind}: ${n}`)
                  .join(", ")}
                )
              </span>
            )}
            {result.first_at && (
              <>
                {" "}
                {t("upload.span", { from: formatDateTime(result.first_at), to: formatDateTime(result.last_at) })}{" "}
                <button
                  type="button"
                  className="button-link"
                  onClick={() => {
                    onShow(result.first_at, result.last_at);
                    close();
                  }}
                >
                  {t("upload.show")}
                </button>
              </>
            )}
          </Alert>
        )}
      </form>
    </Dialog>
  );
}

function MomentPanel({ targetId, at, moment, replay }) {
  const { t } = useTranslation("timeMachine");
  const formatDateTime = useFormatDateTime();
  if (!at) {
    return (
      <Card title={t("moment.pickTitle")}>
        <EmptyState icon={Rewind} title={t("moment.nothingSelected")}>
          {t("moment.pickHint")}
        </EmptyState>
      </Card>
    );
  }
  const data = moment.data;
  return (
    <Card title={t("moment.title", { time: formatDateTime(at) })}>
      <div className={styles.replay} role="group" aria-label={t("moment.stepThrough")}>
        <button
          type="button"
          className="button-secondary button-sm"
          disabled={!data?.previous_snapshot_at}
          onClick={() => replay.goTo(data.previous_snapshot_at)}
        >
          <SkipBack size={13} aria-hidden="true" />
          {t("moment.previousSnapshot")}
        </button>
        <button
          type="button"
          className="button-secondary button-sm"
          disabled={!replay.playing && !data?.next_snapshot_at}
          onClick={replay.toggle}
        >
          {replay.playing ? <Pause size={13} aria-hidden="true" /> : <Play size={13} aria-hidden="true" />}
          {replay.playing ? t("moment.pause") : t("moment.play")}
        </button>
        <button
          type="button"
          className="button-secondary button-sm"
          disabled={!data?.next_snapshot_at}
          onClick={() => replay.goTo(data.next_snapshot_at)}
        >
          {t("moment.nextSnapshot")}
          <SkipForward size={13} aria-hidden="true" />
        </button>
      </div>

      {moment.error && <Alert tone="critical">{moment.error.message}</Alert>}
      {moment.isPending && <Skeleton lines={6} label={t("moment.loading")} />}

      {data && (
        <>
          <section className={styles.section} aria-labelledby="tm-locks">
            <h3 id="tm-locks" className={styles.sectionTitle}>
              {t("moment.blocking")}
            </h3>
            {data.lock_tree ? (
              <>
                <p className={styles.muted} role="status">
                  {t("moment.sessionsBlocked", { count: data.lock_tree.blocked_count })}
                  {data.lock_tree.max_wait_seconds != null &&
                    `, ${t("longestWait", { seconds: data.lock_tree.max_wait_seconds })}`}
                  {t("moment.snapshotAt", { time: formatDateTime(data.lock_tree.collected_at) })}
                </p>
                <LockTreeView tree={data.lock_tree} />
              </>
            ) : (
              <p className={styles.muted} role="status">
                {t("moment.noLockWait")}
              </p>
            )}
          </section>

          {data.log_events?.length > 0 && (
            <section className={styles.section} aria-labelledby="tm-log">
              <h3 id="tm-log" className={styles.sectionTitle}>
                {t("log.momentTitle")}
              </h3>
              <ul className={styles.list}>
                {data.log_events.map((event) => (
                  <LogEventView key={event.id} event={event} />
                ))}
              </ul>
            </section>
          )}

          <section className={styles.section} aria-labelledby="tm-queries">
            <h3 id="tm-queries" className={styles.sectionTitle}>
              {t("moment.topQueries")}
            </h3>
            {data.top_queries.length === 0 ? (
              <p className={styles.muted}>{t("moment.noQueryInterval")}</p>
            ) : (
              <div className={tableStyles.wrap}>
                <table className={tableStyles.table}>
                  <caption className="sr-only">
                    {t("moment.queriesCaption", { time: formatDateTime(data.query_interval_end) })}
                  </caption>
                  <thead>
                    <tr>
                      <th scope="col" className={tableStyles.th}>{t("moment.colQuery")}</th>
                      <th scope="col" className={`${tableStyles.th} ${tableStyles.numeric}`}>{t("moment.colCalls")}</th>
                      <th scope="col" className={`${tableStyles.th} ${tableStyles.numeric}`}>{t("moment.colMean")}</th>
                      <th scope="col" className={`${tableStyles.th} ${tableStyles.numeric}`}>{t("moment.colDbTime")}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.top_queries.map((q) => (
                      <tr key={q.queryid} className={tableStyles.row}>
                        <td className={`${tableStyles.td} ${tableStyles.mono} ${styles.queryCell}`}>
                          <Link to={screenPath("query-history", targetId, null, { q: q.queryid, focus: q.queryid })}>
                            {q.query}
                          </Link>
                        </td>
                        <td className={`${tableStyles.td} ${tableStyles.numeric}`}>{q.calls.toLocaleString()}</td>
                        <td className={`${tableStyles.td} ${tableStyles.numeric}`}>{formatMs(q.mean_exec_ms)}</td>
                        <td className={`${tableStyles.td} ${tableStyles.numeric}`}>{formatMs(q.db_time_ms)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>

          <section className={styles.section} aria-labelledby="tm-nearby">
            <h3 id="tm-nearby" className={styles.sectionTitle}>
              {t("moment.nearby")}
            </h3>
            {data.nearby.length === 0 ? (
              <p className={styles.muted}>{t("moment.noneRecorded")}</p>
            ) : (
              <ul className={styles.list}>
                {data.nearby.map((m, index) => {
                  const text = markerText(m, t, formatDateTime);
                  return (
                    <li key={`${m.kind}-${m.at}-${index}`} className={styles.listItem}>
                      <Badge tone="neutral">{MARKER_KINDS[m.kind] ? t(MARKER_KINDS[m.kind].labelKey) : m.kind}</Badge>
                      <span>
                        {formatDateTime(m.at)} — {text.title}
                        {text.detail && <span className={styles.muted}> · {text.detail}</span>}
                      </span>
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          <section className={styles.section} aria-labelledby="tm-findings">
            <h3 id="tm-findings" className={styles.sectionTitle}>
              {t("moment.openFindings")}
            </h3>
            {data.open_findings.length === 0 ? (
              <p className={styles.muted}>{t("moment.noOpenFindings")}</p>
            ) : (
              <ul className={styles.list}>
                {data.open_findings.map((f) => (
                  <li key={f.id} className={styles.listItem}>
                    <SeverityBadge severity={f.severity} />
                    <span>
                      {f.title}{" "}
                      <span className={styles.muted}>· {t("moment.since", { time: formatDateTime(f.since) })}</span>
                    </span>
                  </li>
                ))}
              </ul>
            )}
          </section>
        </>
      )}
    </Card>
  );
}

// Incident Time Machine: one correlated timeline per database — metrics,
// lock incidents, plan changes, findings and server events — and, for any
// moment, who blocked whom, what ran and what had just changed.
export default function TimeMachineScreen({ targetId }) {
  const { t } = useTranslation("timeMachine");
  const formatDateTime = useFormatDateTime();
  const rangeOptions = RANGE_OPTIONS.map((o) => ({ value: o.value, label: t(o.labelKey) }));
  const { hours, until, at, update } = useTimeParams();
  const [playing, setPlaying] = useState(false);
  const [explainOpen, setExplainOpen] = useState(false);
  const [explainJobId, setExplainJobId] = useState(null);
  const [showAllMarkers, setShowAllMarkers] = useState(false);
  const [showAllLog, setShowAllLog] = useState(false);
  const [uploadOpen, setUploadOpen] = useState(false);
  // AI runs and log uploads need the dba role (Sprint 16).
  const canRun = useCan("dba");
  const isDemo = useIsDemoTarget(targetId);
  const untilIso = until ? until.toISOString() : null;

  const timeline = useQuery({
    queryKey: targetKey(targetId, "timeline", hours, untilIso ?? "now"),
    queryFn: ({ signal }) => api.getTimeline(targetId, hours, untilIso, { signal }),
    placeholderData: keepPreviousData,
    refetchInterval: until ? false : LIVE_REFRESH_MS,
  });

  const atIso = at ? at.toISOString() : null;
  const moment = useQuery({
    queryKey: targetKey(targetId, "timeline-moment", atIso),
    queryFn: ({ signal }) => api.getTimelineMoment(targetId, atIso, { signal }),
    enabled: Boolean(atIso),
    placeholderData: keepPreviousData,
  });

  // "Explain" is a background job on the server (an AI can take minutes):
  // start it, then poll until it's no longer pending.
  const startExplain = useMutation({
    mutationFn: ({ start, end }) => api.explainTimeline(targetId, start, end),
    onSuccess: (job) => setExplainJobId(job.job_id),
  });
  const explainJob = useQuery({
    queryKey: targetKey(targetId, "timeline-explain", explainJobId),
    queryFn: ({ signal }) => api.getTimelineExplanation(targetId, explainJobId, { signal }),
    enabled: Boolean(explainJobId),
    refetchInterval: (query) => (query.state.data?.status === "pending" ? 2000 : false),
  });
  const job = explainJob.data;
  const explainPending = startExplain.isPending || (explainJobId != null && (!job || job.status === "pending"));
  const explainError =
    startExplain.error ?? explainJob.error ?? (job?.status === "error" ? new Error(job.error) : null);

  // Replay: step through snapshots, one every REPLAY_STEP_MS, until the
  // next one is further than the incident gap away (another incident).
  const nextSnapshot = moment.data?.next_snapshot_at;
  const currentSnapshot = moment.data?.lock_tree?.collected_at ?? null;
  useEffect(() => {
    if (!playing || moment.isFetching) return undefined;
    const nextMs = nextSnapshot ? new Date(nextSnapshot).getTime() : null;
    const currentMs = currentSnapshot ? new Date(currentSnapshot).getTime() : (at?.getTime() ?? null);
    const timer = setTimeout(() => {
      const ended = nextMs == null || currentMs == null || nextMs <= currentMs || nextMs - currentMs > REPLAY_GAP_MS;
      if (ended) setPlaying(false);
      else update({ at: new Date(nextMs) });
    }, REPLAY_STEP_MS);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `update` is recreated every render but functional; the step only depends on these values
  }, [playing, nextSnapshot, currentSnapshot, moment.isFetching]);

  const replay = {
    playing,
    toggle: () => setPlaying((p) => !p),
    goTo: (iso) => {
      setPlaying(false);
      update({ at: new Date(iso) });
    },
  };

  const startReplay = (incident) => {
    update({ at: new Date(incident.start) });
    setPlaying(true);
  };

  const explainWindow = (start, end) => {
    setExplainOpen(true);
    setExplainJobId(null);
    startExplain.mutate({ start: new Date(start).toISOString(), end: new Date(end).toISOString() });
  };

  const pan = (direction) => {
    const end = (until ?? new Date()).getTime() + direction * (hours * 3_600_000) / 2;
    update({ until: end >= Date.now() ? null : new Date(end) });
  };

  // After an upload: move the window so the file's events are in view —
  // the smallest range that holds them, ending just after the last one.
  const showSpan = (firstIso, lastIso) => {
    const first = new Date(firstIso).getTime();
    const last = new Date(lastIso).getTime();
    const needed = (last - first) / 3_600_000;
    const range = RANGE_OPTIONS.find((o) => o.value >= needed * 1.1) ?? RANGE_OPTIONS.at(-1);
    const end = Math.min(last + (range.value * 3_600_000) / 10, Date.now());
    update({
      hours: range.value === DEFAULT_HOURS ? null : range.value,
      until: end >= Date.now() - 60_000 ? null : new Date(end),
      at: new Date(last),
    });
  };

  const data = timeline.data;
  const markers = data?.markers ?? [];
  const shownMarkers = showAllMarkers ? markers : markers.slice(0, MARKER_LIST_LIMIT);
  const logEvents = data?.log_events ?? [];
  const shownLog = showAllLog ? logEvents : logEvents.slice(0, MARKER_LIST_LIMIT);

  return (
    <div className={styles.screen}>
      <Card>
        <div className={styles.toolbar}>
          <SegmentedControl
            label={t("toolbar.windowLength")}
            options={rangeOptions}
            value={hours}
            onChange={(value) => update({ hours: value === DEFAULT_HOURS ? null : value })}
          />
          <div className={styles.pan} role="group" aria-label={t("toolbar.moveWindow")}>
            <button type="button" className="button-secondary button-sm" onClick={() => pan(-1)}>
              <ChevronLeft size={13} aria-hidden="true" />
              {t("toolbar.earlier")}
            </button>
            <button type="button" className="button-secondary button-sm" onClick={() => pan(1)} disabled={!until}>
              {t("toolbar.later")}
              <ChevronRight size={13} aria-hidden="true" />
            </button>
            <button type="button" className="button-secondary button-sm" onClick={() => update({ until: null })} disabled={!until}>
              {t("toolbar.now")}
            </button>
          </div>
          {data && (
            <span className={styles.muted}>
              {formatDateTime(data.start)} – {until ? formatDateTime(data.end) : t("toolbar.nowRefreshing")}
            </span>
          )}
          {canRun && data && hours <= 24 && (
            <button
              type="button"
              className="button-secondary button-sm"
              onClick={() => explainWindow(data.start, data.end)}
            >
              <Bot size={13} aria-hidden="true" />
              {t("toolbar.explainWindow")}
            </button>
          )}
          {canRun && (
            <button type="button" className="button-secondary button-sm" onClick={() => setUploadOpen(true)}>
              <Upload size={13} aria-hidden="true" />
              {t("upload.open")}
            </button>
          )}
        </div>

        {timeline.error && <Alert tone="critical">{timeline.error.message}</Alert>}
        {timeline.isPending && <Skeleton height={300} label={t("toolbar.loadingTimeline")} />}
        {data && (
          <>
            <TimelineChart
              start={data.start}
              end={data.end}
              series={data.series}
              incidents={data.incidents}
              markers={markers}
              outages={data.outages ?? []}
              logEvents={logEvents}
              at={at}
              onPick={(date) => {
                setPlaying(false);
                update({ at: date });
              }}
              label={t("toolbar.chartLabel")}
            />
            <div className={styles.legend} aria-hidden="true">
              <span className={styles.legendBand} /> {t("toolbar.lockIncident")}
              <span className={`${styles.legendBand} ${styles.legendBandCollector}`} /> {t("outages.legendCollector")}
              <span className={`${styles.legendBand} ${styles.legendBandUnreachable}`} />{" "}
              {t("outages.legendUnreachable")}
              {Object.entries(MARKER_KINDS).map(([kind, meta]) => (
                <span key={kind} className={styles.legendItem}>
                  <span className={`${styles.legendDot} ${styles[`dot_${kind}`]}`} />
                  {t(meta.labelKey)}
                </span>
              ))}
              {logEvents.length > 0 &&
                Object.entries(LOG_KINDS)
                  .filter(([kind]) => logEvents.some((e) => e.kind === kind))
                  .map(([kind, meta]) => (
                    <span key={kind} className={styles.legendItem}>
                      <span className={`${styles.legendDot} ${styles[`dot_log_${kind}`]}`} />
                      {t(meta.labelKey)}
                    </span>
                  ))}
            </div>
          </>
        )}
      </Card>

      <div className={styles.columns}>
        <div className={styles.side}>
          <Card title={t("incidents.title", { n: data?.incidents.length ?? 0 })}>
            {data && data.incidents.length === 0 && (
              <p className={styles.muted}>
                {t("incidents.none")}
                {isDemo && (
                  <>
                    {" "}
                    <Trans t={t} i18nKey="incidents.demoHint" components={{ code: <code /> }} />
                  </>
                )}
              </p>
            )}
            <ul className={styles.list}>
              {[...(data?.incidents ?? [])].reverse().map((incident) => {
                const durationMs = new Date(incident.end) - new Date(incident.start);
                return (
                  <li key={incident.start} className={styles.incident}>
                    <span className={styles.incidentTitle}>{formatDateTime(incident.start)}</span>
                    <span className={styles.muted}>
                      ~{formatDuration(durationMs + 15_000, t)} · {t("incidents.upToBlocked", { n: incident.max_blocked })}
                      {incident.max_wait_seconds != null &&
                        ` · ${t("longestWait", { seconds: incident.max_wait_seconds })}`}{" "}
                      · {t("incidents.snapshots", { count: incident.snapshots })}
                    </span>
                    {incident.root_blocker && <RootBlocker root={incident.root_blocker} t={t} />}
                    <span className={styles.incidentActions}>
                      <button type="button" className="button-secondary button-sm" onClick={() => startReplay(incident)}>
                        <Play size={13} aria-hidden="true" />
                        {t("incidents.replay")}
                      </button>
                      <button
                        type="button"
                        className="button-secondary button-sm"
                        onClick={() =>
                          explainWindow(
                            new Date(incident.start).getTime() - EXPLAIN_MARGIN_MS,
                            new Date(incident.end).getTime() + EXPLAIN_MARGIN_MS
                          )
                        }
                      >
                        <Bot size={13} aria-hidden="true" />
                        {t("incidents.explain")}
                      </button>
                    </span>
                  </li>
                );
              })}
            </ul>
          </Card>

          <Card title={t("events.title", { n: markers.length })}>
            {data && markers.length === 0 && <p className={styles.muted}>{t("events.none")}</p>}
            <ul className={styles.list}>
              {shownMarkers.map((m, index) => {
                const text = markerText(m, t, formatDateTime);
                return (
                  <li key={`${m.kind}-${m.at}-${index}`}>
                    <button
                      type="button"
                      className={styles.markerButton}
                      onClick={() => {
                        setPlaying(false);
                        update({ at: new Date(m.at) });
                      }}
                    >
                      <span className={`${styles.legendDot} ${styles[`dot_${m.kind}`]}`} aria-hidden="true" />
                      <span className={styles.markerText}>
                        <span className={styles.markerTime}>{formatDateTime(m.at)}</span> {text.title}
                        {text.detail && <span className={styles.muted}> · {text.detail}</span>}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
            {markers.length > MARKER_LIST_LIMIT && (
              <button type="button" className="button-link" onClick={() => setShowAllMarkers((v) => !v)}>
                {showAllMarkers ? t("events.showFewer") : t("events.showAll", { n: markers.length })}
              </button>
            )}
          </Card>

          <Card title={t("log.title", { n: logEvents.length })}>
            {data && logEvents.length === 0 && (
              <p className={styles.muted}>
                <Trans t={t} i18nKey="log.none" components={{ b: <b /> }} />
              </p>
            )}
            {data?.log_events_truncated && <p className={styles.muted}>{t("log.truncated")}</p>}
            <ul className={styles.list}>
              {shownLog.map((event) => (
                <li key={event.id}>
                  <button
                    type="button"
                    className={styles.markerButton}
                    onClick={() => {
                      setPlaying(false);
                      update({ at: new Date(event.at) });
                    }}
                  >
                    <span className={`${styles.legendDot} ${styles[`dot_log_${event.kind}`]}`} aria-hidden="true" />
                    <span className={styles.markerText}>
                      <span className={styles.markerTime}>{formatDateTime(event.at)}</span> {event.summary}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
            {logEvents.length > MARKER_LIST_LIMIT && (
              <button type="button" className="button-link" onClick={() => setShowAllLog((v) => !v)}>
                {showAllLog ? t("events.showFewer") : t("events.showAll", { n: logEvents.length })}
              </button>
            )}
          </Card>
        </div>

        <MomentPanel targetId={targetId} at={at} moment={moment} replay={replay} />
      </div>

      {canRun && <AssistantPanel targetId={targetId} onShowWindow={showSpan} />}

      <UploadLogDialog
        targetId={targetId}
        open={uploadOpen}
        onClose={() => setUploadOpen(false)}
        onShow={showSpan}
      />

      <ExplainDialog
        open={explainOpen}
        onClose={() => setExplainOpen(false)}
        result={job?.status === "done" ? job : null}
        error={explainError}
        pending={explainPending && !explainError}
      />
    </div>
  );
}
