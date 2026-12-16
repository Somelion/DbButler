import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import styles from "./FleetScreen.module.css";
import tableStyles from "./components/Table.module.css";
import { api } from "./api";
import { formatBytes, formatRelativeTime } from "./format";
import { screenPath } from "./routes";
import { useMode } from "./ModeContext";
import { Alert, Badge, Card, EmptyState, Field, SeverityBadge, Skeleton, TableScroll } from "./components";

const EOL_TONE = { supported: "healthy", ending: "attention", eol: "critical", unknown: "neutral" };

// Fleet (Sprint 16): every database on one screen — health, the most
// important open finding, version and end of life, size and the last
// collection — and a configuration diff between any two of them.
export default function FleetScreen() {
  const { t } = useTranslation("fleet");
  const fleet = useQuery({
    queryKey: ["fleet"],
    queryFn: ({ signal }) => api.getFleet({ signal }),
    refetchInterval: 60_000,
  });
  const targets = fleet.data?.targets ?? [];
  // Simple: name, health, top finding and end-of-life status. Advanced adds
  // host/dbname, the version number, size, last collection and Config diff.
  const advanced = useMode() === "advanced";

  return (
    <div className={styles.screen}>
      <Card title={t("title")} description={t("intro")} flush>
        {(fleet.isPending || fleet.error || (fleet.data && targets.length === 0)) && (
          <div className={styles.inset}>
            {fleet.isPending && <Skeleton lines={4} label={t("loading")} />}
            {fleet.error && (
              <Alert tone="critical" onRetry={fleet.refetch}>
                {fleet.error.message}
              </Alert>
            )}
            {fleet.data && targets.length === 0 && <EmptyState title={t("empty")} />}
          </div>
        )}
        {targets.length > 0 && (
          <TableScroll label={t("title")}>
            <table className={tableStyles.table}>
              <thead>
                <tr>
                  <th scope="col" className={tableStyles.th}>{t("col.database")}</th>
                  <th scope="col" className={tableStyles.th}>{t("col.health")}</th>
                  <th scope="col" className={tableStyles.th}>{t("col.topFinding")}</th>
                  <th scope="col" className={tableStyles.th}>{advanced ? t("col.version") : t("col.support")}</th>
                  {advanced && (
                    <th scope="col" className={`${tableStyles.th} ${tableStyles.numeric}`}>{t("col.size")}</th>
                  )}
                  {advanced && <th scope="col" className={tableStyles.th}>{t("col.lastCollection")}</th>}
                </tr>
              </thead>
              <tbody>
                {targets.map((target) => (
                  <tr key={target.id} className={tableStyles.row}>
                    <td className={tableStyles.td}>
                      <Link to={screenPath("dashboard", target.id)} className={styles.name}>
                        {target.name}
                      </Link>
                      <div className={styles.sub}>
                        {advanced && `${target.host}/${target.dbname}`}
                        {!target.active && <Badge tone="neutral">{t("paused")}</Badge>}
                        {target.read_only && <Badge tone="info">{t("readOnly")}</Badge>}
                      </div>
                    </td>
                    <td className={tableStyles.td}>
                      <SeverityBadge severity={target.health} />
                      {target.reachable === false && <div className={styles.sub}>{t("unreachable")}</div>}
                      {(target.critical_count > 0 || target.attention_count > 0) && (
                        <div className={styles.sub}>
                          {t("counts", { critical: target.critical_count, attention: target.attention_count })}
                        </div>
                      )}
                    </td>
                    <td className={tableStyles.td}>
                      {target.top_finding ? (
                        <span className={styles.finding}>{target.top_finding.title}</span>
                      ) : (
                        <span className={styles.muted}>{t("noFinding")}</span>
                      )}
                    </td>
                    <td className={tableStyles.td}>
                      {advanced && (target.pg_version ?? "—")}
                      <div className={advanced ? styles.sub : undefined}>
                        <Badge tone={EOL_TONE[target.eol_status] ?? "neutral"}>
                          {t(`eol.${target.eol_status}`, { date: target.eol_date })}
                        </Badge>
                      </div>
                    </td>
                    {advanced && (
                      <td className={`${tableStyles.td} ${tableStyles.numeric}`}>
                        {target.size_bytes != null ? formatBytes(target.size_bytes) : "—"}
                      </td>
                    )}
                    {advanced && (
                      <td className={tableStyles.td}>
                        {target.last_collected_at ? formatRelativeTime(target.last_collected_at) : t("never")}
                        {target.last_collection_status === "unreachable" && (
                          <div className={styles.sub}>{t("collectionFailed")}</div>
                        )}
                      </td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </TableScroll>
        )}
      </Card>

      {advanced && targets.length >= 2 && <ConfigDiff targets={targets} />}
    </div>
  );
}

function ConfigDiff({ targets }) {
  const { t } = useTranslation("fleet");
  const [left, setLeft] = useState(targets[0].id);
  const [right, setRight] = useState(targets[1].id);
  const [compare, setCompare] = useState(null);

  const diff = useQuery({
    queryKey: ["fleet", "config-diff", compare?.left, compare?.right],
    queryFn: ({ signal }) => api.getConfigDiff(compare.left, compare.right, { signal }),
    enabled: Boolean(compare),
    staleTime: 60_000,
  });
  const data = diff.data;

  return (
    <Card title={t("diff.title")} description={t("diff.intro")}>
      <form
        className={styles.diffForm}
        onSubmit={(e) => {
          e.preventDefault();
          setCompare({ left, right });
        }}
      >
        <Field label={t("diff.left")}>
          <select value={left} onChange={(e) => setLeft(e.target.value)}>
            {targets.map((target) => (
              <option key={target.id} value={target.id}>
                {target.name}
              </option>
            ))}
          </select>
        </Field>
        <Field label={t("diff.right")}>
          <select value={right} onChange={(e) => setRight(e.target.value)}>
            {targets.map((target) => (
              <option key={target.id} value={target.id}>
                {target.name}
              </option>
            ))}
          </select>
        </Field>
        <button type="submit" className="button-primary" disabled={left === right || diff.isFetching}>
          {diff.isFetching ? t("diff.comparing") : t("diff.compare")}
        </button>
      </form>

      {diff.error && (
        <Alert tone="critical" onRetry={diff.refetch}>
          {diff.error.message}
        </Alert>
      )}
      {data?.errors?.map((message) => (
        <Alert key={message} tone="attention">
          {message}
        </Alert>
      ))}
      {data && data.errors.length === 0 && (
        <div className={styles.diffResult}>
          <p className={styles.muted}>
            {t("diff.summary", {
              left: data.left_name,
              right: data.right_name,
              leftVersion: data.left_version,
              rightVersion: data.right_version,
              differ: data.settings.length,
              same: data.same_settings_count,
            })}
          </p>
          <DiffTable
            title={t("diff.settings")}
            rows={data.settings}
            leftName={data.left_name}
            rightName={data.right_name}
            empty={t("diff.noSettings")}
          />
          <DiffTable
            title={t("diff.extensions")}
            rows={data.extensions}
            leftName={data.left_name}
            rightName={data.right_name}
            empty={t("diff.noExtensions")}
          />
        </div>
      )}
    </Card>
  );
}

function DiffTable({ title, rows, leftName, rightName, empty }) {
  const { t } = useTranslation("fleet");
  return (
    <section className={styles.diffSection}>
      <h3 className={styles.diffTitle}>{title}</h3>
      {rows.length === 0 ? (
        <p className={styles.muted}>{empty}</p>
      ) : (
        <TableScroll label={title}>
          <table className={tableStyles.table}>
            <thead>
              <tr>
                <th scope="col" className={tableStyles.th}>{t("diff.name")}</th>
                <th scope="col" className={tableStyles.th}>{leftName}</th>
                <th scope="col" className={tableStyles.th}>{rightName}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.name} className={tableStyles.row}>
                  <td className={`${tableStyles.td} ${tableStyles.mono}`}>
                    {row.name}
                    {row.hidden && <div className={styles.sub}>{t("diff.hidden")}</div>}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.mono}`}>
                    {row.left ?? <span className={styles.muted}>{t("diff.notSet")}</span>}
                  </td>
                  <td className={`${tableStyles.td} ${tableStyles.mono}`}>
                    {row.right ?? <span className={styles.muted}>{t("diff.notSet")}</span>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableScroll>
      )}
    </section>
  );
}
