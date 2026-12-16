import { useQuery } from "@tanstack/react-query";
import { Trans, useTranslation } from "react-i18next";
import { api } from "./api";
import { targetKey } from "./queryClient";
import HeaderHint from "./HeaderHint";
import { useMode } from "./ModeContext";
import { Alert, Badge, Card, CopyButton, Skeleton } from "./components";
import tableStyles from "./components/Table.module.css";
import styles from "./ConfigTuning.module.css";

// label/srLabel/help are translation keys, translated at render.
const COLUMNS = [
  { key: "parameter", label: "columns.parameter.label", help: "columns.parameter.help" },
  { key: "current", label: "columns.current.label", help: "columns.current.help" },
  { key: "recommended", label: "columns.recommended.label", help: "columns.recommended.help" },
  { key: "why", label: "columns.why.label", help: "columns.why.help" },
  { key: "restart", label: "", srLabel: "columns.restart.srLabel", help: "columns.restart.help" },
];
// Simple mode: what to change and why; the values and scripts are Advanced.
const SIMPLE_COLUMN_KEYS = new Set(["parameter", "why", "restart"]);

// "128MB" and "128 MB" are the same setting; anything that still differs
// after this is shown, so a formatting mismatch can only show too much.
const normalizeValue = (value) => String(value).replace(/\s+/g, "").toLowerCase();
const alreadySet = (row) => normalizeValue(row.current_value) === normalizeValue(row.recommended_value);

// Exported so HardwareProfile can invalidate it on save — the
// recommendations are recomputed from the profile server-side.
export const configTuningKey = (targetId) => targetKey(targetId, "config-tuning");

// `t` translates the script's two comment lines; the SQL stays as it is.
const alterSystemScript = (rows, t) =>
  rows.map((r) => `ALTER SYSTEM SET ${r.name} = '${r.recommended_value}';`).join("\n") +
  `\n\n-- ${t("script.reloadComment")}\nSELECT pg_reload_conf();\n` +
  `-- ${t("script.restartComment")}`;

const confSnippet = (rows) => rows.map((r) => `${r.name} = ${r.recommended_value}`).join("\n");

export default function ConfigTuning({ targetId }) {
  const { t } = useTranslation("configTuning");
  const { data, error, isPending } = useQuery({
    queryKey: configTuningKey(targetId),
    queryFn: ({ signal }) => api.getConfigTuning(targetId, { signal }),
  });

  // "Save a Hardware Profile first" isn't a failure, just the next step —
  // shown as a note rather than an error.
  const needsProfile = error?.message.includes("Hardware Profile");

  // Simple: only the settings that differ from the recommendation, as
  // parameter + why + restart. Advanced: every row, the values and the
  // copy-ready scripts.
  const advanced = useMode() === "advanced";
  const columns = advanced ? COLUMNS : COLUMNS.filter((col) => SIMPLE_COLUMN_KEYS.has(col.key));
  const rows = data ? (advanced ? data.rows : data.rows.filter((row) => !alreadySet(row))) : [];

  return (
    <Card
      title={t("title")}
      actions={
        data &&
        !advanced && (
          <span className={styles.meta}>
            {rows.length > 0
              ? t("simple.toChange", { count: rows.length })
              : t("simple.allSet", { count: data.rows.length })}
          </span>
        )
      }
    >
      {advanced && (
        <Alert tone="info" compact>
          <Trans t={t} i18nKey="recommendOnly" components={{ b: <b /> }} />
        </Alert>
      )}

      {error && (
        <Alert tone={needsProfile ? "info" : "critical"} compact>
          {error.message}
        </Alert>
      )}

      {isPending && <Skeleton lines={5} label={t("loading")} />}

      {data && !advanced && rows.length === 0 && <p className={styles.meta}>{t("simple.allSetHint")}</p>}

      {data && rows.length > 0 && (
        <>
          <div className={tableStyles.wrap}>
            <table className={tableStyles.table}>
              <thead>
                <tr>
                  {columns.map((col) => (
                    <th key={col.key} scope="col" className={tableStyles.th}>
                      {col.label && t(col.label)}
                      {col.srLabel && <span className="sr-only">{t(col.srLabel)}</span>}
                      <HeaderHint text={t(col.help)} />
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => (
                  <tr key={row.name} className={tableStyles.row}>
                    <td className={`${tableStyles.td} ${styles.name}`}>{row.name}</td>
                    {advanced && <td className={`${tableStyles.td} ${styles.current}`}>{row.current_value}</td>}
                    {advanced && <td className={`${tableStyles.td} ${styles.recommended}`}>{row.recommended_value}</td>}
                    <td className={`${tableStyles.td} ${styles.why}`}>{row.why}</td>
                    <td className={tableStyles.td}>{row.requires_restart && <Badge tone="attention">{t("restartBadge")}</Badge>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {advanced && (
          <div className={styles.actions}>
            <CopyButton
              text={alterSystemScript(data.rows, t)}
              label={t("copyAlterSystem")}
              className="button-primary"
            />
            <CopyButton
              text={confSnippet(data.rows)}
              label={t("copyConf")}
              className="button-secondary"
            />
          </div>
          )}
        </>
      )}
    </Card>
  );
}
