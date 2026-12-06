import { useMonitoringRefresh, useMonitoringStatus } from "../lib/hooks";
import { fmtDateTime, fmtInterval } from "../lib/format";
import { Button } from "./ui";

export function MonitorStatus({ brandId, dimension }: { brandId?: string; dimension: "marketing" | "sales" }) {
  const { data } = useMonitoringStatus(brandId, dimension);
  const refresh = useMonitoringRefresh();
  const enabled = data?.scheduler?.enabled;
  const interval = data?.scheduler?.interval_seconds;
  const failures = (data?.sources || []).filter((source: any) => ["error", "partial", "blocked", "network", "needs_credential", "unsupported", "profile_only", "rate_limited", "permission_denied", "payment_required"].includes(source.last_status));

  return (
    <div
      className="flex items-center gap-3 px-3 h-9 rounded-md"
      style={{ background: "var(--bg-soft-2)", border: "1px solid var(--hairline)" }}
    >
      <span className="flex items-center gap-1.5 text-[13px] font-medium whitespace-nowrap" style={{ color: "var(--ink)" }}>
        <span className="relative flex h-2 w-2">
          {enabled && (
            <span className="absolute inline-flex h-full w-full rounded-full opacity-60 animate-ping" style={{ background: "var(--accent)" }} />
          )}
          <span className="relative inline-flex h-2 w-2 rounded-full" style={{ background: enabled ? "var(--accent)" : "var(--hairline-strong)" }} />
        </span>
        {enabled ? `定时采集 · 每${fmtInterval(interval)}` : "采集已暂停"}
      </span>
      <span className="text-[12px] whitespace-nowrap hidden sm:inline" style={{ color: "var(--mute)" }}>
        上次 {fmtDateTime(data?.last_run)} · 预计下次 {fmtDateTime(data?.next_run_estimate)}
      </span>
      {failures.length > 0 && <span className="text-[12px] whitespace-nowrap" style={{ color: "var(--warning, #b45309)" }} title={failures.map((source: any) => `${source.name}: ${source.last_error || source.last_status}`).join("\n")}>
        {failures.length} 个数据源异常或受限
      </span>}
      <Button
        size="sm"
        disabled={!brandId || refresh.isPending}
        onClick={() => brandId && refresh.mutate({ brandId, dimension })}
        className="whitespace-nowrap"
      >
        {refresh.isPending ? "刷新中…" : "手动刷新"}
      </Button>
    </div>
  );
}

export function SocialAccountStatus({ brandId, accountNames = {} }: { brandId?: string; accountNames?: Record<string, string> }) {
  const { data } = useMonitoringStatus(brandId, "marketing");
  const accounts = data?.sources?.find((source: any) => source.id === "social_accounts")?.accounts || [];
  const labels: Record<string, string> = { index_empty: "公开索引暂无原帖", awaiting_source: "待公开原帖", worker_pending: "等待独立采集", ok: "采集正常", empty: "暂无新帖", partial: "部分结果未能核对", unsupported: "尚未支持", error: "采集失败", blocked: "访问受限", network: "网络异常", needs_credential: "需要凭证", profile_only: "仅获取主页", rate_limited: "平台限流", permission_denied: "缺少搜索权限", payment_required: "需补充额度" };
  if (!accounts.length) return null;
  const instagram = accounts.filter((account: any) => account.platform === "instagram");
  const errors = instagram.filter((account: any) => account.last_status && !["ok", "empty", "worker_pending"].includes(account.last_status)).length;
  const renderAccount = (account: any) => <div key={account.id} className="rounded-md border px-3 py-2" style={{ borderColor: "var(--hairline)", color: ["ok", "empty"].includes(account.last_status) ? "var(--body)" : "var(--warning, #b45309)" }} title={account.last_error || ""}>
      <span className="font-medium">{account.platform === "instagram" ? accountNames[account.id] || "Instagram" : account.platform === "youtube" ? "YouTube" : account.platform === "linkedin" ? "LinkedIn" : account.platform === "x" ? "X" : account.platform}</span>
      {` · ${labels[account.last_status] || "等待采集"} · ${fmtDateTime(account.last_collect_at)}`}
      <div className="mt-1">{account.latest_post_at ? `最近收录帖文 · ${fmtDateTime(account.latest_post_at)}` : "尚无已收录帖文"}</div>
      {account.last_error && <div className="mt-1 max-w-lg">{account.last_error}</div>}
    </div>;
  return <div className="flex flex-wrap gap-3 text-[12px]" aria-label="社媒账号采集状态">
    {instagram.length > 1 && <details className="rounded-md border px-3 py-2">
      <summary className="cursor-pointer">Instagram · {instagram.length} 个账号{errors > 0 && ` · ${errors} 个异常`}</summary>
      <div className="mt-2 grid gap-2 sm:grid-cols-2">{instagram.map(renderAccount)}</div>
    </details>}
    {accounts.filter((account: any) => instagram.length <= 1 || account.platform !== "instagram").map(renderAccount)}
  </div>;
}
