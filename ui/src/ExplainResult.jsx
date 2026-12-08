import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Workflow } from "lucide-react";
import { formatMs } from "./format";
import FindingCard from "./FindingCard";
import { Dialog, PlanViewerFrame } from "./components";
import styles from "./ExplainView.module.css";

// One EXPLAIN ANALYZE result: execution time, the plan's findings, the
// visual plan viewer and the raw plan. Shown under the EXPLAIN form and in
// EXPLAIN History. result: { plan_text, execution_time_ms, findings }.
export default function ExplainResult({ result, query }) {
  const { t } = useTranslation("queries");
  const [viewerOpen, setViewerOpen] = useState(false);
  const findings = result.findings ?? [];
  return (
    <div className={styles.result}>
      <p className={styles.meta}>
        {t("explain.executionTime", {
          time: result.execution_time_ms != null ? formatMs(result.execution_time_ms) : "—",
        })}
      </p>

      {findings.length === 0 ? (
        <p className={styles.empty}>{t("explain.noFindings")}</p>
      ) : (
        <div className={styles.findings}>
          {findings.map((finding) => (
            <FindingCard key={finding.id} finding={finding} />
          ))}
        </div>
      )}

      <div className={styles.actions}>
        <button type="button" className="button-secondary button-sm" onClick={() => setViewerOpen(true)}>
          <Workflow size={13} aria-hidden="true" />
          {t("explain.openViewer")}
        </button>
      </div>

      <details>
        <summary className={styles.rawSummary}>{t("explain.rawPlan")}</summary>
        <pre className={styles.rawPlan}>{result.plan_text}</pre>
      </details>

      <Dialog
        open={viewerOpen}
        onClose={() => setViewerOpen(false)}
        size="xl"
        title={t("explain.viewerTitle")}
        description={t("explain.viewerDescription")}
      >
        <PlanViewerFrame plan={result.plan_text} query={query ?? ""} />
      </Dialog>
    </div>
  );
}
