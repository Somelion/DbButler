import i18n from "./i18n";
import { useId, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { Circle, CornerDownRight } from "lucide-react";
import { api } from "./api";
import { useReadOnly } from "./queries";
import { targetKey } from "./queryClient";
import { Alert, Badge, Card, EmptyState, SegmentedControl, Skeleton, Stat, useConfirm } from "./components";
import CollapsibleGroup from "./CollapsibleGroup";
import { useMode } from "./ModeContext";
import tone from "./components/tone.module.css";
import styles from "./Activity.module.css";

const POLL_INTERVAL_MS = 5000;

// State filter (Sprint 10). A pool of idle JDBC connections used to bury
// the few sessions that matter, so idle ones are hidden by default.
// "other" covers fastpath calls, disabled tracking and background workers
// (state is NULL for those).
const STATE_FILTERS = ["active", "idle in transaction", "idle", "other"];
const DEFAULT_STATES = new Set(["active", "idle in transaction", "other"]);

const stateGroup = (state) => {
  if (state === "active") return "active";
  if (state === "idle in transaction" || state === "idle in transaction (aborted)") return "idle in transaction";
  if (state === "idle") return "idle";
  return "other";
};

// Group headers: "app · 12 sessions (2 active)".
const GROUP_BY = ["none", "application", "user"];

export default function Activity({ targetId }) {
  const { t } = useTranslation("activity");
  const queryClient = useQueryClient();
  const confirm = useConfirm();
  const readOnly = useReadOnly(targetId);
  // Simple: a summary of the sessions (counts, blocked, longest running).
  // Advanced: the session list itself, with pids, queries, lock chains and
  // the Cancel/Terminate buttons.
  const advanced = useMode() === "advanced";
  const activityKey = targetKey(targetId, "activity");
  const [states, setStates] = useState(DEFAULT_STATES);
  const [groupBy, setGroupBy] = useState("none");

  const { data, error, isPending } = useQuery({
    queryKey: activityKey,
    queryFn: ({ signal }) => api.getActivity(targetId, { signal }),
    refetchInterval: POLL_INTERVAL_MS,
  });
  const sessions = data?.sessions ?? [];

  const counts = Object.fromEntries(STATE_FILTERS.map((s) => [s, 0]));
  for (const session of sessions) counts[stateGroup(session.state)] += 1;
  // A session in a lock chain always shows, whatever the filter.
  const visible = sessions.filter(
    (s) => states.has(stateGroup(s.state)) || s.blocked_by_pids.length > 0 || s.blocking_pids.length > 0
  );

  const toggleState = (state) =>
    setStates((prev) => {
      const next = new Set(prev);
      if (next.has(state)) next.delete(state);
      else next.add(state);
      return next;
    });

  const actionMutation = useMutation({
    mutationFn: ({ pid, action }) =>
      action === "terminate" ? api.terminateSession(targetId, pid) : api.cancelQuery(targetId, pid),
    onSettled: () => queryClient.invalidateQueries({ queryKey: activityKey }),
  });
  const busyPid = actionMutation.isPending ? actionMutation.variables.pid : null;

  const handleAction = async (session, action) => {
    const { pid } = session;
    const terminate = action === "terminate";
    const confirmed = await confirm(
      terminate
        ? {
            title: t("confirmTerminate.title", { pid }),
            message: <TerminateDetails session={session} />,
            confirmLabel: t("confirmTerminate.confirm"),
            tone: "danger",
          }
        : {
            title: t("confirmCancel.title", { pid }),
            message: t("confirmCancel.message"),
            confirmLabel: t("confirmCancel.confirm"),
            cancelLabel: t("confirmCancel.keep"),
          }
    );
    if (!confirmed) return;
    actionMutation.mutate({ pid, action });
  };

  const renderRows = (list) => (
    <ul className={styles.sessionList}>
      {list.map((session) => (
        <SessionRow
          key={session.pid}
          session={session}
          busy={busyPid === session.pid}
          onAction={readOnly ? undefined : handleAction}
        />
      ))}
    </ul>
  );

  if (!advanced) {
    return (
      <Card
        actions={!isPending && <span className={styles.meta}>{t("sessions", { count: sessions.length })}</span>}
      >
        {error && (
          <Alert tone="critical" compact>
            {error.message}
          </Alert>
        )}
        {isPending && <Skeleton lines={2} label={t("loading")} />}
        {data && sessions.length === 0 && <EmptyState title={t("empty")} />}
        {sessions.length > 0 && <ActivitySummary sessions={sessions} counts={counts} />}
        <ApplicationBreakdown sessions={sessions} />
        {sessions.length > 0 && <p className={styles.meta}>{t("simple.advancedHint")}</p>}
      </Card>
    );
  }

  return (
    <Card
      actions={
        !isPending && (
          <span className={styles.meta}>
            {visible.length === sessions.length
              ? t("sessions", { count: sessions.length })
              : t("sessionsShown", { shown: visible.length, count: sessions.length })}
          </span>
        )
      }
    >
      {error && (
        <Alert tone="critical" compact>
          {error.message}
        </Alert>
      )}
      {actionMutation.error && (
        <Alert tone="critical" compact>
          {actionMutation.error.message}
        </Alert>
      )}
      {isPending && <Skeleton lines={4} label={t("loading")} />}
      {data && sessions.length === 0 && <EmptyState title={t("empty")} />}
      {sessions.length > 0 && (
        <div className={styles.toolbar}>
          <div className={styles.stateFilters} role="group" aria-label={t("filter.label")}>
            {STATE_FILTERS.map((state) => (
              <button
                key={state}
                type="button"
                className={`${styles.stateChip} ${states.has(state) ? styles.stateChipOn : ""}`}
                aria-pressed={states.has(state)}
                onClick={() => toggleState(state)}
              >
                {t(`filter.${STATE_KEYS[state]}`)} <span className={styles.chipCount}>{counts[state]}</span>
              </button>
            ))}
          </div>
          <SegmentedControl
            label={t("groupBy.label")}
            size="sm"
            options={GROUP_BY.map((value) => ({ value, label: t(`groupBy.${value}`) }))}
            value={groupBy}
            onChange={setGroupBy}
          />
        </div>
      )}
      <ApplicationBreakdown sessions={sessions} />
      <LockChains sessions={sessions} />
      {sessions.length > 0 && visible.length === 0 && (
        <p className={styles.meta}>{t("filter.allHidden", { count: sessions.length })}</p>
      )}
      {visible.length > 0 &&
        (groupBy === "none" ? (
          renderRows(visible)
        ) : (
          <div className={styles.groups}>
            {groupSessions(visible, groupBy, t).map(([name, list]) => (
              <CollapsibleGroup
                key={name}
                label={t("groupBy.header", {
                  name,
                  active: list.filter((s) => s.state === "active").length,
                })}
                count={list.length}
                defaultExpanded={list.some((s) => s.state === "active" || s.blocked_by_pids.length > 0)}
              >
                {renderRows(list)}
              </CollapsibleGroup>
            ))}
          </div>
        ))}
    </Card>
  );
}

// i18n keys can't hold spaces comfortably.
const STATE_KEYS = {
  active: "active",
  "idle in transaction": "idleInTransaction",
  idle: "idle",
  other: "other",
};

// Biggest group first.
function groupSessions(sessions, groupBy, t) {
  const groups = new Map();
  for (const session of sessions) {
    const raw = groupBy === "application" ? session.application_name : session.usename;
    const name = raw || t("unsetApplication");
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(session);
  }
  return [...groups.entries()].sort((a, b) => b[1].length - a[1].length || a[0].localeCompare(b[0]));
}

// Everything worth seeing before killing a connection: whose it is, what it
// runs and how long it has been at it (Sprint 10).
function TerminateDetails({ session }) {
  const { t } = useTranslation("activity");
  return (
    <div className={styles.confirmBody}>
      <p>{t("confirmTerminate.message")}</p>
      <dl className={styles.confirmFacts}>
        <dt>{t("confirmTerminate.user")}</dt>
        <dd>{session.usename || "—"}</dd>
        <dt>{t("confirmTerminate.application")}</dt>
        <dd>{session.application_name || t("unsetApplication")}</dd>
        <dt>{t("confirmTerminate.state")}</dt>
        <dd>
          {session.state ?? t("stateUnknown")} · {formatDuration(sessionDuration(session))}
        </dd>
      </dl>
      {session.query && <pre className={styles.confirmQuery}>{session.query}</pre>}
    </div>
  );
}

// An active session's age is its query's; an idle one's is how long it has
// sat in that state (query_start is the *last* query, long finished).
const sessionDuration = (session) =>
  session.state === "active" ? session.query_duration_seconds : session.state_duration_seconds;

// Simple mode's view of the sessions: how many in each state, how many are
// blocked, and the longest running query and idle transaction, the two
// that usually turn into trouble.
function ActivitySummary({ sessions, counts }) {
  const { t } = useTranslation("activity");
  const blocked = sessions.filter((s) => s.blocked_by_pids.length > 0).length;
  const longest = (list, pick) => {
    const values = list.map(pick).filter((v) => v != null);
    return values.length ? Math.max(...values) : null;
  };
  const longestQuery = longest(
    sessions.filter((s) => s.state === "active"),
    (s) => s.query_duration_seconds
  );
  const longestIdleTx = longest(
    sessions.filter((s) => stateGroup(s.state) === "idle in transaction"),
    (s) => s.state_duration_seconds
  );

  return (
    <>
      {blocked > 0 && (
        <Alert tone="critical" compact>
          {t("simple.blocked", { count: blocked })}
        </Alert>
      )}
      <div className={styles.summary}>
        <Stat label={t("filter.active")} value={counts.active} />
        <Stat label={t("filter.idleInTransaction")} value={counts["idle in transaction"]} />
        <Stat label={t("filter.idle")} value={counts.idle} />
        <Stat label={t("simple.blockedLabel")} value={blocked} tone={blocked > 0 ? "critical" : undefined} />
        <Stat label={t("simple.longestQuery")} value={formatDuration(longestQuery)} />
        <Stat label={t("simple.longestIdleTx")} value={formatDuration(longestIdleTx)} />
      </div>
    </>
  );
}

// A quick "which app is actually connected here" summary — pure
// client-side aggregation of sessions the screen already fetched, no
// separate backend query. Only worth showing once there's more than one
// distinct application to break down; a single-app target gets no value
// from a one-item bar.
function ApplicationBreakdown({ sessions }) {
  const { t } = useTranslation("activity");
  const counts = new Map();
  for (const session of sessions) {
    const name = session.application_name || t("unsetApplication");
    counts.set(name, (counts.get(name) || 0) + 1);
  }
  const entries = [...counts.entries()].sort((a, b) => b[1] - a[1]);
  if (entries.length < 2) return null;

  return (
    <ul className={styles.breakdown} aria-label={t("byApplication")}>
      {entries.map(([name, count]) => (
        <li key={name}>
          <Badge tone="neutral">
            {name} · {count}
          </Badge>
        </li>
      ))}
    </ul>
  );
}

function formatDuration(seconds) {
  if (seconds == null) return "—";
  if (seconds < 60) return i18n.t("common:time.durationSeconds", { s: seconds });
  return i18n.t("common:time.durationMinutes", { m: Math.floor(seconds / 60), s: seconds % 60 });
}

// Renders each independent blocking chain root-first, with everyone that
// root (transitively) blocks nested underneath. blocked_by_pids from
// pg_blocking_pids() is already the full transitive ancestor set, not just
// the immediate blocker, so its length is a decent proxy for chain depth in
// the typical linear-chain or single-root-star shapes blocking actually
// takes in practice — good enough for a visual grouping without a second,
// heavier pg_locks self-join to derive exact direct-parent edges.
function LockChains({ sessions }) {
  const { t } = useTranslation("activity");
  const headingId = useId();
  const roots = sessions.filter((s) => s.blocked_by_pids.length === 0 && s.blocking_pids.length > 0);
  const blocked = sessions
    .filter((s) => s.blocked_by_pids.length > 0)
    .sort((a, b) => a.blocked_by_pids.length - b.blocked_by_pids.length || a.pid - b.pid);

  if (roots.length === 0 && blocked.length === 0) return null;

  return (
    <section className={`${styles.lockChains} ${tone.critical}`} aria-labelledby={headingId}>
      <h3 id={headingId} className={styles.lockChainsTitle}>
        {t("lockChains", { count: roots.length })}
      </h3>
      <ul className={styles.lockChainList}>
        {roots.map((root) => (
          <LockChainLine key={root.pid} session={root} depth={0} />
        ))}
        {blocked.map((session) => (
          <LockChainLine key={session.pid} session={session} depth={session.blocked_by_pids.length} />
        ))}
      </ul>
    </section>
  );
}

// Indented by depth (an inline custom property, since it's data-driven);
// the icon is decorative, so the role and depth are spelled out for screen
// readers instead.
function LockChainLine({ session, depth }) {
  const { t } = useTranslation("activity");
  return (
    <li className={styles.lockChainLine} style={{ "--depth": depth }}>
      {depth > 0 ? (
        <CornerDownRight size={12} className={styles.lockChainIcon} aria-hidden="true" />
      ) : (
        <Circle size={8} className={`${styles.lockChainIcon} ${styles.rootIcon}`} aria-hidden="true" />
      )}
      <span className="sr-only">{depth > 0 ? t("blockedDepth", { depth }) : t("blockingRoot")}</span>
      <span className={styles.chainPid}>pid {session.pid}</span>
      <span className={styles.chainUser}>{session.usename}</span>
      {session.waiting_lock && (
        <span className={styles.chainWaiting}>{t("waitingOn", { lock: session.waiting_lock })}</span>
      )}
      {depth > 0 && (
        <span className={styles.chainBlockedBy}>
          {t("chainBlockedBy", {
            count: session.blocked_by_pids.length,
            pids: session.blocked_by_pids.join(", "),
          })}
        </span>
      )}
    </li>
  );
}

function SessionRow({ session, busy, onAction }) {
  const { t } = useTranslation("activity");
  const isBlocked = session.blocked_by_pids.length > 0;
  const isBlocking = session.blocking_pids.length > 0;
  // Tints the card; the "blocked by" / "blocking" text below carries the
  // same status in words.
  const toneClass = isBlocked ? tone.critical : isBlocking ? tone.attention : "";

  return (
    <li className={`${styles.session} ${toneClass}`}>
      <div className={styles.sessionHeader}>
        <div className={styles.sessionInfo}>
          <span className={styles.sessionPid}>pid {session.pid}</span>
          <span className={styles.sessionUser}>{session.usename}</span>
          <span className={styles.statePill}>{session.state ?? t("stateUnknown")}</span>
          {isBlocked && (
            <span className={styles.blockedBy}>
              {t("blockedBy", { count: session.blocked_by_pids.length, pids: session.blocked_by_pids.join(", ") })}
            </span>
          )}
          {isBlocking && (
            <span className={styles.blocking}>{t("blocking", { pids: session.blocking_pids.join(", ") })}</span>
          )}
        </div>
        <div className={styles.sessionActions}>
          <span className={styles.duration}>{formatDuration(sessionDuration(session))}</span>
          {onAction && (
            <>
              {/* Only an active session has a query to cancel (Sprint 10). */}
              {session.state === "active" && (
                <button
                  type="button"
                  className="button-secondary"
                  disabled={busy}
                  aria-label={t("cancelAria", { pid: session.pid })}
                  onClick={() => onAction(session, "cancel")}
                >
                  {t("cancel")}
                </button>
              )}
              <button
                type="button"
                className="button-danger"
                disabled={busy}
                aria-label={t("terminateAria", { pid: session.pid })}
                onClick={() => onAction(session, "terminate")}
              >
                {t("terminate")}
              </button>
            </>
          )}
        </div>
      </div>
      {session.application_name && <span className={styles.sessionApp}>{session.application_name}</span>}
      {session.query && (
        <span className={styles.query} title={session.query}>
          {session.query}
        </span>
      )}
    </li>
  );
}
