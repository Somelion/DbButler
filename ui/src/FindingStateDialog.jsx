import { useState } from "react";
import { useTranslation } from "react-i18next";
import { api } from "./api";
import { Alert, Checkbox, Dialog, Field } from "./components";
import { dateInputValue, isSnoozed, snoozeUntilIso, useInvalidateFindingViews } from "./findingLifecycle";
import styles from "./FindingStateDialog.module.css";

const OWNER_MAX = 200;
const COMMENT_MAX = 2000;

function initialSnoozeDate(state) {
  if (!isSnoozed(state)) return "";
  const until = new Date(state.snoozed_until);
  const pad = (n) => String(n).padStart(2, "0");
  return `${until.getFullYear()}-${pad(until.getMonth() + 1)}-${pad(until.getDate())}`;
}

// Snooze until a date, acknowledge, owner and note for one finding
// (Sprint 11). Saving replaces the whole state; "Clear" forgets it.
// Mounted only while open, so its fields always start from `state`.
export default function FindingStateDialog({ targetId, finding, state, onClose }) {
  const { t } = useTranslation("priorities");
  const invalidate = useInvalidateFindingViews(targetId);
  const [snoozeDate, setSnoozeDate] = useState(() => initialSnoozeDate(state));
  const [acknowledged, setAcknowledged] = useState(Boolean(state?.acknowledged_at));
  const [owner, setOwner] = useState(state?.owner ?? "");
  const [comment, setComment] = useState(state?.comment ?? "");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);

  const minDate = dateInputValue(1);

  const finish = (promise) => {
    setSaving(true);
    setError(null);
    promise
      .then(() => {
        invalidate();
        onClose();
      })
      .catch((err) => setError(err.message))
      .finally(() => setSaving(false));
  };

  const save = (event) => {
    event.preventDefault();
    finish(
      api.saveFindingState(targetId, finding.id, {
        snoozed_until: snoozeUntilIso(snoozeDate),
        acknowledged,
        owner: owner.trim() || null,
        comment: comment.trim() || null,
        finding,
      })
    );
  };

  const clear = () => finish(api.clearFindingState(targetId, finding.id));

  return (
    <Dialog
      open
      onClose={onClose}
      title={t("state.title")}
      description={finding.title}
      footer={
        <>
          {state && (
            <button type="button" className="button-secondary" onClick={clear} disabled={saving}>
              {t("state.clear")}
            </button>
          )}
          <button type="button" className="button-secondary" onClick={onClose} disabled={saving}>
            {t("common:actions.cancel")}
          </button>
          <button type="submit" form="finding-state-form" disabled={saving}>
            {saving ? t("common:actions.saving") : t("common:actions.save")}
          </button>
        </>
      }
    >
      <form id="finding-state-form" className={styles.form} onSubmit={save}>
        <Field label={t("state.snoozeUntil")} hint={t("state.snoozeHint")}>
          <input type="date" value={snoozeDate} min={minDate} onChange={(e) => setSnoozeDate(e.target.value)} />
        </Field>
        <div className={styles.quick}>
          {[7, 30, 90].map((days) => (
            <button
              key={days}
              type="button"
              className="button-secondary button-sm"
              onClick={() => setSnoozeDate(dateInputValue(days))}
            >
              {t("state.snoozeDays", { count: days })}
            </button>
          ))}
          {snoozeDate && (
            <button type="button" className="button-secondary button-sm" onClick={() => setSnoozeDate("")}>
              {t("state.noSnooze")}
            </button>
          )}
        </div>
        <Checkbox checked={acknowledged} onChange={(e) => setAcknowledged(e.target.checked)}>
          {t("state.acknowledged")}
        </Checkbox>
        <Field label={t("state.owner")} hint={t("state.ownerHint")}>
          <input type="text" value={owner} maxLength={OWNER_MAX} onChange={(e) => setOwner(e.target.value)} />
        </Field>
        <Field label={t("state.comment")}>
          <textarea rows={3} value={comment} maxLength={COMMENT_MAX} onChange={(e) => setComment(e.target.value)} />
        </Field>
        {error && <Alert tone="critical">{error}</Alert>}
      </form>
    </Dialog>
  );
}
