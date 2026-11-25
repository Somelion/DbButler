import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useMutation, useQuery } from "@tanstack/react-query";
import { MessageCircleQuestion } from "lucide-react";
import styles from "./AssistantPanel.module.css";
import { api } from "./api";
import { targetKey } from "./queryClient";
import { Alert, Badge, Card, Skeleton } from "./components";
import { formatDateTime } from "./format";

const POLL_MS = 2000;

const VERDICT_TONE = {
  recommended: "healthy",
  mixed: "attention",
  no_gain: "unknown",
  unused: "unknown",
  not_checked: "info",
  error: "critical",
};

// In-app assistant (Sprint 16): "why was it slow at 03:12?". Answers from
// the Time Machine's facts and the MCP tools' view of the database, through
// the configured AI provider (Gemini only ever gets masked facts). Indexes
// it suggests are costed with HypoPG before they're shown. dba and admin.
export default function AssistantPanel({ targetId, onShowWindow }) {
  const { t } = useTranslation("timeMachine");
  const [question, setQuestion] = useState("");
  const [jobId, setJobId] = useState(null);

  const ask = useMutation({
    mutationFn: (text) => api.askAssistant(targetId, text),
    onSuccess: (job) => setJobId(job.job_id),
  });

  const job = useQuery({
    queryKey: targetKey(targetId, "assistant", jobId),
    queryFn: ({ signal }) => api.getAssistantAnswer(targetId, jobId, { signal }),
    enabled: Boolean(jobId),
    refetchInterval: (query) => (query.state.data?.status === "pending" ? POLL_MS : false),
  });

  const result = job.data;
  const pending = ask.isPending || result?.status === "pending";
  const error = ask.error?.message ?? job.error?.message ?? (result?.status === "error" ? result.error : null);

  const submit = (e) => {
    e.preventDefault();
    const text = question.trim();
    if (text.length < 3) return;
    setJobId(null);
    ask.mutate(text);
  };

  return (
    <Card title={t("assistant.title")} description={t("assistant.intro")}>
      <form className={styles.form} onSubmit={submit}>
        <input
          className={styles.input}
          value={question}
          maxLength={500}
          placeholder={t("assistant.placeholder")}
          aria-label={t("assistant.question")}
          onChange={(e) => setQuestion(e.target.value)}
        />
        <button type="submit" className="button-primary" disabled={pending || question.trim().length < 3}>
          <MessageCircleQuestion size={14} aria-hidden="true" />
          {pending ? t("assistant.thinking") : t("assistant.ask")}
        </button>
      </form>

      {pending && <Skeleton lines={3} label={t("assistant.thinking")} />}
      {error && <Alert tone="critical">{error}</Alert>}

      {result?.status === "done" && (
        <div className={styles.result}>
          <div className={styles.meta}>
            <span>
              {t("assistant.window", {
                start: formatDateTime(result.window_start),
                end: formatDateTime(result.window_end),
              })}
            </span>
            {result.masked && <Badge tone="info">{t("assistant.masked")}</Badge>}
            {onShowWindow && (
              <button
                type="button"
                className="button-link"
                onClick={() => onShowWindow(result.window_start, result.window_end)}
              >
                {t("assistant.showWindow")}
              </button>
            )}
          </div>
          <div className={styles.answer}>{result.answer}</div>

          {result.index_checks?.length > 0 && (
            <div className={styles.checks}>
              <h4 className={styles.checksTitle}>{t("assistant.indexChecks")}</h4>
              <ul className={styles.checkList}>
                {result.index_checks.map((check) => (
                  <li key={check.ddl} className={styles.check}>
                    <Badge tone={VERDICT_TONE[check.verdict] ?? "unknown"}>
                      {t(`assistant.verdict.${check.verdict}`, { defaultValue: check.verdict })}
                    </Badge>
                    <code className={styles.ddl}>{check.ddl}</code>
                    {check.weighted_improvement_pct != null && check.verdict !== "not_checked" && (
                      <span className={styles.muted}>
                        {t("assistant.costChange", { pct: Math.round(check.weighted_improvement_pct) })}
                      </span>
                    )}
                    {check.message && <span className={styles.muted}>{check.message}</span>}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {result.facts && (
            <details className={styles.facts}>
              <summary>{t("assistant.factsSent")}</summary>
              <pre>{result.facts}</pre>
            </details>
          )}
        </div>
      )}
    </Card>
  );
}
