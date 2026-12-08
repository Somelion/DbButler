import { useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { useMutation } from "@tanstack/react-query";
import { Sparkles } from "lucide-react";
import { api } from "./api";
import { useCan } from "./CurrentUser";
import { Alert } from "./components";
import styles from "./QueryParamsForm.module.css";

// One labelled input per $N placeholder. Rendered inside the caller's <form>,
// so Enter in any of these inputs submits it.
//
// With targetId and query, "Suggest values" asks the backend for each
// placeholder's type, the column it belongs to and example values from
// PostgreSQL's statistics (routers/explain.py::param_hints): empty fields
// are filled with the first example, and every example can be picked with
// a click. The examples are real values from the database: they are only
// fetched on that click and never stored.
export default function QueryParamsForm({ placeholders, values, onChange, targetId, query }) {
  const { t } = useTranslation("queries");
  // The hints endpoint is a POST, which needs the dba role, like EXPLAIN.
  const canSuggest = useCan("dba") && Boolean(targetId && query);
  const [hintsFor, setHintsFor] = useState(null);

  const hintsMutation = useMutation({
    mutationFn: () => api.getParamHints(targetId, query),
    onSuccess: (data) => {
      setHintsFor(query);
      // Fill only what's still empty: never overwrite a typed value.
      for (const hint of data.hints) {
        if (hint.suggested && !(values[hint.number] ?? "").trim()) onChange(hint.number, hint.suggested);
      }
    },
  });
  // Hints belong to the query they were read for; editing it hides them.
  const hints = hintsFor === query && hintsMutation.data ? hintsMutation.data : null;
  const hintByNumber = new Map((hints?.hints ?? []).map((hint) => [hint.number, hint]));
  const fromStatistics = hints?.hints.some((hint) => hint.source === "statistics");

  if (placeholders.length === 0) return null;

  return (
    <fieldset className={styles.panel}>
      <legend className="sr-only">{t("params.legend")}</legend>
      <div className={styles.header}>
        <p className={styles.note}>
          <Trans t={t} i18nKey="params.note" components={{ code: <code /> }} />
        </p>
        {canSuggest && (
          <button
            type="button"
            className={`button-secondary button-sm ${styles.suggest}`}
            onClick={() => hintsMutation.mutate()}
            disabled={hintsMutation.isPending}
            title={t("params.suggestTitle")}
          >
            <Sparkles size={13} aria-hidden="true" />
            {hintsMutation.isPending ? t("params.suggesting") : t("params.suggest")}
          </button>
        )}
      </div>

      {hintsMutation.error && (
        <Alert tone="critical" compact>
          {hintsMutation.error.message}
        </Alert>
      )}

      <div className={hints ? styles.rows : styles.fields}>
        {placeholders.map((n) => {
          const hint = hintByNumber.get(n);
          return (
            <div key={n} className={hints ? styles.row : undefined}>
              <label className={styles.param}>
                <span className="sr-only">{`${t("params.valueFor")} `}</span>${n}
                <input
                  type="text"
                  className={styles.input}
                  value={values[n] ?? ""}
                  onChange={(e) => onChange(n, e.target.value)}
                />
              </label>
              {hint && <ParamHint hint={hint} value={values[n] ?? ""} onPick={(literal) => onChange(n, literal)} />}
            </div>
          );
        })}
      </div>

      {hints?.note && <p className={styles.note}>{hints.note}</p>}
      {fromStatistics && <p className={styles.privacy}>{t("params.privacy")}</p>}
    </fieldset>
  );
}

function ParamHint({ hint, value, onPick }) {
  const { t } = useTranslation("queries");
  const facts = [
    hint.type,
    hint.column && t("params.column", { column: hint.column }),
    hint.context && t(`params.context.${hint.context}`, { defaultValue: "" }),
  ].filter(Boolean);
  return (
    <div className={styles.hint}>
      {facts.length > 0 && <span className={styles.facts}>{facts.join(" · ")}</span>}
      {hint.samples.length > 0 ? (
        <span className={styles.samples}>
          <span className={styles.samplesLabel}>{t("params.examples")}</span>
          {hint.samples.map((literal) => (
            <button
              key={literal}
              type="button"
              className={`${styles.sample} ${literal === value ? styles.sampleChosen : ""}`}
              aria-pressed={literal === value}
              onClick={() => onPick(literal)}
              title={t("params.useValue")}
            >
              {literal}
            </button>
          ))}
        </span>
      ) : (
        <span className={styles.facts}>
          {hint.source === "type"
            ? t("params.typeDefault")
            : hint.source === "limit"
              ? t("params.limitDefault")
              : t("params.noExamples")}
        </span>
      )}
    </div>
  );
}
