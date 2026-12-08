import { useEffect, useState } from "react";
import { CurrentFinding } from "../components/CurrentFinding";
import { Link as RouterLink, useParams } from "react-router-dom";
import { TrendChart, Bars, SimpleLine } from "../components/charts";
import { HiringOrgRadar } from "../components/HiringOrgRadar";
import { AsyncProgress, Badge, Button, Card, EmptyState, Field, Input, Modal, SectionTitle, SegmentGroup, Select, Spinner, StatCard, Textarea } from "../components/ui";
import { TimeRangePicker } from "../components/TimeRangePicker";
import {
  useActivities,
  useAnalyzeJd,
  useCatalogMutations,
  useEmployeeHistory,
  useEmployeeImport,
  useEmployeeMonitorSelection,
  useEmployeeMutations,
  useEmployees,
  useEmployeesSync,
  useHiringSummary,
  useHiringSync,
  useJobPostings,
  useLinks,
  usePostingHistory,
  usePostingMutations,
  useSettings,
  useWebMonitors,
} from "../lib/hooks";
import { useTimeRange } from "../lib/timeRange";
import type { HiringWindowPosting, JobPosting, Link, LinkedInEmployee, LinkedInEmployeeImportResult } from "../lib/api";
import { fmtDate, fmtDateTime, fmtNum } from "../lib/format";

const PLATFORM_LABEL: Record<string, string> = {
  ashby: "官网招聘页",
  boss: "Boss 直聘",
  linkedin: "LinkedIn 职位",
  linkedin_people: "LinkedIn 企业员工",
};

const PLATFORM_FILTERS = [
  { value: "all", label: "全部平台" },
  { value: "boss", label: "Boss 直聘" },
  { value: "linkedin", label: "LinkedIn" },
  { value: "ashby", label: "官网招聘页" },
];

const STATUS_FILTERS = [
  { value: "all", label: "全部" },
  { value: "open", label: "在招" },
  { value: "closed", label: "已下线" },
];

export default function Hiring() {
  const { brandId } = useParams();
  const [tab, setTab] = useState<"jobs" | "people">("jobs");
  const [platform, setPlatform] = useState("all");
  const [sourceOpen, setSourceOpen] = useState(false);
  const [windowDetail, setWindowDetail] = useState<"released" | "closed">();

  const [range] = useTimeRange();
  const { data: summary, isLoading } = useHiringSummary(brandId, platform, range);
  const sync = useHiringSync();
  const { data: sources = [] } = useLinks(brandId, "hiring");
  const careerUrls = sources.filter(source => source.platform === "ashby").map(source => source.url?.replace(/\/+$/, ""));
  const { data: monitors = [] } = useWebMonitors(careerUrls.length ? brandId : undefined);

  return (
    <div className="space-y-6">
      <SectionTitle
        title="招聘监控"
        subtitle="监控 Boss 直聘 / LinkedIn 职位与 JD，并以重点人员变化补充判断企业投入方向"
        hint="BOSS 直聘通过本机已登录浏览器每天采集；LinkedIn 职位继续使用设置中的登录 Cookie。抓取 LinkedIn 个人公开页面与动态可能违反其服务条款，请自行评估合规与账号风险。"
        action={
          <div className="flex flex-wrap items-center gap-2">
            <TimeRangePicker />
            <Button onClick={() => brandId && sync.mutate({ brandId })} disabled={sync.isPending}>{sync.isPending ? "同步中…" : careerUrls.length ? "立即同步招聘源" : "立即同步 LinkedIn"}</Button>
            <Button variant="primary" onClick={() => setSourceOpen(true)}>+ 配置采集源</Button>
          </div>
        }
      />

      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        <StatCard label="在招职位" value={fmtNum(summary?.total_open)} tone="accent" />
        <StatCard label="窗口内新增 JD" value={fmtNum(summary?.released_in_window)} onClick={() => setWindowDetail("released")} />
        <StatCard label="窗口内下线" value={fmtNum(summary?.closed_in_window)} onClick={() => setWindowDetail("closed")} />
        <StatCard label="平均在招天数" value={summary?.avg_open_days != null ? `${summary.avg_open_days}天` : "—"} />
      </div>

      {monitors.filter(m => careerUrls.includes(m.url.replace(/\/+$/, ""))).map(m => (
        <Card key={m.id}>
          <SectionTitle title={m.name} subtitle={m.last_error || (m.last_snapshot_at ? `最近快照 · ${fmtDateTime(m.last_snapshot_at)}` : "等待首次页面快照")}
            action={<RouterLink to={`/brand/${brandId}/web?monitor=${m.id}`} className="text-[13px]" style={{ color: "var(--accent)" }}>查看页面变更</RouterLink>} />
          <a href={m.url} target="_blank" rel="noreferrer" className="text-[13px]" style={{ color: "var(--body)" }}>{m.url}</a>
        </Card>
      ))}
      <SegmentGroup
        value={tab}
        options={[{ value: "jobs", label: "职位与 JD" }, { value: "people", label: "重点人员" }]}
        onChange={setTab}
      />

      {tab === "jobs" ? (
        <JobsTab brandId={brandId!} platform={platform} setPlatform={setPlatform} summary={summary} loading={isLoading} range={range} />
      ) : (
        <PeopleTab brandId={brandId!} onConfigureSources={() => setSourceOpen(true)} />
      )}

      <SourceModal open={sourceOpen} onClose={() => setSourceOpen(false)} brandId={brandId!} />
      <HiringWindowModal
        open={!!windowDetail}
        kind={windowDetail || "released"}
        window={summary?.window}
        postings={windowDetail === "closed" ? (summary?.closed_postings || []) : (summary?.released_postings || [])}
        onClose={() => setWindowDetail(undefined)}
      />
    </div>
  );
}

