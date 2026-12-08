import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useInfiniteQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import styles from "./AuditLogScreen.module.css";
import tableStyles from "./components/Table.module.css";
import { api } from "./api";
import { useCan } from "./CurrentUser";
import { useTargets } from "./queries";
import { Alert, Badge, Card, EmptyState, Field, Skeleton, TableScroll, useConfirm, useToast } from "./components";
import { formatDateTime } from "./format";

const PAGE = 100;
const RESULT_TONE = { ok: "healthy", failed: "critical", refused: "attention" };

// Audit log (Sprint 16): which user ran what on which database, with the
// result. A reversible change (an index created or dropped, a table
// setting) links to its Undo. Logins, user and settings changes (the AI
// provider and Gemini key included) are here too.
export default function AuditLogScreen() {
  const { t } = useTranslation("auditLog");
  const queryClient = useQueryClient();
  const toast = useToast();
  const confirm = useConfirm();
  const canUndo = useCan("dba");
  const targets = useTargets().data ?? [];
  const [filters, setFilters] = useState({ target_id: "", username: "", result: "" });

  const log = useInfiniteQuery({
    queryKey: ["audit-log", filters],
    queryFn: ({ pageParam, signal }) => api.getAuditLog({ ...filters, limit: PAGE, before_id: pageParam }, { signal }),
    initialPageParam: null,
    getNextPageParam: (last) => (last.has_more ? last.entries.at(-1)?.id : undefined),
  });
  const entries = log.data?.pages.flatMap((page) => page.entries) ?? [];
  const filtered = Object.values(filters).some(Boolean);

  const undo = useMutation({
    mutationFn: (entry) => api.undoAppliedAction(entry.target_id, entry.applied_action_id),
    onSuccess: (result) => {
      toast(result.message, { tone: "healthy" });
      queryClient.invalidateQueries({ queryKey: ["audit-log"] });
    },
    onError: (err) => toast(err.message, { tone: "critical" }),
  });

  const askUndo = async (entry) => {
    const ok = await confirm({
      title: t("undoTitle"),
      message: t("undoMessage", { what: entry.detail ?? entry.action, target: entry.target_name ?? "" }),
      confirmLabel: t("undo"),
      tone: "danger",
    });
    if (ok) undo.mutate(entry);
  };

  const set = (key) => (e) => setFilters((f) => ({ ...f, [key]: e.target.value }));

  return (
    <Card title={t("title")} description={t("intro")} flush>
      <div className={styles.filters}>
        <Field label={t("filter.database")}>
          <select value={filters.target_id} onChange={set("target_id")}>
            <option value="">{t("filter.all")}</option>
            {targets.map((target) => (
              <option key={target.id} value={target.id}>
                {target.name}
              </option>
            ))}
          </select>
        </Field>
        <Field label={t("filter.user")}>
          <input value={filters.username} onChange={set("username")} placeholder={t("filter.anyone")} />
        </Field>
        <Field label={t("filter.result")}>
          <select value={filters.result} onChange={set("result")}>
            <option value="">{t("filter.all")}</option>
            {["ok", "failed", "refused"].map((r) => (
              <option key={r} value={r}>
                {t(`result.${r}`)}
              </option>
            ))}
          </select>
        </Field>
      </div>

      {log.isPending && <Skeleton lines={5} label={t("loading")} />}
      {log.error && (
        <Alert tone="critical" onRetry={log.refetch}>
          {log.error.message}
        </Alert>
      )}
      {log.data && entries.length === 0 && (filtered ? (
        <EmptyState
          title={t("noMatch")}
          action={
            <button
              type="button"
              className="button-secondary button-sm"
              onClick={() => setFilters({ target_id: "", username: "", result: "" })}
            >
              {t("clearFilters")}
            </button>
          }
        />
      ) : (
        <EmptyState title={t("empty")} />
      ))}
      {entries.length > 0 && (
        <TableScroll label={t("title")}>
          <table className={tableStyles.table}>
            <thead>
              <tr>
                <th scope="col" className={tableStyles.th}>{t("col.when")}</th>
                <th scope="col" className={tableStyles.th}>{t("col.who")}</th>
                <th scope="col" className={tableStyles.th}>{t("col.database")}</th>
                <th scope="col" className={tableStyles.th}>{t("col.action")}</th>
                <th scope="col" className={tableStyles.th}>{t("col.result")}</th>
                <th scope="col" className={tableStyles.th}>{t("col.undo")}</th>
              </tr>
            </thead>
            <tbody>
              {entries.map((entry) => (
                <tr key={entry.id} className={tableStyles.row}>
                  <td className={tableStyles.td}>{formatDateTime(entry.at)}</td>
                  <td className={tableStyles.td}>
                    {entry.username}
                    {entry.actor_kind !== "user" && (
                      <div className={styles.sub}>{t(`kind.${entry.actor_kind}`, { defaultValue: entry.actor_kind })}</div>
                    )}
                  </td>
                  <td className={tableStyles.td}>{entry.target_name ?? (entry.target_id ? t("removed") : "—")}</td>
                  <td className={tableStyles.td}>
                    <span className={styles.action}>{entry.action}</span>
                    {entry.detail && <div className={`${styles.sub} ${styles.detail}`}>{entry.detail}</div>}
                    {entry.error && <div className={styles.error}>{entry.error}</div>}
                  </td>
                  <td className={tableStyles.td}>
                    <Badge tone={RESULT_TONE[entry.result] ?? "neutral"}>{t(`result.${entry.result}`)}</Badge>
                  </td>
                  <td className={tableStyles.td}>
                    {entry.applied_action_status === "undone" && <span className={styles.sub}>{t("undone")}</span>}
                    {entry.can_undo && canUndo && (
                      <button
                        type="button"
                        className="button-secondary button-sm"
                        disabled={undo.isPending}
                        onClick={() => askUndo(entry)}
                      >
                        {t("undo")}
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableScroll>
      )}
      {log.hasNextPage && (
        <div className={styles.more}>
          <button
            type="button"
            className="button-secondary"
            onClick={() => log.fetchNextPage()}
            disabled={log.isFetchingNextPage}
          >
            {t("more")}
          </button>
        </div>
      )}
    </Card>
  );
}
