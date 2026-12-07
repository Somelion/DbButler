import { useTranslation } from "react-i18next";
import { Maximize2, Minimize2 } from "lucide-react";

// The enter/exit full-screen icon button shared by TrendChart and
// MultiTrendChart (see useFullScreen.js).
export default function ChartFullScreenButton({ fullScreen, className }) {
  const { t } = useTranslation("trends");
  const label = fullScreen.on ? t("chart.exitFullScreen") : t("chart.fullScreen");
  return (
    <button
      type="button"
      className={className ? `button-icon ${className}` : "button-icon"}
      onClick={fullScreen.on ? fullScreen.exit : fullScreen.enter}
      aria-pressed={fullScreen.on}
      aria-label={label}
      title={label}
    >
      {fullScreen.on ? <Minimize2 size={15} aria-hidden="true" /> : <Maximize2 size={15} aria-hidden="true" />}
    </button>
  );
}