function HiringWindowModal({
  open,
  kind,
  window,
  postings,
  onClose,
}: {
  open: boolean;
  kind: "released" | "closed";
  window?: { start: string; end: string };
  postings: HiringWindowPosting[];
  onClose: () => void;
}) {
  const isReleased = kind === "released";
  const label = isReleased ? "窗口内新增 JD" : "窗口内下线";

  return (
    <Modal open={open} onClose={onClose} title={`${label}（${postings.length}）`} width={900}>
      <div className="space-y-3">
        <div className="text-[12px]" style={{ color: "var(--mute)" }}>
          统计窗口：{window?.start || "—"} 至 {window?.end || "—"} · 按{isReleased ? "上线" : "下线"}时间倒序
        </div>
        {postings.length ? (
          <div className="space-y-2 max-h-[66vh] overflow-y-auto pr-1">
            {postings.map((posting) => (
              <div key={posting.id} className="p-3 rounded-md" style={{ background: "var(--bg-soft-2)", border: "1px solid var(--hairline)" }}>
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[14px] font-medium" style={{ color: "var(--ink)" }}>{posting.title || "未识别职位"}</span>
                      <Badge tone={posting.status === "closed" ? "warning" : "positive"}>{posting.status === "closed" ? "已下线" : "在招"}</Badge>
                      {posting.platform && <Badge tone="neutral">{PLATFORM_LABEL[posting.platform] || posting.platform}</Badge>}
                    </div>
                    <div className="text-[12px] mt-1" style={{ color: "var(--body)" }}>
                      {[posting.department, posting.city].filter(Boolean).join(" · ") || "部门/城市未记录"}
                    </div>
                  </div>
                  {posting.url && <a href={posting.url} target="_blank" rel="noreferrer" className="text-[12px] shrink-0" style={{ color: "var(--accent)" }}>打开职位</a>}
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2 mt-3 text-[12px]" style={{ color: "var(--body)" }}>
                  <div><span style={{ color: "var(--mute)" }}>上线时间：</span>{fmtDateTime(posting.first_seen || posting.posted_at)}</div>
                  <div><span style={{ color: "var(--mute)" }}>下线时间：</span>{fmtDateTime(posting.closed_at)}</div>
                  {posting.last_seen && <div><span style={{ color: "var(--mute)" }}>最近看到：</span>{fmtDateTime(posting.last_seen)}</div>}
                  {posting.refreshed_at && <div><span style={{ color: "var(--mute)" }}>最近刷新：</span>{fmtDateTime(posting.refreshed_at)}</div>}
                </div>
                <div className="mt-3">
                  <div className="text-[12px] font-medium mb-1" style={{ color: "var(--ink)" }}>岗位信息</div>
                  <div className="text-[12px] whitespace-pre-wrap max-h-32 overflow-y-auto" style={{ color: "var(--body)" }}>
                    {posting.jd_text || "未抓取到 JD 正文；可点击“打开职位”查看原页面。"}
                  </div>
                </div>
              </div>
            ))}
          </div>
        ) : (
          <EmptyState title={`窗口内暂无${isReleased ? "新增" : "下线"} JD`} hint="调整时间范围或先同步招聘采集源后再查看。" />
        )}
      </div>
    </Modal>
  );
}

// --------------------------------------------------------------------- jobs tab
function JobsTab({ brandId, platform, setPlatform, summary, loading, range }: { brandId: string; platform: string; setPlatform: (v: string) => void; summary: any; loading: boolean; range: any }) {
  const [status, setStatus] = useState("all");
  const [city, setCity] = useState("");
  const [keyword, setKeyword] = useState("");
  const [pageSize, setPageSize] = useState(50);
  const scope = JSON.stringify([brandId, platform, status, city.trim(), keyword.trim(), pageSize]);
  const [selection, setSelection] = useState({ scope, page: 1 });
  // Reset before querying a changed filter, including external brand/platform changes.
  if (selection.scope !== scope) setSelection({ scope, page: 1 });
  const requestedPage = selection.scope === scope ? selection.page : 1;
  const [detailId, setDetailId] = useState<string | undefined>();
  const postingsQuery = useJobPostings(brandId, platform, status, { page: requestedPage, pageSize, city: city.trim(), q: keyword.trim() });
  const { data: result, isLoading: postingsLoading, isFetching, isError } = postingsQuery;
  const currentPage = result?.page ?? requestedPage;
  const totalPages = result?.total_pages ?? 1;
  const goToPage = (page: number) => setSelection({ scope, page: Math.max(1, Math.min(totalPages, page)) });

  if (loading) return <Spinner />;

  const trend = summary?.trend || [];
  const departments = (summary?.by_department || []).map((d: any) => ({ ...d, label: d.department }));
  const hasTrend = trend.some((t: any) => t.released || t.closed || t.active);

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <Card className="lg:col-span-2">
          <SectionTitle title="JD 释放与在招走势" subtitle="新增/下线 JD 频率与在招岗位数——招到人后岗位下线，指标回落" />
          {hasTrend ? (
            <TrendChart
              data={trend}
              keys={[
                { key: "released", name: "新增 JD", color: "var(--accent)" },
                { key: "active", name: "在招岗位", color: "var(--violet)" },
                { key: "closed", name: "下线", color: "var(--warning)" },
              ]}
            />
          ) : (
            <EmptyState title="暂无招聘时序" hint="配置采集源并采集后展示。BOSS 需要先完成本机浏览器登录；LinkedIn 需在设置中填写 Cookie。" />
          )}
        </Card>
        <Card>
          <SectionTitle title="在招部门分布" />
          {departments.length ? (
            <Bars data={departments} dataKey="count" nameKey="label" name="在招职位" color="var(--accent)" />
          ) : (
            <p className="text-[13px]" style={{ color: "var(--mute)" }}>暂无部门数据</p>
          )}
        </Card>
      </div>

      <BusinessAnalysisCard key={JSON.stringify([brandId, range, platform, status])} brandId={brandId} range={range} platform={platform} status={status} />
      <HiringOrgRadar key={brandId} brandId={brandId} />

      <Card>
        <SectionTitle
          title="职位列表"
          subtitle="每条职位的 JD、状态与变化；点击查看历史与 JD 全文"
          action={
            <div className="flex flex-wrap items-center gap-2">
              <SegmentGroup value={status} options={STATUS_FILTERS} onChange={setStatus} />
              <SegmentGroup value={platform} options={PLATFORM_FILTERS} onChange={setPlatform} />
            </div>
          }
        />
        <div className="flex flex-wrap items-center gap-2 mb-3">
          <Input aria-label="地区筛选" placeholder="地区 / 城市" value={city} onChange={(event) => setCity(event.target.value)} className="max-w-[180px]" />
          <Input aria-label="职位关键词" placeholder="搜索职位、部门或 JD" value={keyword} onChange={(event) => setKeyword(event.target.value)} className="max-w-[260px]" />
        </div>
        {isError ? (
          <EmptyState title="职位加载失败" hint={postingsQuery.error.message} action={<Button onClick={() => postingsQuery.refetch()}>重试</Button>} />
        ) : postingsLoading ? <Spinner /> : <PostingTable postings={result?.postings ?? []} onDetail={setDetailId} />}
        <nav aria-label="职位列表分页" className="flex flex-wrap items-center justify-between gap-3 mt-4 text-[13px]" style={{ color: "var(--body)" }}>
          <span aria-live="polite">{result && !isError ? `共 ${fmtNum(result.total)} 条 · 第 ${currentPage} / ${totalPages} 页` : isError ? "分页数据不可用" : "正在加载职位…"}</span>
          <div className="flex flex-wrap items-center gap-2">
            <Select aria-label="每页职位数" value={pageSize} onChange={(event) => setPageSize(Number(event.target.value))}>
              {[20, 50, 100].map((size) => <option key={size} value={size}>每页 {size} 条</option>)}
            </Select>
            <Button size="sm" disabled={isFetching || isError || !result || currentPage <= 1} onClick={() => goToPage(currentPage - 1)}>上一页</Button>
            <Button size="sm" disabled={isFetching || isError || !result || currentPage >= totalPages} onClick={() => goToPage(currentPage + 1)}>下一页</Button>
            <form className="flex items-center gap-2" onSubmit={(event) => {
              event.preventDefault();
              const page = Number(new FormData(event.currentTarget).get("page"));
              if (Number.isInteger(page)) goToPage(page);
            }}>
              <Input key={`${scope}-${currentPage}`} name="page" aria-label="跳转页码" type="number" min={1} max={totalPages} defaultValue={currentPage} required className="max-w-[80px]" disabled={isFetching || isError || !result || !result.total} />
              <Button type="submit" size="sm" disabled={isFetching || isError || !result || !result.total}>跳转</Button>
            </form>
          </div>
        </nav>
      </Card>

      <PostingDetailModal postingId={detailId} onClose={() => setDetailId(undefined)} />
    </div>
  );
}

