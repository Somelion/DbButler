import { useTranslation } from "react-i18next";
import { Badge } from "./components";

// Sprint 12: a table's write pattern (backend app/workload_class.py). Only
// the classes that change the advice get a chip by default; `showAll`
// also shows "mixed" and "quiet" (the Table Health detail panel).
const NOTABLE = new Set(["queue", "append_only", "hot_update"]);

export default function WorkloadClassChip({ workloadClass, showAll = false, className }) {
  const { t } = useTranslation("common");
  if (!workloadClass || (!showAll && !NOTABLE.has(workloadClass))) return null;
  return (
    <Badge tone="neutral" outlined className={className} title={t(`workloadClass.${workloadClass}.hint`)}>
      {t(`workloadClass.${workloadClass}.label`)}
    </Badge>
  );
}
