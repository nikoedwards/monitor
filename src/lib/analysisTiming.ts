import { useEffect } from "react";

type Run = { started: number; endpoint: string; first: boolean };
const runs = new Map<string, Run>();

export function rememberAnalysisStart(data: unknown, response: Response, started: number) {
  if (!data || typeof data !== "object" || !("generation" in data)) return;
  const generation = data.generation as { run_id?: string; trigger_trace?: string } | null;
  const trace = generation?.trigger_trace;
  if (!generation?.run_id || !trace || !response.headers.get("Server-Timing")?.includes(`desc="${trace}"`)) return;
  // Following a job started by another tab has no local trigger timestamp.
  // Only its originating response carries the same server trace.
  for (const [id, run] of runs) if (started - run.started > 3_600_000) runs.delete(id);
  runs.set(generation.run_id, { started, endpoint: new URL(response.url).pathname, first: false });
}

export function useAnalysisPaint(runId: string | undefined, stage: "first" | "complete" | "failed" | "no-new-result" | undefined,
                                 hasEvidence: boolean) {
  useEffect(() => {
    if (!runId || !stage || !runs.has(runId) || document.visibilityState !== "visible") return;
    let frame = requestAnimationFrame(() => {
      frame = requestAnimationFrame(() => {
        const run = runs.get(runId);
        if (!run || document.visibilityState !== "visible") return;
        const timing = { start: run.started, end: performance.now(), detail: { run_id: runId, endpoint: run.endpoint } };
        if ((stage === "first" || (stage === "complete" && hasEvidence)) && !run.first) {
          performance.measure("monitor.analysis.first-visible", timing);
          run.first = true;
        }
        if (stage !== "first") {
          performance.measure(`monitor.analysis.${stage}`, timing);
          runs.delete(runId);
        }
      });
    });
    return () => cancelAnimationFrame(frame);
  }, [runId, stage, hasEvidence]);
}
