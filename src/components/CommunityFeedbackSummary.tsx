import { Badge } from "./ui";

const attitudes = { positive: "肯定", negative: "不满或故障", neutral: "建议或中性反馈" } as const;
type Attitude = keyof typeof attitudes;
type FeedbackTopic = {
  title: string;
  observation: string;
  insight: string;
  mentions: number;
  counts: Record<Attitude, number>;
  evidence: { title: string; url: string; attitude: Attitude }[];
};

function TopicCard({ topic }: { topic: FeedbackTopic }) {
  return (
    <article className="min-w-0 rounded-lg border border-[var(--hairline)] px-4 py-3">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h4 className="text-[15px] font-semibold text-[var(--ink)]">{topic.title}</h4>
        <span className="text-[12px] text-[var(--body)] tabular-nums">{topic.mentions} 条提及</span>
      </div>
      <div className="mt-2 flex flex-wrap gap-1.5">
        {(Object.keys(attitudes) as Attitude[]).filter(key => topic.counts[key] > 0).map(key => (
          <Badge key={key} tone={key}>{attitudes[key]} {topic.counts[key]}</Badge>
        ))}
      </div>
      {topic.observation && <p className="mt-2 text-[13px] leading-6 text-[var(--body)]">{topic.observation}</p>}
      {topic.insight && <p className="mt-2 rounded-md bg-[var(--bg-soft)] px-3 py-2 text-[13px] leading-6 text-[var(--ink)]">
        <strong className="mr-2 font-semibold">洞察</strong>{topic.insight}
      </p>}
      <details className="mt-2 text-[12px]">
        <summary className="w-fit cursor-pointer text-[var(--mute)]">查看原文依据（{topic.mentions}）</summary>
        <ul className="mt-2 space-y-2">
          {topic.evidence.map((item, i) => <li key={i} className="leading-relaxed break-words">
            <span className="mr-2 text-[var(--mute)]">{attitudes[item.attitude]}</span>
            {item.url ? <a className="text-[var(--accent)] hover:underline" href={item.url} target="_blank" rel="noreferrer">{item.title}</a> : item.title}
          </li>)}
        </ul>
      </details>
    </article>
  );
}

export function CommunityFeedbackSummary({ summary, topics, sampleCount }: {
  summary: string; topics: FeedbackTopic[]; sampleCount: number;
}) {
  const repeated = topics.filter(topic => topic.mentions > 1);
  const individual = topics.filter(topic => topic.mentions === 1);
  return (
    <div className="space-y-4">
      <div>
        <p className="text-[12px] text-[var(--mute)]">本期社群反馈 · 已分析 {sampleCount} 条记录</p>
        <p className="mt-1 max-w-[68ch] text-[16px] font-medium leading-relaxed text-[var(--ink)]">{summary}</p>
      </div>
      <section>
        <h3 className="mb-2 text-[14px] font-semibold text-[var(--ink)]">反复提及的主题</h3>
        {repeated.length ? <div className="grid items-start gap-3 lg:grid-cols-2">
          {repeated.map((topic, i) => <TopicCard key={i} topic={topic} />)}
        </div> : <p className="text-[13px] text-[var(--mute)]">本次样本中未识别出有多条原文支持的共同主题。</p>}
      </section>
      {individual.length > 0 && <section>
        <h3 className="mb-2 text-[14px] font-semibold text-[var(--ink)]">值得关注的单条反馈</h3>
        <div className="grid items-start gap-3 lg:grid-cols-2">
          {individual.map((topic, i) => <TopicCard key={i} topic={topic} />)}
        </div>
      </section>}
    </div>
  );
}
