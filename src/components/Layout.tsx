import { NavLink, useMatch, useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  Briefcase,
  ChartPie,
  ChevronDown,
  Globe,
  LayoutDashboard,
  Megaphone,
  MessageSquare,
  Network,
  Moon,
  Plug,
  Settings,
  ShoppingCart,
  Sun,
  Users,
} from "lucide-react";
import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { loadRange } from "../lib/timeRange";
import { compareOptions, hiringSummaryOptions, marketingOverviewOptions, salesSummaryOptions, sourcesOptions, webMonitorsOptions, useBrands, useSaveSettings, useSettings, useTheme } from "../lib/hooks";
import { BrandIcon } from "./BrandIcon";
import { Badge, Button, Field, Input, Modal, Textarea } from "./ui";

const NAV = [
  { to: "overview", label: "经营总览", icon: LayoutDashboard },
  { to: "sales", label: "销售监控", icon: ShoppingCart },
  { to: "market-share", label: "市占分析", icon: ChartPie },
  { to: "hiring", label: "招聘监控", icon: Briefcase },
  { to: "marketing", label: "营销监控", icon: Megaphone },
  { to: "voice", label: "用户之声", icon: MessageSquare },
  { to: "web", label: "网页快照", icon: Globe },
  { to: "mcp-cli", label: "MCP / CLI 接入", icon: Network },
  { to: "sources", label: "数据源采集", icon: Plug },
];

function BrandSwitcher({ brandId }: { brandId?: string }) {
  const { data: brands = [] } = useBrands();
  const navigate = useNavigate();
  const [open, setOpen] = useState(false);
  const current = brands.find((b) => b.id === brandId);
  return (
    <div className="relative">
      <button
        onClick={() => setOpen((o) => !o)}
        className="inline-flex items-center gap-2 h-9 px-3 rounded-md cursor-pointer"
        style={{ background: "var(--bg-soft)", border: "1px solid var(--hairline-strong)" }}
      >
        <BrandIcon brand={current} />
        <span className="max-w-28 truncate text-[14px] font-medium sm:max-w-none" style={{ color: "var(--ink)" }}>{current?.name || "选择品牌"}</span>
        {current?.is_competitor && <span className="hidden sm:inline"><Badge tone="warning">竞品</Badge></span>}
        <ChevronDown size={14} style={{ color: "var(--mute)" }} />
      </button>
      {open && (
        <>
          <div className="fixed inset-0 z-40" onClick={() => setOpen(false)} />
          <div className="absolute z-50 mt-1 w-64 panel py-1 max-h-80 overflow-auto" style={{ boxShadow: "var(--shadow)" }}>
            {brands.map((b) => (
              <button
                key={b.id}
                onClick={() => {
                  setOpen(false);
                  navigate(`/brand/${b.id}/overview`);
                }}
                className="w-full flex items-center justify-between px-3 py-2 text-[14px] cursor-pointer hover:opacity-80"
                style={{ color: b.id === brandId ? "var(--ink)" : "var(--body)", background: b.id === brandId ? "var(--bg-soft-2)" : "transparent" }}
              >
                <span className="flex min-w-0 items-center gap-2">
                  <BrandIcon brand={b} />
                  <span className="truncate">{b.name}</span>
                </span>
                {b.is_competitor ? <Badge tone="warning">竞品</Badge> : b.is_primary ? <Badge tone="positive">自家</Badge> : null}
              </button>
            ))}
            <div style={{ borderTop: "1px solid var(--hairline)" }} className="mt-1 pt-1">
              <button
                onClick={() => {
                  setOpen(false);
                  navigate("/brands");
                }}
                className="w-full text-left px-3 py-2 text-[13px] cursor-pointer"
                style={{ color: "var(--accent)" }}
              >
                + 管理品牌 / 产品 / 链接
              </button>
            </div>
          </div>
        </>
      )}
    </div>
  );
}

