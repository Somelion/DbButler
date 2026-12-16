import { useId, useState } from "react";
import { Link, useParams } from "react-router";
import { useTranslation } from "react-i18next";
import { useMode } from "./ModeContext";
import { screenPath } from "./routes";
import { colorForColumn } from "./columnColor";
import { formatBytes, formatDateTime, formatRelativeTime } from "./format";
import { Alert, Badge, CopyButton, SeverityBadge, useConfirm, useToast } from "./components";
import tableStyles from "./components/Table.module.css";
import IndexCoverageAnalysisPanel from "./IndexCoverageAnalysisPanel";
import FindingStateDialog from "./FindingStateDialog";
import { useCan } from "./CurrentUser";
import { findingMarkdown, isSnoozed, priorityReason } from "./findingLifecycle";
import styles from "./FindingCard.module.css";

// Covering-index column verdicts: a tone plus a text label, so the verdict
// never rests on the chip colour alone. label is a translation key,
// translated at render.
const COVERING_VERDICT = {
  key: { label: "coveringVerdict.key", tone: "healthy" },
  include_candidate: { label: "coveringVerdict.include_candidate", tone: "attention" },
  unused_in_sample: { label: "coveringVerdict.unused_in_sample", tone: "unknown" },
  no_data: { label: "coveringVerdict.no_data", tone: "unknown" },
};

// Column-name pill; its colour pair comes from columnColor.js (token values)
// through inline custom properties.
function ColumnChip({ column, className }) {
  const c = colorForColumn(column);
  return (
    <span
      className={[styles.columnChip, className].filter(Boolean).join(" ")}
      style={{ "--chip-bg": c.bg, "--chip-text": c.text }}
    >
      {column}
    </span>
  );
}

