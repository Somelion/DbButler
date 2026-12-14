import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { useNavigate } from "react-router";
import { api } from "./api";
import ExplainResult from "./ExplainResult";
import QueryParamsForm from "./QueryParamsForm";
import { applyPlaceholderValues, extractPlaceholders } from "./queryParams";
import { EXPLAIN_RUN_POLL_MS, explainRunsQuery } from "./queries";
import { targetKey } from "./queryClient";
import { screenPath } from "./routes";
import { Alert, Card, Field, useToast } from "./components";
import styles from "./ExplainView.module.css";

// EXPLAIN ANALYZE runs in the background (EXPLAIN History): starting it
// says so in a toast; when it finishes, the app-wide watcher (App.jsx)
// shows a toast that links to the result, and — if this form is still on
// screen — the result appears under it and is scrolled into view.
export default function ExplainView({ targetId, seedQuery, onSeedConsumed }) {
  const { t } = useTranslation("queries");
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const toast = useToast();
  const [queryText, setQueryText] = useState("");
  const [paramValues, setParamValues] = useState({});
  // The run this form started last; its result is shown below.
  const [runId, setRunId] = useState(null);

  // A query handed over from the Query Intelligence table replaces whatever
  // is in the editor. Taken into local state while rendering (React's
  // "adjust state on prop change" pattern), then the parent is told it was
  // consumed so it can clear seedQuery — which lets the same query be
  // loaded again later.
  const [prevSeed, setPrevSeed] = useState(null);
  // A loaded query is brought into view: this card sits below the long
  // query list, so otherwise "Load into Explain" seems to do nothing.
  const [revealSeed, setRevealSeed] = useState(false);
  if (seedQuery !== prevSeed) {
    setPrevSeed(seedQuery);
    if (seedQuery) {
      setQueryText(seedQuery);
      setParamValues({});
      setRevealSeed(true);
    }
  }

  useEffect(() => {
    if (seedQuery) onSeedConsumed?.();
  }, [seedQuery, onSeedConsumed]);

  // After render (and after a closing dialog has handed focus back), scroll
  // the form to the top of the screen and focus the first placeholder to
  // fill in, or the query itself.
  const formRef = useRef(null);
  useEffect(() => {
    if (!revealSeed) return undefined;
    const frame = requestAnimationFrame(() => {
      const form = formRef.current;
      if (!form) return;
      form.scrollIntoView({ behavior: "smooth", block: "start" });
      const firstParam = form.querySelector("fieldset input");
      (firstParam ?? form.querySelector("textarea"))?.focus({ preventScroll: true });
      setRevealSeed(false);
    });
    return () => cancelAnimationFrame(frame);
  }, [revealSeed]);

  const placeholders = useMemo(() => extractPlaceholders(queryText), [queryText]);
  const allParamsFilled = placeholders.every((n) => (paramValues[n] ?? "").trim() !== "");

  const runsKey = explainRunsQuery(targetId).queryKey;
  const start = useMutation({
    mutationFn: (finalQuery) => api.startExplainRun(targetId, finalQuery),
    onSuccess: (run) => {
      setRunId(run.id);
      // Put the pending run in the shared list straight away, so the
      // app-wide watcher sees it pending — even if it finishes before the
      // next refetch — and starts polling.
      queryClient.setQueryData(runsKey, (prev) => ({ runs: [run, ...(prev?.runs ?? [])] }));
      queryClient.invalidateQueries({ queryKey: runsKey });
      toast(t("explain.started"), {
        tone: "info",
        action: {
          label: t("explain.openHistory"),
          onClick: () => navigate(screenPath("explain-history", targetId, null, { run: run.id })),
        },
      });
    },
  });

  // This form's own run, followed until it's done.
  const runQuery = useQuery({
    queryKey: targetKey(targetId, "explain-run", runId),
    queryFn: ({ signal }) => api.getExplainRun(targetId, runId, { signal }),
    enabled: runId != null,
    refetchInterval: (query) => (query.state.data?.status === "pending" ? EXPLAIN_RUN_POLL_MS : false),
  });
  const run = runQuery.data?.id === runId ? runQuery.data : null;
  const running =
    start.isPending || run?.status === "pending" || (runId != null && !run && !runQuery.error);
  const canRun = !running && queryText.trim() !== "" && allParamsFilled;

  // When the run finishes while this form is on screen, bring the result
  // into view.
  const resultRef = useRef(null);
  const finishedId = run && run.status !== "pending" ? run.id : null;
  useEffect(() => {
    if (!finishedId) return undefined;
    const frame = requestAnimationFrame(() =>
      resultRef.current?.scrollIntoView({ behavior: "smooth", block: "start" })
    );
    return () => cancelAnimationFrame(frame);
  }, [finishedId]);

  const handleSubmit = (event) => {
    event.preventDefault();
    if (!canRun) return;
    start.mutate(placeholders.length > 0 ? applyPlaceholderValues(queryText, paramValues) : queryText);
  };

  return (
    <Card title="EXPLAIN ANALYZE" description={t("explain.description")}>
      <form ref={formRef} className={styles.form} onSubmit={handleSubmit}>
        <Field label={t("explain.query")}>
          <textarea
            className={styles.queryInput}
            value={queryText}
            onChange={(e) => setQueryText(e.target.value)}
            rows={4}
            placeholder="SELECT ..."
          />
        </Field>

        <QueryParamsForm
          targetId={targetId}
          query={queryText}
          placeholders={placeholders}
          values={paramValues}
          onChange={(n, value) => setParamValues((prev) => ({ ...prev, [n]: value }))}
        />

        <div className={styles.actions}>
          <button type="submit" className="button-primary" disabled={!canRun}>
            {running ? t("explain.running") : t("explain.run")}
          </button>
          {running && <span className={styles.meta}>{t("explain.runningNote")}</span>}
        </div>
      </form>

      {start.error && <Alert tone="critical">{start.error.message}</Alert>}
      {runQuery.error && <Alert tone="critical">{runQuery.error.message}</Alert>}

      <div ref={resultRef} className={styles.resultAnchor}>
        {run?.status === "error" && <Alert tone="critical">{run.error}</Alert>}
        {run?.status === "cancelled" && <Alert tone="info">{run.error}</Alert>}
        {run?.status === "done" && <ExplainResult result={run} />}
      </div>
    </Card>
  );
}