function BusinessAnalysisCard({ brandId, range, platform, status }: { brandId: string; range: any; platform: string; status: string }) {
  const { data: settings } = useSettings();
  const analyze = useAnalyzeJd(brandId, range, { platform, status });
  const result = analyze.data;
  const generating = analyze.isGenerating;
  const error = analyze.generate.error?.message || analyze.error?.message || result?.generation?.error;
  const run = () => analyze.generate.mutate({ refresh: true });

  return (
    <Card>
      <SectionTitle
        title="业务动向分析"
        subtitle="用大模型从近期 JD 反推对方内部在推进的业务与团队重点"
        action={
          <div className="flex flex-col items-end">
            <Button onClick={run} disabled={generating || analyze.isLoading || !settings?.configured} title={!settings?.configured ? "请先在设置中配置大模型 Token" : ""}>
              {generating ? "分析中…" : analyze.isLoading ? "读取分析中…" : "生成分析"}
            </Button>
            <AsyncProgress active={generating} label="正在后台分析岗位数据，完成后自动更新" />
          </div>
        }
      />
      {settings && !settings.configured && <p className="text-[13px]" style={{ color: "var(--mute)" }}>未配置大模型 Token，请在右上角设置中填写后再生成。</p>}
      {error && <p className="text-[13px]" style={{ color: "var(--danger)" }}>{error}</p>}
      <CurrentFinding generation={result?.generation} complete={!!result?.summary && result.analysis_status === "complete" && !result.previous_result}
        hasEvidence={!!result?.business_directions?.some((item: { evidence?: string }) => item.evidence)} />
      {result?.summary && (
        <div className="space-y-3 text-[13px]" style={{ color: "var(--body)" }}>
          {result.previous_result && <p className="text-[12px]" style={{ color: "var(--mute)" }}>上次分析{result.generated_at ? ` · ${fmtDateTime(result.generated_at)}` : ""}</p>}
          <p style={{ color: "var(--ink)" }}>{result.summary}</p>
          {result.analysis_status === "fallback" && (
            <p className="text-[12px]" style={{ color: "var(--warning)" }}>
              大模型暂时不可用，当前展示基于岗位数量和部门的确定性统计；稍后可重新生成语义分析。
            </p>
          )}
          {!!result.business_directions?.length && (
            <div>
              <div className="font-medium mb-1" style={{ color: "var(--ink)" }}>推导业务方向</div>
              <div className="space-y-1.5">
                {result.business_directions.map((d: any, i: number) => (
                  <div key={i} className="p-2 rounded-md" style={{ background: "var(--bg-soft-2)" }}>
                    <div className="flex items-center gap-2">
                      <Badge tone="accent">{d.direction}</Badge>
                      {d.job_count ? <span style={{ color: "var(--mute)" }}>{d.job_count} 个岗位</span> : null}
                    </div>
                    {d.evidence && <div className="mt-1" style={{ color: "var(--mute)" }}>{d.evidence}</div>}
                  </div>
                ))}
              </div>
            </div>
          )}
          {!!result.strategic_signals?.length && (
            <div>
              <div className="font-medium mb-1" style={{ color: "var(--ink)" }}>战略信号</div>
              <ul className="list-disc pl-5 space-y-0.5">
                {result.strategic_signals.map((s: string, i: number) => <li key={i}>{s}</li>)}
              </ul>
            </div>
          )}
          {!!result.risks?.length && (
            <div className="text-[12px]" style={{ color: "var(--mute)" }}>
              解读说明：{result.risks.join("；")}
            </div>
          )}
        </div>
      )}
    </Card>
  );
}

