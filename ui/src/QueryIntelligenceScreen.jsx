import { useState } from "react";
import { useSearchParams } from "react-router";
import QueryIntelligence from "./QueryIntelligence";
import QueryDetail from "./QueryDetail";
import ExplainView from "./ExplainView";
import QueryAnalysisModal from "./QueryAnalysisModal";
import { useCan } from "./CurrentUser";
import { useMode } from "./ModeContext";

// ?query=<queryid> opens one statement's detail (Sprint 13), so the view can
// be reloaded or shared. The id stays a decimal string throughout: a 64-bit
// queryid doesn't survive being turned into a JS number.
const readQueryId = (searchParams) => {
  const value = searchParams.get("query");
  return value && /^-?\d+$/.test(value) ? value : null;
};

export default function QueryIntelligenceScreen({ targetId }) {
  // EXPLAIN runs the statement's plan on the database and AI Analysis is an
  // AI run: both need the dba role (Sprint 16), so a viewer doesn't see them.
  const canRun = useCan("dba");
  // The EXPLAIN ANALYZE workbench is Advanced; AI Analysis stays in both.
  const advanced = useMode() === "advanced";
  const canExplain = canRun && advanced;
  const [seedQuery, setSeedQuery] = useState(null);
  const [analysisQuery, setAnalysisQuery] = useState(null);
  const [searchParams, setSearchParams] = useSearchParams();
  const detailId = readQueryId(searchParams);

  const setDetailId = (queryid) =>
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (queryid) next.set("query", queryid);
        else next.delete("query");
        return next;
      },
      { replace: true }
    );

  return (
    <>
      <QueryIntelligence
        targetId={targetId}
        onExplain={canExplain ? (query) => setSeedQuery(query) : undefined}
        onAnalyzeWithAi={canRun ? (query) => setAnalysisQuery(query) : undefined}
        onOpenDetail={setDetailId}
      />
      {canExplain && <ExplainView targetId={targetId} seedQuery={seedQuery} onSeedConsumed={() => setSeedQuery(null)} />}
      {detailId && (
        <QueryDetail
          targetId={targetId}
          queryid={detailId}
          onClose={() => setDetailId(null)}
          onExplain={
            canExplain
              ? (query) => {
                  setDetailId(null);
                  setSeedQuery(query);
                }
              : undefined
          }
          onAnalyzeWithAi={
            canRun
              ? (query) => {
                  setDetailId(null);
                  setAnalysisQuery(query);
                }
              : undefined
          }
        />
      )}
      {canRun && analysisQuery && (
        <QueryAnalysisModal targetId={targetId} query={analysisQuery} onClose={() => setAnalysisQuery(null)} />
      )}
    </>
  );
}