export function SettingsModal({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { data } = useSettings();
  const save = useSaveSettings();
  const [form, setForm] = useState<any>({});
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    if (open && data) {
      setForm({ base_url: data.base_url, model: data.model, app_title: data.app_title, max_tokens: Number(data.max_tokens) || 4096, api_key: "", sellersprite_secret_key: "", youtube_api_key: "", x_bearer_token: "", ensembledata_token: "", meta_access_token: "", linkedin_access_token: "", linkedin_cookie: "" });
      setSaved(false);
      setError("");
    }
  }, [open, data]);
  const set = (k: string, v: any) => { setForm((f: any) => ({ ...f, [k]: v })); setSaved(false); };
  return (
    <Modal open={open} onClose={onClose} title="系统设置">
      <div className="space-y-3">
        <div className="flex items-center gap-2 text-[13px]" style={{ color: "var(--mute)" }}>
          状态：{data?.configured ? <Badge tone="positive">已配置 Token</Badge> : <Badge tone="warning">未配置 Token</Badge>}
          {data?.configured && data?.key_hint && <span style={{ color: "var(--mute)" }}>当前：{data.key_hint}</span>}
        </div>
        <Field label={data?.configured ? "API Key（已保存，留空表示不修改）" : "API Key"}>
          <Input type="password" value={form.api_key || ""} onChange={(e) => set("api_key", e.target.value)} placeholder={data?.configured ? "已保存，如需更换请输入新 Key" : "sk-..."} />
        </Field>
        <Field label="Base URL"><Input value={form.base_url || ""} onChange={(e) => set("base_url", e.target.value)} placeholder="https://agent-api.shuiditech.com/api/v1/messages" /></Field>
        <div className="grid grid-cols-2 gap-3">
          <Field label="模型"><Input value={form.model || ""} onChange={(e) => set("model", e.target.value)} placeholder="claude-opus-4.8" /></Field>
          <Field label="X-WP-Title"><Input value={form.app_title || ""} onChange={(e) => set("app_title", e.target.value)} placeholder="monitor-hub" /></Field>
        </div>
        <Field label="max_tokens"><Input type="number" value={form.max_tokens || 4096} onChange={(e) => set("max_tokens", Number(e.target.value))} /></Field>

        <div className="pt-2" style={{ borderTop: "1px solid var(--hairline)" }}>
          <div className="flex items-center gap-2 text-[13px] mb-2" style={{ color: "var(--mute)" }}>
            卖家精灵 API：{data?.sellersprite_configured ? <Badge tone="positive">已配置</Badge> : <Badge tone="warning">未配置（销售监控将走爬取）</Badge>}
            {data?.sellersprite_configured && data?.sellersprite_key_hint && <span>当前：{data.sellersprite_key_hint}</span>}
          </div>
          <Field label={data?.sellersprite_configured ? "secret-key（已保存，留空表示不修改）" : "secret-key（可选，付费 OpenAPI）"}>
            <Input type="password" value={form.sellersprite_secret_key || ""} onChange={(e) => set("sellersprite_secret_key", e.target.value)} placeholder="配置后 Amazon 销量/排名优先使用卖家精灵" />
          </Field>
        </div>

        <div className="pt-2 space-y-3" style={{ borderTop: "1px solid var(--hairline)" }}>
          <div className="flex items-center gap-2 text-[13px] mb-1" style={{ color: "var(--mute)" }}>
            X API：{data?.x_configured ? <Badge tone="positive">已配置</Badge> : <Badge tone="warning">未配置</Badge>}
            {data?.x_configured && data?.x_key_hint && <span>当前：{data.x_key_hint}</span>}
          </div>
          <Field label={data?.x_configured ? "Bearer Token（已保存，留空表示不修改）" : "Bearer Token"} hint="可选。官方账号和红人关键词默认使用公开索引。配置后可调用 X API 获取近期搜索结果和时间线。">
            <Input type="password" value={form.x_bearer_token || ""} onChange={(e) => set("x_bearer_token", e.target.value)} placeholder="X API Bearer Token" />
          </Field>
          <div className="flex items-center gap-2 text-[13px] mb-1" style={{ color: "var(--mute)" }}>
            Instagram / TikTok 关键词聚合器：{data?.ensembledata_configured ? <Badge tone="positive">已配置</Badge> : <Badge tone="neutral">使用公开索引和主页</Badge>}
            {data?.ensembledata_configured && data?.ensembledata_key_hint && <span>当前：{data.ensembledata_key_hint}</span>}
          </div>
          <Field label={data?.ensembledata_configured ? "Token（已保存，留空表示不修改）" : "Token（关键词/标签自动发现必填）"} hint="配置后 Instagram / TikTok 按品牌词、产品词和 Hashtag 自动搜索；不配置时仅能做有限的公开主页发现，不能视为完整关键词监控。">
            <Input type="password" value={form.ensembledata_token || ""} onChange={(e) => set("ensembledata_token", e.target.value)} placeholder="Ensemble Data Token" />
          </Field>
        </div>

        <div className="pt-2" style={{ borderTop: "1px solid var(--hairline)" }}>
          <div className="flex items-center gap-2 text-[13px] mb-2" style={{ color: "var(--mute)" }}>
            YouTube Data API：{data?.youtube_configured ? <Badge tone="positive">已配置（优先使用）</Badge> : <Badge tone="neutral">未配置（使用公开搜索）</Badge>}
            {data?.youtube_configured && data?.youtube_key_hint && <span>当前：{data.youtube_key_hint}</span>}
          </div>
          <Field label={data?.youtube_configured ? "API key（已保存，留空表示不修改）" : "API key（可选；不填也会每日公开搜索）"}>
            <Input type="password" value={form.youtube_api_key || ""} onChange={(e) => set("youtube_api_key", e.target.value)} placeholder="可选：Google Cloud YouTube Data API v3 key" />
          </Field>
        </div>

        <div className="pt-2" style={{ borderTop: "1px solid var(--hairline)" }}>
          <div className="flex items-center gap-2 text-[13px] mb-1" style={{ color: "var(--mute)" }}>
            Boss 直聘：<Badge tone="positive">使用本机专用浏览器登录</Badge>
          </div>
          <div className="text-[12px]" style={{ color: "var(--mute)" }}>
            在招聘监控页面添加 Boss 公司页或搜索结果 URL 后，首次运行会打开专用浏览器完成登录；之后由每日任务复用登录状态采集。无需填写 Cookie。
          </div>
        </div>

        <div className="pt-2" style={{ borderTop: "1px solid var(--hairline)" }}>
          <div className="flex items-center gap-2 text-[13px] mb-2" style={{ color: "var(--mute)" }}>
            Meta 广告与社媒：{data?.meta_configured ? <Badge tone="positive">已保存令牌</Badge> : <Badge tone="positive">公开页面抓取</Badge>}
            {data?.meta_configured && data?.meta_key_hint && <span>当前：{data.meta_key_hint}</span>}
          </div>
          <Field label={data?.meta_configured ? "Access Token（已保存，留空表示不修改）" : "Access Token（可选，公开页面抓取无需填写）"} hint="广告监控可读取公开广告库。Facebook 主页默认检查公开索引；配置有主页读取权限的凭证后可使用 Graph API。">
            <Input type="password" value={form.meta_access_token || ""} onChange={(e) => set("meta_access_token", e.target.value)} placeholder="Meta Graph API access token" />
          </Field>
          <Field label="Instagram 专业账号 ID（可选）" hint="填写己方已关联 Facebook 公共主页的 Instagram 专业账号数字 ID，并在上方保存具有 Business Discovery 权限的 Meta 用户令牌。公开采集受限时，系统会通过此授权查询目标账号。清空 ID 可关闭。">
            <Input inputMode="numeric" value={form.instagram_actor_id ?? data?.instagram_actor_id ?? ""} onChange={(e) => set("instagram_actor_id", e.target.value.trim())} />
          </Field>
        </div>

        <div className="pt-2" style={{ borderTop: "1px solid var(--hairline)" }}>
          <div className="flex items-center gap-2 text-[13px] mb-2" style={{ color: "var(--mute)" }}>
            LinkedIn Cookie：{data?.linkedin_configured ? <Badge tone="positive">已配置</Badge> : <Badge tone="warning">未配置（职位/员工动态不可采）</Badge>}
            {data?.linkedin_configured && data?.linkedin_key_hint && <span>当前：{data.linkedin_key_hint}</span>}
          </div>
          <Field label={data?.linkedin_posts_configured ? "LinkedIn 公司动态 Access Token（已保存）" : "LinkedIn 公司动态 Access Token"} hint="可选。默认读取公司公开主页；使用官方接口时需要 r_organization_social 和相应的公司授权。">
            <Input type="password" value={form.linkedin_access_token || ""} onChange={(e) => set("linkedin_access_token", e.target.value)} placeholder="LinkedIn OAuth Access Token" />
          </Field>
          <Field label={data?.linkedin_configured ? "Cookie（已保存，留空表示不修改）" : "Cookie（登录 linkedin.com 后从浏览器复制）"} hint="抓取 LinkedIn 个人/员工动态可能违反其服务条款，请自行评估合规与账号风险，仅作最佳努力采集。">
            <Textarea rows={2} value={form.linkedin_cookie || ""} onChange={(e) => set("linkedin_cookie", e.target.value)} placeholder="li_at=…; JSESSIONID=… （会话失效需重新粘贴）" />
          </Field>
        </div>
        {error && <div className="text-[13px] p-2 rounded-md" style={{ background: "var(--danger-soft)", color: "var(--danger)" }}>{error}</div>}
        <div className="flex justify-end items-center gap-2 pt-1">
          {saved && <span className="text-[13px]" style={{ color: "var(--accent)" }}>已保存 ✓</span>}
          <Button onClick={onClose}>关闭</Button>
          <Button
            variant="primary"
            disabled={save.isPending}
            onClick={async () => {
              setError("");
              const payload: any = { ...form };
              if (!payload.api_key) delete payload.api_key;
              if (!payload.sellersprite_secret_key) delete payload.sellersprite_secret_key;
              if (!payload.youtube_api_key) delete payload.youtube_api_key;
              if (!payload.x_bearer_token) delete payload.x_bearer_token;
              if (!payload.ensembledata_token) delete payload.ensembledata_token;
              if (!payload.meta_access_token) delete payload.meta_access_token;
              if (!payload.linkedin_access_token) delete payload.linkedin_access_token;
              if (!payload.linkedin_cookie) delete payload.linkedin_cookie;
              try {
                await save.mutateAsync(payload);
                setForm((f: any) => ({ ...f, api_key: "", sellersprite_secret_key: "", youtube_api_key: "", x_bearer_token: "", ensembledata_token: "", meta_access_token: "", linkedin_access_token: "", linkedin_cookie: "" }));
                setSaved(true);
              } catch (e: any) {
                setError(e?.message || "保存失败");
              }
            }}
          >
            {save.isPending ? "保存中…" : "保存"}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

// Choose once per document so client-side navigation keeps the same logo.
const showVineLogo = Math.random() < 0.5;
const headerLogo = showVineLogo
  ? "/assets/vine-v.png"
  : new URL("../assets/shunteng-logo.webp", import.meta.url).href;

export function Topbar({ brandId }: { brandId?: string }) {
  const { theme, toggle } = useTheme();
  const client = useQueryClient();
  const warmCompare = () => { void client.prefetchQuery(compareOptions(loadRange())); };
  const [settingsOpen, setSettingsOpen] = useState(false);
  return (
    <header
      className="h-14 flex items-center justify-between px-3 sm:px-5 sticky top-0 z-30"
      style={{ background: "var(--bg)", borderBottom: "1px solid var(--hairline)" }}
    >
      <div className="flex items-center gap-3">
        <NavLink to="/" aria-label="顺藤 · Monitor Hub 首页" className="flex shrink-0 items-center cursor-pointer">
          <img src={headerLogo} alt="顺藤" className={showVineLogo ? "size-[2.2rem] sm:size-[2.4rem]" : "h-[1.8rem] w-auto sm:h-8"}
            style={{ filter: !showVineLogo && theme === "dark" ? "invert(1)" : undefined }} />
        </NavLink>
        <BrandSwitcher brandId={brandId} />
      </div>
      <div className="flex items-center gap-2">
        {!brandId && (
          <NavLink to="/mcp-cli" aria-label="MCP / CLI 接入" title="MCP / CLI 接入"
            className="inline-flex items-center gap-1.5 h-9 px-2 rounded-md text-[14px]"
            style={({ isActive }) => ({ background: isActive ? "var(--bg-soft-2)" : "transparent" })}>
            <Network size={15} /><span className="hidden sm:inline">MCP / CLI 接入</span>
          </NavLink>
        )}
        <NavLink
          to="/compare"
          onPointerEnter={warmCompare} onFocus={warmCompare} onPointerDown={warmCompare}
          aria-label="竞品对比"
          className="inline-flex items-center gap-1.5 h-9 px-2 sm:px-3 rounded-md text-[14px] font-medium cursor-pointer"
          style={({ isActive }) => ({ color: isActive ? "var(--ink)" : "var(--body)", background: isActive ? "var(--bg-soft-2)" : "transparent" })}
        >
          <Users size={15} /> <span className="hidden sm:inline">竞品对比</span>
        </NavLink>
        <button onClick={toggle} className="h-9 w-9 grid place-items-center rounded-md cursor-pointer" style={{ border: "1px solid var(--hairline-strong)", color: "var(--body)" }}>
          {theme === "dark" ? <Sun size={15} /> : <Moon size={15} />}
        </button>
        <button onClick={() => setSettingsOpen(true)} title="设置" className="h-9 w-9 grid place-items-center rounded-md cursor-pointer" style={{ color: "var(--mute)" }}>
          <Settings size={15} />
        </button>
      </div>
      <SettingsModal open={settingsOpen} onClose={() => setSettingsOpen(false)} />
    </header>
  );
}

export function Sidebar({ brandId }: { brandId: string }) {
  const client = useQueryClient();
  function warmSection(section: string) {
    const range = loadRange();
    switch (section) {
      case "sales": return client.prefetchQuery(salesSummaryOptions(brandId, undefined, range));
      case "hiring": return client.prefetchQuery(hiringSummaryOptions(brandId, "all", range));
      case "marketing": return client.prefetchQuery(marketingOverviewOptions(brandId, range));
      case "web": return client.prefetchQuery(webMonitorsOptions(brandId));
      case "sources": return client.prefetchQuery(sourcesOptions());
    }
  }
  const marketPage = useMatch("/brand/:brandId/market-share/*");
  const [params] = useSearchParams();
  const country = marketPage && params.get("country");
  return (
    <aside
      className="w-12 sm:w-56 shrink-0 self-start sticky top-14 h-[calc(100vh-3.5rem)] px-1 sm:px-3 py-4"
      style={{ borderRight: "1px solid var(--hairline)" }}
    >
      <nav className="space-y-0.5">
        {NAV.map(({ to, label, icon: Icon }) => (
          <NavLink
            key={to}
            to={{ pathname: `/brand/${brandId}/${to}`, search: to === "market-share" && country ? new URLSearchParams({ country }).toString() : "" }}
            onPointerEnter={() => warmSection(to)}
            onFocus={() => warmSection(to)}
            onPointerDown={() => warmSection(to)}
            aria-label={label}
            title={label}
            className="flex items-center justify-center sm:justify-start gap-2.5 sm:px-3 h-9 rounded-md text-[14px] font-medium transition-colors"
            style={({ isActive }) => ({
              color: isActive ? "var(--ink)" : "var(--body)",
              background: isActive ? "var(--bg-soft-2)" : "transparent",
            })}
          >
            <Icon size={16} /> <span className="hidden sm:inline">{label}</span>
          </NavLink>
        ))}
      </nav>
    </aside>
  );
}

export function Shell({ children, centered = false }: { children: React.ReactNode; centered?: boolean }) {
  const { brandId } = useParams();
  return (
    <div className="min-h-screen flex flex-col" style={{ background: "var(--bg)" }}>
      <Topbar brandId={brandId} />
      <div className={centered ? "flex flex-1 justify-center" : "flex flex-1"}>
        {brandId && <Sidebar brandId={brandId} />}
        <main className="flex-1 min-w-0 p-3 sm:p-6 max-w-[1400px]">{children}</main>
      </div>
    </div>
  );
}