function PostingTable({ postings, onDetail }: { postings: JobPosting[]; onDetail: (id: string) => void }) {
  const { remove } = usePostingMutations();
  if (!postings.length) {
    return <EmptyState title="暂无职位" hint="配置 Boss/LinkedIn 采集源并采集后在此展示。" />;
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[13px]">
        <thead>
          <tr style={{ color: "var(--mute)", borderBottom: "1px solid var(--hairline)" }}>
            {["职位", "平台", "部门", "城市", "状态", "首次发现", "变更", ""].map((h) => (
              <th key={h} className="text-left font-medium py-2 px-2 whitespace-nowrap">{h}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {postings.map((p) => {
            const changedToday = (p.latest?.changes?.length || 0) > 0;
            return (
              <tr key={p.id} style={{ borderBottom: "1px solid var(--hairline)", color: "var(--body)" }}>
                <td className="py-2 px-2">
                  <button onClick={() => onDetail(p.id)} className="text-left text-[13px] font-medium truncate block max-w-[280px] cursor-pointer hover:underline" style={{ color: "var(--ink)" }}>
                    {p.title || p.url || "(未抓取标题)"}
                  </button>
                  {p.last_status && p.last_status !== "ok" && <div className="text-[11px]" style={{ color: "var(--mute)" }}>{p.last_status}</div>}
                </td>
                <td className="py-2 px-2 whitespace-nowrap">{PLATFORM_LABEL[p.platform] || p.platform}</td>
                <td className="py-2 px-2 whitespace-nowrap">{p.department || "—"}</td>
                <td className="py-2 px-2 whitespace-nowrap">{p.city || "—"}</td>
                <td className="py-2 px-2">{p.status === "closed" ? <Badge tone="warning">已下线</Badge> : <Badge tone="positive">在招</Badge>}</td>
                <td className="py-2 px-2 whitespace-nowrap">{fmtDate(p.first_seen)}</td>
                <td className="py-2 px-2">{changedToday ? <Badge tone="warning">变更 {p.latest!.changes!.length}</Badge> : p.has_change ? <span className="text-[11px]" style={{ color: "var(--mute)" }}>曾变更</span> : "—"}</td>
                <td className="py-2 px-2 whitespace-nowrap">
                  <button onClick={() => onDetail(p.id)} className="text-[12px] cursor-pointer mr-2" style={{ color: "var(--accent)" }}>详情</button>
                  <button onClick={() => remove.mutate(p.id)} className="text-[12px] cursor-pointer" style={{ color: "var(--mute)" }}>删除</button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function PostingDetailModal({ postingId, onClose }: { postingId?: string; onClose: () => void }) {
  const { data, isLoading } = usePostingHistory(postingId);
  if (!postingId) return null;
  const posting: JobPosting | undefined = data?.posting;
  const snapshots: any[] = data?.snapshots || [];
  const changes: any[] = data?.changes || [];
  const series = snapshots.map((s) => ({ date: s.snapshot_date, open: s.is_open ? 1 : 0 }));

  return (
    <Modal open={!!postingId} onClose={onClose} title={posting?.title || "职位详情"} width={720}>
      {isLoading || !data ? (
        <Spinner />
      ) : (
        <div className="space-y-4">
          <div className="text-[12px]" style={{ color: "var(--mute)" }}>
            {PLATFORM_LABEL[posting?.platform || ""] || posting?.platform}
            {posting?.department ? ` · ${posting.department}` : ""}{posting?.city ? ` · ${posting.city}` : ""} · 数据点 {posting?.data_points}
            {posting?.status === "closed" ? " · 已下线" : " · 在招"}
          </div>
          {posting?.url && <a href={posting.url} target="_blank" rel="noreferrer" className="text-[13px] hover:underline break-all block" style={{ color: "var(--accent)" }}>{posting.url}</a>}

          {series.length > 1 && (
            <div className="rounded-md p-2" style={{ border: "1px solid var(--hairline)" }}>
              <div className="text-[12px] mb-1" style={{ color: "var(--mute)" }}>在招状态时序 (1=在招)</div>
              <SimpleLine data={series} dataKey="open" name="在招" color="var(--violet)" />
            </div>
          )}

          <div>
            <div className="text-[13px] font-medium mb-1" style={{ color: "var(--ink)" }}>JD 全文</div>
            <div className="text-[12px] whitespace-pre-wrap max-h-64 overflow-y-auto p-2 rounded-md" style={{ background: "var(--bg-soft-2)", color: "var(--body)" }}>
              {data.jd_text || "（未抓取到 JD 正文）"}
            </div>
          </div>

          <div>
            <div className="text-[13px] font-medium mb-2" style={{ color: "var(--ink)" }}>变更记录</div>
            {changes.length ? (
              <div className="space-y-2 max-h-48 overflow-y-auto">
                {changes.map((c, i) => (
                  <div key={i} className="text-[12px] p-2 rounded-md" style={{ background: "var(--bg-soft-2)" }}>
                    <span style={{ color: "var(--mute)" }}>{fmtDate(c.date)}</span>
                    {(c.changes || []).map((ch: any, j: number) => (
                      <div key={j} style={{ color: "var(--body)" }}>
                        <span className="font-medium">{ch.field}</span>：<span style={{ color: "var(--mute)" }}>{String(ch.from ?? "—")}</span> → {String(ch.to ?? "—")}
                      </div>
                    ))}
                  </div>
                ))}
              </div>
            ) : (
              <p className="text-[12px]" style={{ color: "var(--mute)" }}>暂无变更记录</p>
            )}
          </div>
        </div>
      )}
    </Modal>
  );
}

// ------------------------------------------------------------------- people tab
function PeopleTab({ brandId, onConfigureSources }: { brandId: string; onConfigureSources: () => void }) {
  const { data: employees = [], isLoading } = useEmployees(brandId);
  const [activityProfile, setActivityProfile] = useState("all");
  const [activityType, setActivityType] = useState("all");
  const [activityKeyword, setActivityKeyword] = useState("");
  const { data: activities = [], refetch: refreshActivities } = useActivities(brandId, undefined, {
    profileIds: activityProfile === "all" ? undefined : [activityProfile],
    activityType,
    keyword: activityKeyword,
    limit: 300,
  });
  const sync = useEmployeesSync();
  const employeeImport = useEmployeeImport();
  const monitorSelection = useEmployeeMonitorSelection();
  const mutations = useEmployeeMutations();
  const [scope, setScope] = useState<"focus" | "all">("focus");
  const [addOpen, setAddOpen] = useState(false);
  const [importOpen, setImportOpen] = useState(false);
  const [importResult, setImportResult] = useState<LinkedInEmployeeImportResult>();
  const [selectedCompanyIds, setSelectedCompanyIds] = useState<Set<string>>(new Set());
  const [importError, setImportError] = useState("");
  const [detailId, setDetailId] = useState<string | undefined>();

  const importCompanyEmployees = async () => {
    setImportError("");
    try {
      const result = await employeeImport.mutateAsync({ brandId });
      setImportResult(result);
      setSelectedCompanyIds(new Set(result.candidates.filter((employee) => employee.monitor).map((employee) => employee.id)));
      setImportOpen(true);
    } catch (err: any) {
      setImportError(err?.message || "企业员工导入失败");
    }
  };

  const saveMonitorSelection = async () => {
    await monitorSelection.mutateAsync({ brandId, profileIds: [...selectedCompanyIds] });
    setImportOpen(false);
    setScope("focus");
  };

  const focusPeople = employees.filter((employee) => employee.monitor);
  const visiblePeople = scope === "focus" ? focusPeople : employees;
  const focusIds = new Set(focusPeople.map((employee) => employee.id));
  const visibleActivities = scope === "focus"
    ? activities.filter((activity) => focusIds.has(activity.profile_id))
    : activities;
  const profileChanges = focusPeople.reduce((sum, employee) => sum + (employee.change_count || 0), 0);
  const seenDates = focusPeople.map((employee) => employee.last_attempt_at).filter((value): value is string => !!value).sort();
  const latestSeen = seenDates.length ? seenDates[seenDates.length - 1] : undefined;
  useEffect(() => {
    if (latestSeen) void refreshActivities();
  }, [latestSeen, refreshActivities]);

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        <StatCard label="重点人员" value={fmtNum(focusPeople.length)} tone="accent" />
        <StatCard label="员工候选池" value={fmtNum(employees.length)} />
        <StatCard label="个人页变更" value={fmtNum(profileChanges)} />
        <StatCard label="最近尝试" value={latestSeen ? fmtDate(latestSeen) : "—"} />
      </div>

      <Card>
        <SectionTitle
          title="重点人员监控"
          subtitle="公司 People 页用于发现候选人；只有标记为重点的人员才会持续采集个人页、头衔变化和公开动态"
          action={
            <div className="flex flex-wrap items-center gap-2">
              <SegmentGroup
                value={scope}
                options={[{ value: "focus", label: "仅重点" }, { value: "all", label: "全部候选" }]}
                onChange={setScope}
              />
              <Button onClick={importCompanyEmployees} disabled={employeeImport.isPending}>{employeeImport.isPending ? "导入中…" : "导入企业员工"}</Button>
              <Button onClick={() => sync.mutate({ brandId })} disabled={sync.isPending}>{sync.isPending ? "采集中…" : "采集重点人员"}</Button>
              <Button variant="primary" onClick={() => setAddOpen(true)}>+ 添加重点人员</Button>
            </div>
          }
        />
        {importError && <p className="text-[12px] mb-3" style={{ color: "var(--danger)" }}>{importError}</p>}
        {isLoading ? (
          <Spinner />
        ) : visiblePeople.length ? (
          <div className="overflow-x-auto">
            <table className="w-full text-[13px]">
              <thead>
                <tr style={{ color: "var(--mute)", borderBottom: "1px solid var(--hairline)" }}>
                  {["人员", "当前身份", "个人页变化", "公开动态", "最近尝试", "最近成功读取资料", "采集状态", ""].map((h) => (
                    <th key={h} className="text-left font-medium py-2 px-2 whitespace-nowrap">{h}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {visiblePeople.map((e) => (
                  <tr key={e.id} style={{ borderBottom: "1px solid var(--hairline)", color: "var(--body)" }}>
                    <td className="py-2 px-2 min-w-[190px]">
                      <button onClick={() => setDetailId(e.id)} className="text-left font-medium cursor-pointer hover:underline" style={{ color: "var(--ink)" }}>
                        {e.name || "未识别姓名"}
                      </button>
                      <div className="text-[11px] mt-0.5" style={{ color: "var(--mute)" }}>
                        {e.source_type === "manual" ? "手动添加" : "公司 People 页发现"}
                      </div>
                    </td>
                    <td className="py-2 px-2 max-w-[300px]">
                      <div className="truncate">{e.title || e.headline || "—"}</div>
                      {e.latest_snapshot?.source_url && <a href={e.latest_snapshot.source_url} target="_blank" rel="noreferrer" className="text-[11px]" style={{ color: "var(--accent)" }}>身份来源</a>}
                      {e.company && <div className="text-[12px]">{e.company}</div>}
                      {e.notes && <div className="text-[11px] truncate mt-0.5" style={{ color: "var(--mute)" }}>{e.notes}</div>}
                    </td>
                    <td className="py-2 px-2">{e.change_count ? <Badge tone="warning">{e.change_count} 次</Badge> : "—"}</td>
                    <td className="py-2 px-2 tabular-nums">{fmtNum(e.activity_count)}</td>
                    <td className="py-2 px-2 whitespace-nowrap">{e.last_attempt_at ? fmtDateTime(e.last_attempt_at) : "待首次采集"}</td>
                    <td className="py-2 px-2 whitespace-nowrap">{e.last_profile_success_at ? fmtDateTime(e.last_profile_success_at) : "暂无"}</td>
                    <td className="py-2 px-2">
                      {e.last_status === "ok" || e.last_status === "partial"
                        ? <Badge tone={e.last_status === "ok" ? "positive" : "warning"}>{e.last_status === "ok" ? "正常" : "部分数据"}</Badge>
                        : e.last_status
                          ? <div><Badge tone="warning">{e.last_status === "blocked" ? "采集受阻" : "采集失败"}</Badge>
                            {e.last_error && <div className="text-[11px] mt-1">{e.last_error}</div>}</div>
                          : <span style={{ color: "var(--mute)" }}>未采集</span>}
                    </td>
                    <td className="py-2 px-2 whitespace-nowrap">
                      <button
                        onClick={() => mutations.update.mutate({ id: e.id, monitor: !e.monitor, status: "active" })}
                        className="text-[12px] px-2 py-1 rounded-md cursor-pointer mr-2"
                        style={e.monitor ? { background: "rgba(0,112,243,0.12)", color: "var(--accent)" } : { color: "var(--mute)", border: "1px solid var(--hairline-strong)" }}
                      >
                        {e.monitor ? "重点监控中" : "设为重点"}
                      </button>
                      <button onClick={() => setDetailId(e.id)} className="text-[12px] cursor-pointer mr-2" style={{ color: "var(--accent)" }}>详情</button>
                      {e.profile_url && <a href={e.profile_url} target="_blank" rel="noreferrer" className="text-[12px] cursor-pointer mr-2" style={{ color: "var(--accent)" }}>主页</a>}
                      <button onClick={() => mutations.remove.mutate(e.id)} className="text-[12px] cursor-pointer" style={{ color: "var(--mute)" }}>删除</button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <EmptyState
            title={scope === "focus" ? "暂无重点人员" : "暂无人员数据"}
            hint="可直接添加 LinkedIn 个人主页；也可配置公司 People 页批量发现候选人，再从名单中标记重点。"
            action={<Button variant="primary" onClick={() => setAddOpen(true)}>添加重点人员</Button>}
          />
        )}
      </Card>

      <Card>
        <SectionTitle
          title="重点人员信号 Feed"
          subtitle="整合个人页职位/头衔变化与 LinkedIn 公开动态，作为招聘趋势的补充证据"
          action={
            <div className="flex flex-wrap items-center gap-2">
              <Select value={activityProfile} onChange={(event) => setActivityProfile(event.target.value)}>
                <option value="all">全部人员</option>
                {focusPeople.map((person) => <option key={person.id} value={person.id}>{person.name || person.external_id || "未识别姓名"}</option>)}
              </Select>
              <Select value={activityType} onChange={(event) => setActivityType(event.target.value)}>
                <option value="all">全部动态</option>
                <option value="post">公开动态</option>
                <option value="profile_change">个人页变更</option>
              </Select>
              <Input value={activityKeyword} onChange={(event) => setActivityKeyword(event.target.value)} placeholder="搜索动态内容" className="w-[170px]" />
            </div>
          }
        />
        {visibleActivities.length ? (
          <div className="space-y-2 max-h-[480px] overflow-y-auto">
            {visibleActivities.map((a) => (
              <div key={a.id} className="p-3 rounded-md" style={{ background: "var(--bg-soft-2)" }}>
                <div className="flex items-center justify-between gap-2 mb-1">
                  <div className="flex items-center gap-2">
                    <span className="text-[13px] font-medium" style={{ color: "var(--ink)" }}>{a.profile_name || "人员"}</span>
                    <Badge tone={a.activity_type === "profile_change" ? "warning" : "neutral"}>{a.activity_type === "profile_change" ? "个人页变更" : "公开动态"}</Badge>
                  </div>
                  <span className="text-[11px]" style={{ color: "var(--mute)" }}>{a.posted_at ? fmtDateTime(a.posted_at) : fmtDateTime(a.created_at)}</span>
                </div>
                <p className="text-[13px]" style={{ color: "var(--body)" }}>{a.text}</p>
                {a.url && <a href={a.url} target="_blank" rel="noreferrer" className="text-[11px] cursor-pointer" style={{ color: "var(--accent)" }}>查看</a>}
              </div>
            ))}
          </div>
        ) : (
          <EmptyState title="暂无人员信号" hint="首次采集后会在这里展示个人页变化和公开动态；LinkedIn 抓取为最佳努力，可能受 Cookie 或风控影响。" />
        )}
      </Card>

      <AddFocusPersonModal open={addOpen} onClose={() => setAddOpen(false)} brandId={brandId} />
      <EmployeeImportModal
        open={importOpen}
        onClose={() => setImportOpen(false)}
        onConfigureSources={() => { setImportOpen(false); onConfigureSources(); }}
        result={importResult}
        selectedIds={selectedCompanyIds}
        setSelectedIds={setSelectedCompanyIds}
        onSave={saveMonitorSelection}
        saving={monitorSelection.isPending}
      />
      <PersonDetailModal profileId={detailId} onClose={() => setDetailId(undefined)} />
    </div>
  );
}

function EmployeeImportModal({
  open,
  onClose,
  onConfigureSources,
  result,
  selectedIds,
  setSelectedIds,
  onSave,
  saving,
}: {
  open: boolean;
  onClose: () => void;
  onConfigureSources: () => void;
  result?: LinkedInEmployeeImportResult;
  selectedIds: Set<string>;
  setSelectedIds: (value: Set<string>) => void;
  onSave: () => Promise<void>;
  saving: boolean;
}) {
  const [search, setSearch] = useState("");
  const candidates = result?.candidates || [];
  const query = search.trim().toLowerCase();
  const visible = query
    ? candidates.filter((employee) => `${employee.name || ""} ${employee.title || ""} ${employee.headline || ""} ${employee.external_id || ""}`.toLowerCase().includes(query))
    : candidates;
  const allVisibleSelected = visible.length > 0 && visible.every((employee) => selectedIds.has(employee.id));

  const toggle = (id: string) => {
    const next = new Set(selectedIds);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setSelectedIds(next);
  };

  const toggleVisible = () => {
    const next = new Set(selectedIds);
    visible.forEach((employee) => allVisibleSelected ? next.delete(employee.id) : next.add(employee.id));
    setSelectedIds(next);
  };

  return (
    <Modal open={open} onClose={onClose} title="导入 LinkedIn 企业员工" width={760}>
      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="text-[13px]" style={{ color: "var(--body)" }}>
            本次页面发现 <span className="font-medium" style={{ color: "var(--ink)" }}>{result?.profiles || 0}</span> 人，候选池共 {candidates.length} 人；已选择 {selectedIds.size} 人进入重点监控。
          </div>
          <Input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="搜索姓名或职位" className="max-w-[240px]" />
        </div>

        {result?.links === 0 && (
          <div className="p-3 rounded-md flex items-center justify-between gap-3" style={{ background: "var(--warning-soft)", color: "var(--body)" }}>
            <span className="text-[12px]">当前品牌还没有启用 LinkedIn 公司 People 页面采集源。</span>
            <Button size="sm" onClick={onConfigureSources}>配置 People 页面</Button>
          </div>
        )}
        {!!result?.errors && (
          <p className="text-[12px]" style={{ color: "var(--warning)" }}>有 {result.errors} 个采集源读取失败，请检查 LinkedIn Cookie、People 页面 URL 或访问状态。</p>
        )}
        {result?.configured === false && (
          <div className="p-3 rounded-md" style={{ background: "var(--warning-soft)", color: "var(--body)" }}>
            <p className="text-[12px] font-medium" style={{ color: "var(--ink)" }}>LinkedIn Cookie 未配置</p>
            <p className="text-[12px] mt-1">当前 People 页面会被重定向到登录页，因此无法发现员工。请在设置中填写 LinkedIn Cookie 后重试。</p>
          </div>
        )}
        {!!result?.error_messages?.length && result.configured !== false && (
          <p className="text-[12px]" style={{ color: "var(--warning)" }}>{result.error_messages[0]}</p>
        )}

        {candidates.length ? (
          <div className="rounded-md overflow-hidden" style={{ border: "1px solid var(--hairline-strong)" }}>
            <div className="flex items-center justify-between px-3 py-2" style={{ background: "var(--bg-soft-2)", borderBottom: "1px solid var(--hairline)" }}>
              <label className="flex items-center gap-2 text-[12px] cursor-pointer" style={{ color: "var(--body)" }}>
                <input type="checkbox" checked={allVisibleSelected} onChange={toggleVisible} />
                {allVisibleSelected ? "取消当前结果" : "选择当前结果"}
              </label>
              <span className="text-[11px]" style={{ color: "var(--mute)" }}>只会批量调整公司 People 页发现的员工</span>
            </div>
            <div className="max-h-[420px] overflow-y-auto">
              {visible.map((employee) => (
                <div key={employee.id} className="flex items-center gap-3 px-3 py-2.5" style={{ borderBottom: "1px solid var(--hairline)" }}>
                  <input
                    type="checkbox"
                    aria-label={`选择 ${employee.name || employee.external_id || "员工"}`}
                    checked={selectedIds.has(employee.id)}
                    onChange={() => toggle(employee.id)}
                  />
                  {employee.avatar_url ? <img src={employee.avatar_url} alt="" className="w-9 h-9 rounded-full object-cover shrink-0" /> : <div className="w-9 h-9 rounded-full shrink-0 flex items-center justify-center text-[12px]" style={{ background: "var(--bg-soft-2)", color: "var(--mute)" }}>{(employee.name || employee.external_id || "?").slice(0, 1).toUpperCase()}</div>}
                  <div className="min-w-0 flex-1">
                    <div className="text-[13px] font-medium truncate" style={{ color: "var(--ink)" }}>{employee.name || employee.external_id || "未识别姓名"}</div>
                    <div className="text-[12px] truncate" style={{ color: "var(--mute)" }}>{employee.title || employee.headline || employee.profile_url || "LinkedIn 员工候选"}</div>
                  </div>
                  {employee.profile_url && <a href={employee.profile_url} onClick={(event) => event.stopPropagation()} target="_blank" rel="noreferrer" className="text-[12px]" style={{ color: "var(--accent)" }}>主页</a>}
                </div>
              ))}
              {!visible.length && <div className="p-6 text-center text-[13px]" style={{ color: "var(--mute)" }}>没有匹配的员工</div>}
            </div>
          </div>
        ) : (
          <EmptyState title="暂未导入员工" hint="请先配置并启用 LinkedIn 公司 /people/ 页面；如果已经配置，检查登录 Cookie 或页面是否触发安全验证。" />
        )}

        <div className="flex justify-end gap-2">
          <Button onClick={onClose}>取消</Button>
          <Button variant="primary" onClick={onSave} disabled={saving || !candidates.length}>{saving ? "保存中…" : `保存选择（${selectedIds.size}）`}</Button>
        </div>
      </div>
    </Modal>
  );
}

function AddFocusPersonModal({ open, onClose, brandId }: { open: boolean; onClose: () => void; brandId: string }) {
  const { add } = useEmployeeMutations();
  const [form, setForm] = useState({ profile_url: "", name: "", title: "", notes: "" });
  const [error, setError] = useState("");

  const save = async () => {
    setError("");
    try {
      await add.mutateAsync({ brand_id: brandId, ...form, monitor: true });
      setForm({ profile_url: "", name: "", title: "", notes: "" });
      onClose();
    } catch (err: any) {
      setError(err?.message || "添加失败");
    }
  };

  return (
    <Modal open={open} onClose={onClose} title="添加重点人员" width={600}>
      <div className="space-y-3">
        <Field label="LinkedIn 个人主页" hint="目前只支持 linkedin.com/in/... 形式的公开个人页。">
          <Input value={form.profile_url} onChange={(e) => setForm({ ...form, profile_url: e.target.value })} placeholder="https://www.linkedin.com/in/..." />
        </Field>
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <Field label="姓名（可选）"><Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} /></Field>
          <Field label="当前职位（可选）"><Input value={form.title} onChange={(e) => setForm({ ...form, title: e.target.value })} /></Field>
        </div>
        <Field label="关注原因 / 备注（可选）"><Textarea rows={3} value={form.notes} onChange={(e) => setForm({ ...form, notes: e.target.value })} placeholder="例如：AI 团队负责人、近期加入竞品、核心销售负责人" /></Field>
        {error && <p className="text-[12px]" style={{ color: "var(--danger)" }}>{error}</p>}
        <div className="flex justify-end gap-2">
          <Button onClick={onClose}>取消</Button>
          <Button variant="primary" onClick={save} disabled={!form.profile_url || add.isPending}>{add.isPending ? "添加中…" : "添加并监控"}</Button>
        </div>
      </div>
    </Modal>
  );
}

function PersonDetailModal({ profileId, onClose }: { profileId?: string; onClose: () => void }) {
  const { data, isLoading } = useEmployeeHistory(profileId);
  if (!profileId) return null;
  const profile: LinkedInEmployee | undefined = data?.profile;
  const snapshots: any[] = data?.snapshots || [];
  const activities: any[] = data?.activities || [];

  return (
    <Modal open={!!profileId} onClose={onClose} title={profile?.name || "重点人员详情"} width={720}>
      {isLoading || !data ? <Spinner /> : (
        <div className="space-y-4">
          <div>
            <div className="text-[15px] font-medium" style={{ color: "var(--ink)" }}>{profile?.title || profile?.headline || "未识别当前职位"}</div>
            {profile?.company && <div className="text-[13px]">{profile.company}</div>}
            {profile?.notes && <div className="text-[13px] mt-1" style={{ color: "var(--body)" }}>{profile.notes}</div>}
            <div className="text-[12px] mt-2" style={{ color: "var(--mute)" }}>
              {profile?.snapshot_count || 0} 个个人页快照 · {profile?.change_count || 0} 次变化 · {profile?.activity_count || 0} 条公开动态
            </div>
            {profile?.profile_url && <a href={profile.profile_url} target="_blank" rel="noreferrer" className="text-[12px] mt-1 inline-block" style={{ color: "var(--accent)" }}>打开 LinkedIn 主页</a>}
          </div>

          <div>
            <div className="text-[13px] font-medium mb-2" style={{ color: "var(--ink)" }}>个人页变化</div>
            {snapshots.some((snapshot) => snapshot.changes?.length) ? (
              <div className="space-y-2 max-h-56 overflow-y-auto">
                {snapshots.filter((snapshot) => snapshot.changes?.length).map((snapshot) => (
                  <div key={snapshot.id} className="p-2 rounded-md text-[12px]" style={{ background: "var(--bg-soft-2)" }}>
                    <div style={{ color: "var(--mute)" }}>{fmtDate(snapshot.snapshot_date)}</div>
                    {snapshot.changes.map((change: any, index: number) => (
                      <div key={index} style={{ color: "var(--body)" }}>
                        <span className="font-medium">{change.field === "company" ? "公司" : "职位"}</span>：{String(change.from || "—")} → {String(change.to || "—")}
                      </div>
                    ))}
                  </div>
                ))}
              </div>
            ) : <p className="text-[12px]" style={{ color: "var(--mute)" }}>暂无个人页变化</p>}
          </div>

          <div>
            <div className="text-[13px] font-medium mb-2" style={{ color: "var(--ink)" }}>最近信号</div>
            {activities.length ? (
              <div className="space-y-2 max-h-64 overflow-y-auto">
                {activities.map((activity) => (
                  <div key={activity.id} className="p-2 rounded-md text-[12px]" style={{ background: "var(--bg-soft-2)" }}>
                    <div className="flex justify-between gap-2 mb-1">
                      <Badge tone={activity.activity_type === "profile_change" ? "warning" : "neutral"}>{activity.activity_type === "profile_change" ? "个人页变更" : "公开动态"}</Badge>
                      <span style={{ color: "var(--mute)" }}>{fmtDateTime(activity.posted_at || activity.created_at)}</span>
                    </div>
                    <div style={{ color: "var(--body)" }}>{activity.text}</div>
                    {activity.url && <a href={activity.url} target="_blank" rel="noreferrer">查看来源</a>}
                  </div>
                ))}
              </div>
            ) : <p className="text-[12px]" style={{ color: "var(--mute)" }}>暂无公开动态</p>}
          </div>
        </div>
      )}
    </Modal>
  );
}

// ---------------------------------------------------------------- source modal
function SourceModal({ open, onClose, brandId }: { open: boolean; onClose: () => void; brandId: string }) {
  const { data: links = [] } = useLinks(brandId, "hiring");
  const { addLink, delLink } = useCatalogMutations();
  const [form, setForm] = useState<any>({ platform: "boss" });
  const set = (k: string, v: any) => setForm((f: any) => ({ ...f, [k]: v }));

  const save = async () => {
    if (!form.url) return;
    await addLink.mutateAsync({ brand_id: brandId, dimension: "hiring", channel: form.platform, platform: form.platform, url: form.url, label: form.label });
    setForm({ platform: "boss" });
  };

  return (
    <Modal open={open} onClose={onClose} title="配置招聘采集源" width={640}>
      <div className="space-y-4">
        <div className="flex items-center justify-between gap-3 p-3 rounded-md" style={{ background: "var(--bg-soft-2)", border: "1px solid var(--hairline)" }}>
          <div>
            <div className="text-[13px] font-medium" style={{ color: "var(--ink)" }}>BOSS 使用本机已登录浏览器每日采集</div>
            <div className="text-[12px] mt-0.5" style={{ color: "var(--mute)" }}>首次需在专用浏览器中人工登录；浏览器助手仍可用于手动补采当前页面。</div>
          </div>
          <a
            href="/api/hiring/browser-helper.zip"
            download="monitor-hiring-capture.zip"
            className="h-9 px-3.5 rounded-md inline-flex items-center justify-center text-[13px] font-medium shrink-0"
            style={{ background: "var(--ink)", color: "var(--bg)" }}
          >
            下载助手
          </a>
        </div>
        <div className="grid grid-cols-1 gap-3">
          <Field label="平台">
            <Select value={form.platform} onChange={(e) => set("platform", e.target.value)} className="w-full">
              <option value="boss">Boss 直聘（公司页 / 搜索结果 URL）</option>
              <option value="linkedin">LinkedIn 职位（公司 Jobs 页 URL）</option>
              <option value="linkedin_people">LinkedIn 员工（公司 People 页 URL）</option>
            </Select>
          </Field>
          <Field label="URL" hint="Boss 公司主页/搜索结果页；LinkedIn 公司 /jobs/ 或 /people/ 页。">
            <Input value={form.url || ""} onChange={(e) => set("url", e.target.value)} placeholder="https://www.zhipin.com/gongsi/... 或 https://www.linkedin.com/company/.../jobs/" />
          </Field>
          <Field label="备注（可选）"><Input value={form.label || ""} onChange={(e) => set("label", e.target.value)} /></Field>
        </div>
        <div className="flex justify-end">
          <Button variant="primary" onClick={save} disabled={addLink.isPending || !form.url}>{addLink.isPending ? "保存中…" : "添加采集源"}</Button>
        </div>

        <div style={{ borderTop: "1px solid var(--hairline)" }} className="pt-3">
          <div className="text-[13px] font-medium mb-2" style={{ color: "var(--ink)" }}>已配置采集源</div>
          {links.length ? (
            <div className="space-y-1.5">
              {(links as Link[]).map((l) => (
                <div key={l.id} className="flex items-center justify-between gap-2 p-2 rounded-md text-[13px]" style={{ background: "var(--bg-soft-2)" }}>
                  <div className="min-w-0">
                    <Badge tone="accent">{PLATFORM_LABEL[l.platform || l.channel] || l.platform || l.channel}</Badge>
                    <span className="ml-2 break-all" style={{ color: "var(--body)" }}>{l.label || l.url}</span>
                    {l.last_status && l.last_status !== "ok" && <span className="ml-2 text-[11px]" style={{ color: "var(--warning)" }}>{l.last_status}</span>}
                  </div>
                  <button onClick={() => delLink.mutate(l.id)} className="text-[12px] cursor-pointer shrink-0" style={{ color: "var(--mute)" }}>删除</button>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-[13px]" style={{ color: "var(--mute)" }}>暂无采集源</p>
          )}
        </div>
      </div>
    </Modal>
  );
}
