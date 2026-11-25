import { useState } from "react";
import { useSearchParams } from "react-router";
import QueryIntelligence from "./QueryIntelligence";
import QueryDetail from "./QueryDetail";
import ExplainView from "./ExplainView";
import QueryAnalysisModal from "./QueryAnalysisModal";

// ?query=<queryid> opens one statement's detail (Sprint 13), so the view can
// be reloaded or shared. The id stays a decimal string throughout: a 64-bit
// queryid doesn't survive being turned into a JS number.
const readQueryId = (searchParams) => {
  const value = searchParams.get("query");
  return value && /^-?\d+$/.test(value) ? value : null;
};

export default function QueryIntelligenceScreen({ targetId }) {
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
        onExplain={(query) => setSeedQuery(query)}
        onAnalyzeWithAi={(query) => setAnalysisQuery(query)}
        onOpenDetail={setDetailId}
      />
      <ExplainView targetId={targetId} seedQuery={seedQuery} onSeedConsumed={() => setSeedQuery(null)} />
      {detailId && (
        <QueryDetail
          targetId={targetId}
          queryid={detailId}
          onClose={() => setDetailId(null)}
          onExplain={(query) => {
            setDetailId(null);
            setSeedQuery(query);
          }}
          onAnalyzeWithAi={(query) => {
            setDetailId(null);
            setAnalysisQuery(query);
          }}
        />
      )}
      {analysisQuery && (
        <QueryAnalysisModal targetId={targetId} query={analysisQuery} onClose={() => setAnalysisQuery(null)} />
      )}
    </>
  );
}
