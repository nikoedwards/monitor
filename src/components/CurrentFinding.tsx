import type { AnalysisGeneration } from "../lib/analysisCompletion";
import { useAnalysisPaint } from "../lib/analysisTiming";

export function CurrentFinding({ generation, complete, hasEvidence = false }: {
  generation?: AnalysisGeneration | null; complete?: boolean; hasEvidence?: boolean;
}) {
  const finding = generation?.status === "running" && generation.finding;
  const stage = finding ? "first" : generation?.status === "failed" ? "failed"
    : generation?.status === "completed" && complete !== undefined ? (complete ? "complete" : "no-new-result") : undefined;
  useAnalysisPaint(generation?.run_id, stage, hasEvidence);
  if (!finding) return null;
  return (
    <section aria-live="polite" className="rounded-lg border p-3" style={{ borderColor: "var(--hairline)" }}>
      <p className="text-[12px]" style={{ color: "var(--mute)" }}>本次分析 · 首条结论</p>
      <p className="mt-1 text-[14px] font-medium">{finding.title}</p>
      <ul className="mt-1 list-disc pl-4 text-[12px]" style={{ color: "var(--body)" }}>
        {finding.sources.map((source, i) => <li key={i}>{source}</li>)}
      </ul>
    </section>
  );
}
