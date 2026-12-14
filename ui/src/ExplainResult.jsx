import { useTranslation } from "react-i18next";
import FindingCard from "./FindingCard";
import PlanStats from "./PlanStats";
import styles from "./ExplainView.module.css";

// One EXPLAIN ANALYZE result: the plan's findings, its statistics (timings,
// buffers, where the time goes, the node tree) and the raw plan. Shown under
// the EXPLAIN form and in EXPLAIN History.
// result: { plan_text, execution_time_ms, findings }.
export default function ExplainResult({ result }) {
  const { t } = useTranslation("queries");
  const findings = result.findings ?? [];
  return (
    <div className={styles.result}>
      {findings.length === 0 ? (
        <p className={styles.empty}>{t("explain.noFindings")}</p>
      ) : (
        <div className={styles.findings}>
          {findings.map((finding) => (
            <FindingCard key={finding.id} finding={finding} />
          ))}
        </div>
      )}

      <PlanStats plan={result.plan_text} />

      <details>
        <summary className={styles.rawSummary}>{t("explain.rawPlan")}</summary>
        <pre className={styles.rawPlan}>{result.plan_text}</pre>
      </details>
    </div>
  );
}