// `navigateTo` is a router path (e.g. from screenPath()) rendered as an
// "Open …" link labelled by `navigateLabel`. `actions` is any extra buttons
// a screen adds to the card's action row (Plan Regressions' "Compare plans").
// `lifecycleTargetId` turns on Sprint 11's "Track…" (snooze, acknowledge,
// owner, note) and "Copy as issue"; `state` is the finding's saved state.
export default function FindingCard({
  finding,
  actions,
  onArchive,
  onRestore,
  onApply,
  onPreview,
  onApplyAnalysis,
  navigateTo,
  navigateLabel,
  onVacuum,
  targetId,
  archivedAt,
  firstSeenAt,
  lifecycleTargetId,
  state,
  targetName,
}) {
  const { t } = useTranslation("findings");
  const { t: tp } = useTranslation("priorities");
  // Simple keeps what's wrong and what to do (severity, title, summary,
  // suggestion, the buttons); Advanced adds the evidence behind it: score,
  // matching queries, indexes, column analysis, the SQL and the raw detail.
  // Apply still shows its SQL in the confirmation in both.
  const advanced = useMode() === "advanced";
  const confirm = useConfirm();
  const toast = useToast();
  const titleId = useId();
  const [tracking, setTracking] = useState(false);
  const [applying, setApplying] = useState(false);
  const [applyError, setApplyError] = useState(null);
  const [vacuuming, setVacuuming] = useState(false);
  const [vacuumError, setVacuumError] = useState(null);
  // Every change and every finding decision needs the dba role (Sprint 16);
  // a viewer sees the finding and its suggested SQL, not the buttons.
  const canWrite = useCan("dba");
  const canApply = Boolean(canWrite && onApply && finding.recommended_ddl);
  const canVacuum = Boolean(canWrite && onVacuum && finding.schema_name && finding.table_name);
  // A finding that suggests an index can hand it to What-if Indexes, which
  // costs it against the tracked workload with HypoPG before anyone builds it.
  const routeTargetId = useParams().targetId;
  const candidate = finding.index_candidate;
  const whatIfTarget = targetId ?? routeTargetId;
  const whatIfPath =
    candidate && whatIfTarget
      ? screenPath("what-if", whatIfTarget, null, {
          table: `${candidate.schema_name}.${candidate.table_name}`,
          columns: candidate.columns.join(","),
        })
      : null;

  // DDL runs straight against the target, so it is confirmed first with the
  // exact statement shown. A DROP INDEX also shows what it saves, how long
  // the "unused" verdict is based on, and how to undo it (Sprint 9).
  const isDrop = /^\s*DROP\s+INDEX/i.test(finding.recommended_ddl ?? "");
  // A REINDEX gets its own button label and dialog title: it rebuilds the
  // index in place, there is nothing to undo.
  const isReindex = /^\s*REINDEX\s/i.test(finding.recommended_ddl ?? "");
  // Sprint 16, the safe-action pipeline: preview SQL -> confirm -> run ->
  // save rollback -> verify. The preview comes from the backend (the same
  // plan Apply runs), with the rollback it will save for each statement and
  // the check it makes afterwards.
  const handleApply = async () => {
    let preview = null;
    if (onPreview) {
      setApplying(true);
      setApplyError(null);
      try {
        preview = await onPreview();
      } catch (err) {
        setApplyError(err.message);
        setApplying(false);
        return;
      }
      setApplying(false);
    }
    const ok = await confirm({
      title: isDrop
        ? t("applyConfirm.dropTitle")
        : isReindex
          ? t("applyConfirm.reindexTitle")
          : t("applyConfirm.title"),
      message: (
        <div className={styles.confirmBody}>
          <p>{t("applyConfirm.message")}</p>
          {preview ? <PreviewSteps preview={preview} /> : <pre className={styles.code}>{finding.recommended_ddl}</pre>}
          {isDrop && <DropDetails context={finding.drop_context} />}
        </div>
      ),
      confirmLabel: t("applyConfirm.confirmLabel"),
      tone: "danger",
    });
    if (!ok) return;
    setApplying(true);
    setApplyError(null);
    try {
      const result = await onApply();
      // Ran, but the check afterwards didn't find the change in place.
      if (result && result.ok === false) {
        const failed = (result.steps ?? []).filter((s) => s.verified === false).map((s) => s.verify_message);
        setApplyError([result.message, ...failed].join(" "));
      } else if (result) {
        // What the check afterwards found (e.g. a rebuilt index's new size).
        const checked = (result.steps ?? []).map((s) => s.verify_message).filter(Boolean);
        toast(checked.join(" ") || result.message, { tone: "healthy", title: finding.title });
      }
    } catch (err) {
      setApplyError(err.message);
    } finally {
      setApplying(false);
    }
  };

  const handleVacuum = async () => {
    const ok = await confirm({
      title: t("vacuumConfirm.title"),
      message: t("vacuumConfirm.message", { name: `${finding.schema_name}.${finding.table_name}` }),
      confirmLabel: t("vacuumConfirm.confirmLabel"),
    });
    if (!ok) return;
    setVacuuming(true);
    setVacuumError(null);
    try {
      await onVacuum();
    } catch (err) {
      setVacuumError(err.message);
    } finally {
      setVacuuming(false);
    }
  };

  return (
    <article className={styles.card} aria-labelledby={titleId}>
      <div className={styles.header}>
        <div className={styles.meta}>
          <SeverityBadge severity={finding.severity} />
          <span className={styles.category}>{finding.category}</span>
          {firstSeenAt && (
            <span className={styles.firstSeen} title={t("firstSeenTitle")}>
              {t("openSince", { time: formatRelativeTime(firstSeenAt) })}
            </span>
          )}
          {advanced && finding.priority && (
            <span className={styles.priority} title={tp("scoreHelp")}>
              {tp("scoreShort", { score: Math.round(finding.priority.score) })}
              <span className={styles.priorityReason}> · {priorityReason(finding.priority, tp)}</span>
            </span>
          )}
        </div>
        <div className={styles.actions}>
          {canVacuum && (
            <button type="button" className="button-secondary button-sm" onClick={handleVacuum} disabled={vacuuming}>
              {vacuuming ? t("running") : t("runVacuum")}
            </button>
          )}
          {navigateTo && (
            <Link to={navigateTo} className={`button-secondary button-sm ${styles.linkButton}`}>
              {navigateLabel || t("open")}
            </Link>
          )}
          {advanced && whatIfPath && (
            <Link to={whatIfPath} className={`button-secondary button-sm ${styles.linkButton}`}>
              {t("costInWhatIf")}
            </Link>
          )}
          {actions}
          {canApply && (
            <button type="button" className="button-secondary button-sm" onClick={handleApply} disabled={applying}>
              {applying ? t("running") : isReindex ? t("runReindex") : t("common:actions.apply")}
            </button>
          )}
          {lifecycleTargetId && (
            <CopyButton
              text={findingMarkdown(finding, { targetName, state, firstSeenAt })}
              label={tp("copyIssue")}
            />
          )}
          {canWrite && lifecycleTargetId && (
            <button type="button" className="button-secondary button-sm" onClick={() => setTracking(true)}>
              {tp("track")}
            </button>
          )}
          {canWrite && onArchive && (
            <button type="button" className="button-secondary button-sm" onClick={onArchive}>
              {t("common:actions.archive")}
            </button>
          )}
          {canWrite && onRestore && (
            <button type="button" className="button-secondary button-sm" onClick={onRestore}>
              {t("common:actions.restore")}
            </button>
          )}
        </div>
      </div>

      <div className={styles.body}>
        <h3 id={titleId} className={styles.title}>
          {finding.title}
        </h3>
        <p className={styles.summary}>{finding.summary}</p>
        {state && <StateLine state={state} />}
        {vacuumError && (
          <Alert tone="critical" compact>
            {t("vacuumFailed", { error: vacuumError })}
          </Alert>
        )}
        {applyError && (
          <Alert tone="critical" compact>
            {t("applyFailed", { error: applyError })}
          </Alert>
        )}
      </div>

      {advanced && finding.occurrences && finding.occurrences.length > 0 && (
        <details>
          <summary className={styles.summaryToggle}>
            {t("matchingQueries", { count: finding.occurrences.length })}
          </summary>
          <ul className={styles.occurrences}>
            {finding.occurrences.map((occ, i) => (
              <li key={i} className={styles.occurrence}>
                <div title={occ.query} className={styles.occurrenceQuery}>
                  {occ.query}
                </div>
                <div className={styles.occurrenceMeta}>
                  {t("calledTimes", { count: occ.calls, calls: occ.calls.toLocaleString() })}
                  {occ.note ? ` · ${occ.note}` : ""}
                </div>
              </li>
            ))}
          </ul>
        </details>
      )}

      {advanced && finding.index_columns && finding.index_columns.length > 0 && (
        <details>
          <summary className={styles.summaryToggle}>
            {t("indexesOnTable", { count: finding.index_columns.length })}
          </summary>
          <div className={`${tableStyles.wrap} ${styles.detailsBody}`}>
            <table className={tableStyles.table}>
              <thead>
                <tr>
                  <th scope="col" className={`${tableStyles.th} ${styles.th}`}>
                    {t("indexTable.index")}
                  </th>
                  <th scope="col" className={`${tableStyles.th} ${styles.th}`}>
                    {t("indexTable.columns")}
                  </th>
                  <th scope="col" className={`${tableStyles.th} ${styles.th}`}>
                    {t("indexTable.method")}
                  </th>
                  <th scope="col" className={`${tableStyles.th} ${styles.th}`}>
                    {t("indexTable.size")}
                  </th>
                </tr>
              </thead>
              <tbody>
                {finding.index_columns.map((idx) => (
                  <tr key={idx.index_name}>
                    <td className={`${tableStyles.td} ${tableStyles.mono} ${styles.td}`}>
                      {idx.index_name}
                      {idx.is_unique && (
                        <Badge tone="healthy" className={styles.uniqueBadge}>
                          UNIQUE
                        </Badge>
                      )}
                    </td>
                    <td className={`${tableStyles.td} ${styles.td}`}>
                      <div className={styles.chipRow}>
                        {idx.columns.map((col) => (
                          <ColumnChip key={col} column={col} />
                        ))}
                      </div>
                    </td>
                    <td className={`${tableStyles.td} ${styles.td} ${styles.secondaryCell}`}>{idx.method}</td>
                    <td className={`${tableStyles.td} ${styles.td} ${styles.secondaryCell}`}>
                      {idx.index_bytes != null ? formatBytes(idx.index_bytes) : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </details>
      )}

      {advanced && finding.covering_analysis && (
        <div className={styles.section}>
          <h4 className={styles.sectionLabel}>
            {t("columnUsage", {
              count: finding.covering_analysis.matched_query_count,
              matched: finding.covering_analysis.matched_query_count.toLocaleString(),
            })}
          </h4>
          <ul className={styles.verdicts}>
            {finding.covering_analysis.columns.map((v) => {
              const verdict = COVERING_VERDICT[v.verdict] ?? COVERING_VERDICT.no_data;
              return (
                <li key={v.column}>
                  <Badge tone={verdict.tone} className={styles.verdict}>
                    <ColumnChip column={v.column} className={styles.verdictChip} />
                    {t(verdict.label)}
                  </Badge>
                </li>
              );
            })}
          </ul>
        </div>
      )}

      {finding.extensions && finding.extensions.length > 0 && (
        <ul className={styles.extensions}>
          {finding.extensions.map((ext) => (
            <li key={ext.name} className={styles.extension}>
              <span className={styles.extensionName}>{ext.name}</span>
              <span className={styles.extensionVersion}>{ext.version}</span>
            </li>
          ))}
        </ul>
      )}

      {advanced && canWrite && finding.id.startsWith("covering-index-") && targetId && onApplyAnalysis && (
        <IndexCoverageAnalysisPanel targetId={targetId} findingId={finding.id} onApplyAnalysis={onApplyAnalysis} />
      )}

      {advanced && (
        <details open>
          <summary className={styles.summaryToggle}>{t("technicalDetail")}</summary>
          <div className={`${styles.detailsBody} ${styles.technical}`}>
            <span className={styles.technicalText}>{finding.detail}</span>
          </div>
        </details>
      )}

      <p className={styles.suggested}>{t("suggested", { action: finding.suggested_action })}</p>

      {advanced && finding.recommended_ddl && <DdlBlock ddl={finding.recommended_ddl} applyAvailable={canApply} />}

      {archivedAt && (
        <p className={styles.archived}>{t("archivedAt", { time: formatDateTime(archivedAt) })}</p>
      )}

      {tracking && (
        <FindingStateDialog
          targetId={lifecycleTargetId}
          finding={finding}
          state={state}
          onClose={() => setTracking(false)}
        />
      )}
    </article>
  );
}

// The safe-action preview in the Apply confirmation: each statement, the
// rollback saved before it runs, and the check after it.
function PreviewSteps({ preview }) {
  const { t } = useTranslation("findings");
  return (
    <div className={styles.preview}>
      {preview.steps.map((step) => (
        <div key={step.statement} className={styles.previewStep}>
          <pre className={styles.code}>{step.statement}</pre>
          <p className={styles.previewLine}>
            <strong>{t("preview.rollback")}</strong>{" "}
            {step.rollback ? (
              <code>{step.rollback}</code>
            ) : step.kind === "reindex" ? (
              t("preview.noRollbackReindex")
            ) : (
              t("preview.noRollback")
            )}
          </p>
          <p className={styles.previewLine}>
            <strong>{t("preview.verify")}</strong> {step.verify}
          </p>
        </div>
      ))}
      {preview.notes.map((note) => (
        <p key={note} className={styles.previewLine}>
          {note}
        </p>
      ))}
    </div>
  );
}

// Snoozed until / acknowledged / owner / note, as one quiet line.
function StateLine({ state }) {
  const { t } = useTranslation("priorities");
  const parts = [];
  if (isSnoozed(state)) parts.push(t("state.snoozedUntil", { date: new Date(state.snoozed_until).toLocaleDateString() }));
  if (state.acknowledged_at) parts.push(t("state.acknowledgedOn", { date: new Date(state.acknowledged_at).toLocaleDateString() }));
  if (state.owner) parts.push(t("state.ownerIs", { owner: state.owner }));
  if (parts.length === 0 && !state.comment) return null;
  return (
    <div className={styles.stateLine}>
      {parts.length > 0 && <span>{parts.join(" · ")}</span>}
      {state.comment && <span className={styles.stateComment}>“{state.comment}”</span>}
    </div>
  );
}

// The DROP INDEX confirm dialog's facts. `context` (drop_context) is only on
// unused-index findings; duplicate/redundant drops get the undo note alone.
function DropDetails({ context }) {
  const { t } = useTranslation("findings");
  const unknown = t("applyConfirm.unknown");
  return (
    <>
      {context && (
        <dl className={styles.dropFacts}>
          <dt>{t("applyConfirm.indexSize")}</dt>
          <dd>{context.index_bytes != null ? formatBytes(context.index_bytes) : unknown}</dd>
          <dt>{t("applyConfirm.statsWindow")}</dt>
          <dd>
            {context.stats_age_days != null
              ? t(context.from_history ? "applyConfirm.statsWindowObserved" : "applyConfirm.statsWindowValue", {
                  days: Math.floor(context.stats_age_days),
                })
              : unknown}
          </dd>
          <dt>{t("applyConfirm.tableWrites")}</dt>
          <dd>
            {context.table_writes != null
              ? t("applyConfirm.tableWritesValue", { count: context.table_writes.toLocaleString() })
              : unknown}
          </dd>
        </dl>
      )}
      {context?.rollback_ddl && (
        <>
          <p>{t("applyConfirm.rollback")}</p>
          <pre className={styles.code}>{context.rollback_ddl}</pre>
        </>
      )}
      <p>{t("applyConfirm.rollbackSaved")}</p>
      <p>{t("applyConfirm.replicaNote")}</p>
    </>
  );
}

function DdlBlock({ ddl, applyAvailable }) {
  const { t } = useTranslation("findings");
  return (
    <div className={styles.section}>
      <div className={styles.ddlHeader}>
        <h4 className={styles.sectionLabel}>
          {applyAvailable ? t("ddl.applyAvailable") : t("ddl.manual")}
        </h4>
        <CopyButton text={ddl} />
      </div>
      <pre className={styles.code}>{ddl}</pre>
    </div>
  );
}
