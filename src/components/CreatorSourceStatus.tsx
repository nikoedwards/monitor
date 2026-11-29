import { useMonitoringStatus } from "../lib/hooks";
import { fmtDateTime } from "../lib/format";

const LABELS: Record<string, string> = {
  youtube_search: "YouTube",
  tiktok_listening: "TikTok",
  instagram_listening: "Instagram",
  x_search: "X",
};

const STATUS_LABELS: Record<string, string> = {
  ok: "正常",
  empty: "窗口内无匹配内容",
  error: "失败",
  partial: "采集受限",
  profile_only: "仅获取主页",
  index_limited: "已采集部分索引结果",
  index_empty: "公开索引无匹配",
  rate_limited: "平台限流",
  permission_denied: "缺少搜索权限",
  payment_required: "需补充额度",
  needs_credential: "需配置",
  skipped: "跳过",
};

const PLATFORM_LABELS: Record<string, string> = {
  youtube_search: "YouTube",
  tiktok_listening: "TikTok",
  instagram_listening: "Instagram",
  x_search: "X",
};

export function CreatorSourceStatus({ brandId }: { brandId?: string }) {
  const { data } = useMonitoringStatus(brandId, "marketing");
  const sources = (data?.sources || []).filter((source: any) => source.category === "creators");
  if (!sources.length) return null;

  return (
    <div className="flex flex-wrap items-center gap-2 text-[11px]" style={{ color: "var(--mute)" }}>
      {sources.filter((source: any) => LABELS[source.id]).map((source: any) => {
        const status = source.status === "needs_credential" ? source.status : source.last_status || source.status;
        const tone = status === "empty" ? "var(--mute)" : status === "ok" ? "var(--accent)" : status === "error" ? "var(--danger)" : "var(--warning)";
        const lastRun = source.last_collect_at ? fmtDateTime(source.last_collect_at) : "尚未采集";
        const nextRun = source.next_collect_at ? fmtDateTime(source.next_collect_at) : "待安排";
        const itemCount = Number(source.item_count || 0);
        const resultLabel = `累计 ${itemCount} 条`;
        const detail = status === "needs_credential" && source.id === "x_search"
          ? "请在系统设置中配置具有近期帖子搜索权限的 X Bearer Token。"
          : source.last_error;
        return (
          <span key={source.id} title={detail || `${LABELS[source.id]}：上次 ${lastRun}，下次 ${nextRun}，${resultLabel}`}>
            <span className="font-medium" style={{ color: "var(--body)" }}>{PLATFORM_LABELS[source.id] || LABELS[source.id]}</span>{" "}
            <span style={{ color: tone }}>{STATUS_LABELS[status] || "待采集"}</span>
            {` · ${resultLabel} · ${lastRun}`}
          </span>
        );
      })}
      <span>每日采集 · 趋势按视频发布时间统计，采集成功但当天无新发布内容时当天仍为 0</span>
    </div>
  );
}
