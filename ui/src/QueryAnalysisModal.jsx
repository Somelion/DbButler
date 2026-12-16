import { useId, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "./api";
import QueryParamsForm from "./QueryParamsForm";
import { applyPlaceholderValues, extractPlaceholders, splitOnPlaceholders } from "./queryParams";
import { targetKey } from "./queryClient";
import { queryAnalysesQuery } from "./queries";
import { Alert, Checkbox, Dialog } from "./components";
import styles from "./QueryAnalysisModal.module.css";

// The parent only renders this while a query is picked, so the dialog is
// always open; closing goes through onClose (Esc, backdrop, the close
// button, Cancel). Dialog returns focus to the row's button afterwards.
export default function QueryAnalysisModal({ targetId, query, onClose, onCreated }) {
  const { t } = useTranslation("aiAnalysis");
  const queryClient = useQueryClient();
  const formId = useId();
  const [anonymizeChoice, setAnonymize] = useState(true);
  const [paramValues, setParamValues] = useState({});

  // A provider outside the network (Gemini, or a "local" endpoint that
  // isn't on an internal address) only ever gets masked data: the switch
  // is locked on, and the backend enforces the same. masking_forced comes
  // from the backend; an older one without it still locks for Gemini.
  const aiSettings = useQuery({
    queryKey: ["settings", "ai"],
    queryFn: ({ signal }) => api.getAiSettings({ signal }),
  });
  const cloudProvider = aiSettings.data?.masking_forced ?? aiSettings.data?.provider === "gemini";
  const isGemini = aiSettings.data?.provider === "gemini";
  const anonymize = anonymizeChoice || cloudProvider;

  const placeholders = useMemo(() => extractPlaceholders(query), [query]);
  const allParamsFilled = placeholders.every((n) => (paramValues[n] ?? "").trim() !== "");
  const finalQuery = useMemo(
    () => (placeholders.length > 0 ? applyPlaceholderValues(query, paramValues) : query),
    [query, paramValues, placeholders.length]
  );

  // What the anonymized query will look like. Keyed on the exact query text
  // and the flag, and only fetched while anonymizing is on and every
  // placeholder has a value — a half-filled template isn't worth a request.
  const preview = useQuery({
    queryKey: targetKey(targetId, "anonymize-preview", finalQuery, anonymize),
    queryFn: ({ signal }) => api.anonymizeQueryPreview(targetId, finalQuery, { signal }),
    enabled: anonymize && allParamsFilled,
    // Same input, same output.
    staleTime: Infinity,
  });
  const previewing = anonymize && allParamsFilled && preview.isPending;

  const createAnalysis = useMutation({
    mutationFn: () => api.createQueryAnalysis(targetId, { query: finalQuery, anonymize }),
    onSuccess: (analysis) => {
      onCreated?.(analysis);
      // AI Analysis and the app-wide "analysis ready" watcher read this
      // cache; refreshing it now picks up the new pending row right away.
      queryClient.invalidateQueries({ queryKey: queryAnalysesQuery(targetId).queryKey });
    },
  });
  const submitted = createAnalysis.isSuccess;
  const canRun = !createAnalysis.isPending && !previewing && allParamsFilled;

  const handleSubmit = (event) => {
    event.preventDefault();
    if (canRun) createAnalysis.mutate();
  };

  const displayedQuery = anonymize && preview.data ? preview.data.anonymized_query : finalQuery;
  const error = createAnalysis.error ?? (anonymize ? preview.error : null);

  const footer = submitted ? (
    <button type="button" className="button-primary" onClick={onClose}>
      {t("common:actions.close")}
    </button>
  ) : (
    <>
      <button type="button" className="button-secondary" onClick={onClose}>
        {t("common:actions.cancel")}
      </button>
      <button type="submit" form={formId} className="button-primary" disabled={!canRun}>
        {createAnalysis.isPending ? t("modal.starting") : t("modal.run")}
      </button>
    </>
  );

  return (
    <Dialog open onClose={onClose} title={t("modal.title")} size="lg" footer={footer}>
      {!submitted && (
        <form id={formId} className={styles.form} onSubmit={handleSubmit}>
          <p className={styles.lead}>
            {placeholders.length > 0 && !allParamsFilled
              ? t("modal.leadTemplate")
              : anonymize
                ? t("modal.leadAnonymized")
                : t("modal.leadExact")}
          </p>

          <pre className={styles.preview}>
            {placeholders.length > 0 && !allParamsFilled
              ? splitOnPlaceholders(query).map((part, i) =>
                  part.type === "placeholder" ? (
                    <mark key={i} className={styles.placeholderToken}>
                      {part.value}
                    </mark>
                  ) : (
                    <span key={i}>{part.value}</span>
                  )
                )
              : previewing
                ? t("modal.anonymizing")
                : displayedQuery}
          </pre>

          <QueryParamsForm
            targetId={targetId}
            query={query}
            placeholders={placeholders}
            values={paramValues}
            onChange={(n, value) => setParamValues((prev) => ({ ...prev, [n]: value }))}
          />

          <Checkbox checked={anonymize} disabled={cloudProvider} onChange={(e) => setAnonymize(e.target.checked)}>
            {t("modal.anonymize")}
          </Checkbox>
          {cloudProvider && (
            <p className={styles.footnote}>
              {isGemini ? t("modal.anonymizeLocked") : t("modal.anonymizeLockedOutside")}
            </p>
          )}

          {error && <Alert tone="critical">{error.message}</Alert>}

          <p className={styles.footnote}>{t("modal.footnote")}</p>
        </form>
      )}

      {submitted && <Alert tone="healthy">{t("modal.started")}</Alert>}
    </Dialog>
  );
}
