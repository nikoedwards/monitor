import { useEffect } from "react";

export type AnalysisGeneration = {
  status: "running" | "completed" | "failed";
  run_id?: string;
  error?: string;
  finding?: { title: string; sources: string[] };
};

export function savedRunCompleted(previous: AnalysisGeneration | null | undefined, savedRunId: string | undefined) {
  return previous?.status === "running" && !!previous.run_id && previous.run_id === savedRunId;
}

// Read the result using the original query so all scope checks, stale result
// handling and evidence enrichment are identical to a normal status refresh.
export function useAnalysisCompletion(
  generation: AnalysisGeneration | null | undefined,
  refetch: () => Promise<unknown>,
) {
  const id = generation?.status === "running" ? generation.run_id : undefined;
  const hasFinding = !!generation?.finding;
  useEffect(() => {
    if (!id) return;
    const controller = new AbortController();
    async function watch(runId: string) {
      let seenFinding = hasFinding;
      while (!controller.signal.aborted) {
        const response = await fetch(`/api/analysis-jobs/${encodeURIComponent(runId)}/wait?seen_finding=${seenFinding}`, {
          signal: controller.signal, cache: "no-store",
        });
        if (!response.ok) return;
        const { settled, finding_ready } = await response.json();
        if (!controller.signal.aborted && (settled || (finding_ready && !seenFinding))) await refetch();
        if (settled) return;
        seenFinding ||= !!finding_ready;
      }
    }
    // An older server, a dropped connection or navigating away leaves the
    // existing polling recovery path available.
    void watch(id).catch(() => {});
    return () => controller.abort();
  }, [id, hasFinding, refetch]);
}
