import { useState } from "react";
import { ExternalLink, RefreshCw, Sparkles } from "lucide-react";
import { useInsightsSummary } from "../lib/hooks";
import { rangeLabel, type TimeRange } from "../lib/timeRange";
import { AsyncProgress, Button } from "./ui";
import { CurrentFinding } from "./CurrentFinding";

type CreatorCase = {
  format: string; title: string; observation: string; value: string; adaptation: string; quote: string;
  source: { title?: string; url?: string; author?: string; platform?: string };
};

function CaseReader({ cases }: { cases: CreatorCase[] }) {
  const [selected, setSelected] = useState(0);
  const item = cases[selected] || cases[0];
  const { source } = item;
  const platforms: Record<string, string> = { youtube: "YouTube", instagram: "Instagram", tiktok: "TikTok", x: "X" };
  const byline = [source.author, platforms[source.platform || ""] || source.platform].filter(Boolean).join(" · ");
  return <div className="mt-5">
    {cases.length > 1 && <div className="mb-5 flex flex-wrap gap-2" role="group" aria-label="选择内容案例">
      {cases.map((entry, i) => <button type="button" key={i} aria-pressed={entry === item}
        className="rounded-md border border-[var(--hairline)] px-3 py-1.5 text-[13px] hover:border-[var(--ink)] aria-pressed:bg-[var(--ink)] aria-pressed:text-[var(--panel)]"
        onClick={() => setSelected(i)}>{entry.format}{cases.filter(c => c.format === entry.format).length > 1 && ` · ${i + 1}`}</button>)}
    </div>}
    <article className="space-y-4 break-words">
      <div>
        {cases.length === 1 && <p className="mb-1 text-[13px] text-[var(--body)]">{item.format}</p>}
        <h3 className="text-xl font-semibold leading-snug">{item.title}</h3>
        <p className="mt-2 max-w-prose text-[14px] leading-7 text-[var(--body)]">{item.observation}</p>
      </div>
      <figure className="rounded-r-md border-l-2 border-[var(--accent)] bg-[var(--bg-soft)] px-4 py-3">
        <blockquote className="text-[14px] leading-relaxed" dir="auto">{item.quote}</blockquote>
        <figcaption className="mt-2 flex flex-wrap items-baseline gap-x-2 text-[12px] text-[var(--body)]">
          {byline && <span>{byline}</span>}
          {source.url && /^https?:\/\//i.test(source.url)
            ? <a href={source.url} target="_blank" rel="noreferrer" title={source.title} className="inline-flex items-center gap-1 text-[var(--accent)] hover:underline">查看原帖<ExternalLink size={12} /></a>
            : source.title}
        </figcaption>
      </figure>
      <dl className="grid gap-4 sm:grid-cols-2 text-[14px] leading-relaxed">
        <div><dt className="mb-1 font-semibold">好在哪里</dt><dd className="text-[var(--body)]">{item.value}</dd></div>
        <div><dt className="mb-1 font-semibold">可以怎么试</dt><dd className="text-[var(--body)]">{item.adaptation}</dd></div>
      </dl>
    </article>
  </div>;
}

export function CreatorContentInsights({ brandId, range }: { brandId?: string; range: TimeRange }) {
  const analysis = useInsightsSummary(brandId, "marketing", "creators", range);
  const { data, generation, isGenerating } = analysis;
  const cases: CreatorCase[] = data?.creator_cases || [];
  const error = analysis.generate.error?.message || analysis.error?.message || analysis.generationError;
  return <section className="min-w-0" aria-label="智能总结">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h2 className="text-lg font-semibold">智能总结</h2>
        <p className="mt-1 text-[13px] text-[var(--body)]">{rangeLabel(range)}{data && ` · 分析了 ${data.record_count} 条内容`}</p>
      </div>
      <div>
        <Button size="sm" variant={data ? "secondary" : "primary"} disabled={!brandId || isGenerating || analysis.isLoading}
          onClick={() => analysis.generate.mutate({ refresh: !!data })}>
          {data ? <RefreshCw size={13} /> : <Sparkles size={13} />}{isGenerating ? "生成中…" : data ? "重新生成" : "智能总结"}
        </Button>
        <AsyncProgress active={isGenerating} label="正在比对达人案例" />
      </div>
    </div>
    {error && <p role="alert" className="mt-3 text-[13px] text-[var(--danger)]">{error}</p>}
    <CurrentFinding generation={generation} complete={!!cases.length} hasEvidence={!!cases.length} />
    {cases.length ? <CaseReader key={JSON.stringify([brandId, range.start_date, range.end_date])} cases={cases} />
      : <p className="mt-4 text-[14px] leading-relaxed text-[var(--body)]" role="status">
        {data ? data.summary : analysis.isLoading ? "正在读取本期洞察…" : isGenerating ? "正在从原帖中挑选有具体做法的案例…" : "分析所选时段的原帖，查看达人怎样讲产品，以及哪些做法值得借鉴。"}
      </p>}
  </section>;
}
