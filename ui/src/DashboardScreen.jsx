import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { api } from "./api";
import { dashboardSettingsQuery } from "./queries";
import { useToast } from "./components";
import HealthOverview from "./HealthOverview";
import DiagnoseNow from "./DiagnoseNow";
import Dashboard from "./Dashboard";
import WaitEventBreakdown from "./WaitEventBreakdown";
import DashboardSettingsDropdown from "./DashboardSettingsDropdown";
import TopPriorities from "./TopPriorities";
import CollapsibleGroup from "./CollapsibleGroup";
import { useMode } from "./ModeContext";
import MaintenanceWindowsButton, { MaintenanceBanner } from "./MaintenanceWindows";
import styles from "./DashboardScreen.module.css";

// UX4 (F12): the Dashboard answers "does anything need me right now?"
// first, in a fixed order:
//   1. the overall status strip ("Needs attention now" / "All healthy")
//   2. the KPI tiles
//   3. the findings, then the Top 5 this week
//   4. Diagnose now
//   5. the live charts (sessions by wait state, cache hit rate), folded
//      under "Show trends" until opened
// Hidden tiles and whether the trends are open are this user's own layout
// (routers/dashboard_settings.py), so one person's Customize no longer
// changes everyone's dashboard.
export default function DashboardScreen({ targetId }) {
  const { t } = useTranslation("dashboard");
  const queryClient = useQueryClient();
  const toast = useToast();
  const advanced = useMode() === "advanced";
  // A failed settings load just means no Customize button and nothing
  // hidden — the dashboard itself still works.
  const { data: settings } = useQuery(dashboardSettingsQuery());

  const hidden = new Set(settings?.hidden_categories ?? []);
  const showTrends = settings?.show_trends ?? false;

  // Optimistic: changes the settings cache at once, then saves in the
  // background.
  const save = (changes) => {
    const key = dashboardSettingsQuery().queryKey;
    // An in-flight refetch would otherwise land on top of the optimistic value.
    queryClient.cancelQueries({ queryKey: key });
    const next = { hidden_categories: [...hidden], show_trends: showTrends, ...changes };
    queryClient.setQueryData(key, (prev) => ({ ...prev, ...next }));
    // Kept on screen even if saving fails, but say so: otherwise the layout
    // quietly comes back after a reload.
    api.updateDashboardSettings(next).catch((error) => toast(t("layoutSaveFailed", { message: error.message }), { tone: "critical" }));
  };

  const toggleCategory = (key) => {
    const next = new Set(hidden);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    save({ hidden_categories: [...next] });
  };

  // The wait-event breakdown is Advanced: its categories (LWLock, IPC, …)
  // mean little outside a DBA's toolkit.
  const charts = [
    advanced && !hidden.has("wait_events") && <WaitEventBreakdown key="wait" targetId={targetId} />,
    !hidden.has("cache_trend") && <Dashboard key="cache" targetId={targetId} />,
  ].filter(Boolean);

  return (
    <div className={styles.screen}>
      <div className={styles.toolbar}>
        <MaintenanceWindowsButton targetId={targetId} />
        {settings && (
          <DashboardSettingsDropdown categories={settings.categories} hidden={hidden} onToggle={toggleCategory} />
        )}
      </div>
      <MaintenanceBanner targetId={targetId} />
      <HealthOverview targetId={targetId} hiddenCategories={hidden} />
      {!hidden.has("top_priorities") && <TopPriorities targetId={targetId} />}
      <DiagnoseNow targetId={targetId} />
      {charts.length > 0 && (
        <CollapsibleGroup
          label={t("trendsSection")}
          count={charts.length}
          expanded={showTrends}
          onExpandedChange={(open) => save({ show_trends: open })}
        >
          <div className={styles.charts}>{showTrends && charts}</div>
        </CollapsibleGroup>
      )}
    </div>
  );
}
