import { savedRunCompleted, useAnalysisCompletion, type AnalysisGeneration } from "./analysisCompletion";
import { useEffect, useState } from "react";
import { queryOptions, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  ApiError,
  api,
  qs,
  type Brand,
  type CommunityPostSummary,
  type HiringStrategicSignals,
  type Link,
  type MarketObservationsResponse,
  type MarketShareGrowthResponse,
  type MarketShareModelKey,
  type MarketShareResponse,
  type MarketShareTrendResponse,
  type Product,
  type RecordItem,
  type SalesMetric,
  type SalesChangeLog,
  type Source,
  type VocAction,
  type WebMonitor,
  type WebAiAnalysis,
  type WebSnapshot,
  type WebSummary,
  type MarketingAd,
  type MarketingAdsSummary,
} from "./api";
import { rangeParams, type TimeRange } from "./timeRange";
import { persistentTaskKey, usePersistentTaskMutation } from "./persistentTask";

// ---------------------------------------------------------------- brands
export function useBrands() {
  return useQuery({
    queryKey: ["brands"],
    queryFn: () => api.get<{ brands: Brand[] }>("/api/brands").then((d) => d.brands),
  });
}

export function useBrandMutations() {
  const qc = useQueryClient();
  const invalidate = () => qc.invalidateQueries({ queryKey: ["brands"] });
  return {
    create: useMutation({ mutationFn: (b: Partial<Brand>) => api.post<Brand>("/api/brands", b), onSuccess: invalidate }),
    update: useMutation({
      mutationFn: ({ id, ...b }: Partial<Brand> & { id: string }) => api.put<Brand>(`/api/brands/${id}`, b),
      onSuccess: invalidate,
    }),
    remove: useMutation({ mutationFn: (id: string) => api.del(`/api/brands/${id}`), onSuccess: invalidate }),
    analyze: useMutation({ mutationFn: (url: string) => api.post<Partial<Brand>>("/api/brands/analyze", { url }) }),
  };
}

// ---------------------------------------------------------------- products / links
export function useProducts(brandId?: string) {
  return useQuery({
    queryKey: ["products", brandId],
    queryFn: () => api.get<{ products: Product[] }>(`/api/brands/${brandId}/products`).then((d) => d.products),
    enabled: !!brandId,
  });
}

export function useLinks(brandId?: string, dimension?: string, channel?: string) {
  return useQuery({
    queryKey: ["links", brandId, dimension, channel],
    queryFn: () => api.get<{ links: Link[] }>(`/api/links${qs({ brand_id: brandId, dimension, channel })}`).then((d) => d.links),
    refetchInterval: (query) => query.state.data?.some((link) => link.next_retry_at) ? 60_000 : false,
    enabled: !!brandId,
  });
}

export function useCatalogMutations() {
  const qc = useQueryClient();
  return {
    addProduct: useMutation({
      mutationFn: (p: Partial<Product>) => api.post<Product>("/api/products", p),
      onSuccess: () => qc.invalidateQueries({ queryKey: ["products"] }),
    }),
    delProduct: useMutation({
      mutationFn: (id: string) => api.del(`/api/products/${id}`),
      onSuccess: () => qc.invalidateQueries({ queryKey: ["products"] }),
    }),
    addLink: useMutation({
      mutationFn: (l: Partial<Link>) => api.post<Link>("/api/links", l),
      onSuccess: () => qc.invalidateQueries({ queryKey: ["links"] }),
    }),
    updateLink: useMutation({
      mutationFn: ({ id, ...l }: Partial<Link> & { id: string }) => api.put<Link>(`/api/links/${id}`, l),
      onSuccess: () => qc.invalidateQueries({ queryKey: ["links"] }),
    }),
    delLink: useMutation({
      mutationFn: (id: string) => api.del(`/api/links/${id}`),
      onSuccess: () => qc.invalidateQueries({ queryKey: ["links"] }),
    }),
  };
}

// ---------------------------------------------------------------- settings / AI
export function useSettings() {
  return useQuery({ queryKey: ["settings"], queryFn: () => api.get<import("./api").LlmSettings>("/api/settings") });
}

export function useSaveSettings() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (s: Record<string, unknown>) => api.put("/api/settings", s),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["settings"] }),
  });
}

export function useAiDraft() {
  return useMutation({
    mutationFn: (keyword: string) => api.post<{ draft: import("./api").BrandDraft }>("/api/brands/ai-draft", { keyword }).then((d) => d.draft),
  });
}

export function useCreateFromDraft() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (payload: Record<string, unknown>) => api.post("/api/brands/from-draft", payload),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["brands"] }),
  });
}

// ---------------------------------------------------------------- records
export function useRecords(filters: Record<string, unknown>, enabled = true) {
  return useQuery({
    queryKey: ["records", filters],
    queryFn: () => api.get<{ records: RecordItem[] }>(`/api/records${qs(filters)}`).then((d) => d.records),
    enabled,
    refetchInterval: filters.reddit_review_queue ? 60_000 : filters.relevance_status ? 10000 : false,
  });
}

// ---------------------------------------------------------------- overview / compare
export function useOverview(brandId?: string, range?: TimeRange, marketBrandIds?: string[]) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["overview", brandId, rp, marketBrandIds],
    queryFn: () => api.get<any>(`/api/overview${qs({ brand_id: brandId, market_brand_ids: marketBrandIds?.join(","), ...rp })}`),
    enabled: !!brandId,
  });
}

export type ExecutiveSummaryResult = {
  mode?: "ai" | "fallback";
  analysis_run_id?: string;
  deep_insights?: { title: string; evidence?: unknown[] }[];
  priority_alerts?: { title: string; evidence?: unknown[] }[];
  summary?: string;
  summary_notice?: string;
  strategies?: {
    title: string;
    change: string;
    hypothesis: string;
    alternative: string;
    check: string;
    evidence: { text: string; excerpt?: string; url?: string }[];
  }[];
  findings?: {
    title: string;
    evidence: { text: string; excerpt?: string; url?: string }[];
    hypothesis: string;
    check: string;
  }[];
  yesterday?: { date?: string };
  range?: { start?: string; end?: string; previous_start?: string; previous_end?: string; earlier_start?: string; earlier_end?: string };
  yesterday_summary?: string;
  highlights?: { domain?: string; severity?: string; title?: string; detail?: string }[];
  focus?: { action?: string; reason?: string }[];
  caveats?: string[];
};

type OverviewSummaryResponse = ExecutiveSummaryResult & {
  generation?: AnalysisGeneration;
};

type OverviewSummaryState = OverviewSummaryResponse & { pollingSince?: number; takingLonger?: boolean };

export function useOverviewSummary(brandId?: string, range?: TimeRange, marketBrandIds?: string[]) {
  return useExecutiveSummary("overview", brandId, range, marketBrandIds);
}

function useExecutiveSummary(scope: "overview" | "marketing/overview", brandId?: string, range?: TimeRange, marketBrandIds?: string[]) {
  const rp = rangeParams(range);
  const client = useQueryClient();
  const queryKey = [scope, "executive-summary", brandId, rp, marketBrandIds];
  const params = { brand_id: brandId, market_brand_ids: marketBrandIds?.join(","), ...rp, background: true };
  const read = (options: { refresh?: boolean; cached_only?: boolean } = {}) =>
    api.get<OverviewSummaryResponse>(`/api/${scope}/summary${qs({ ...params, ...options })}`);
  const query = useQuery<OverviewSummaryState>({
    queryKey,
    queryFn: async (): Promise<OverviewSummaryState> => {
      const previous = client.getQueryData<OverviewSummaryState>(queryKey);
      const polling = previous?.generation?.status === "running";
      const next = await read({ cached_only: polling || range?.preset !== "7d" });
      if (polling && !next.generation) {
        if (savedRunCompleted(previous?.generation, next.analysis_run_id)) {
          return { ...next, generation: { ...previous.generation, status: "completed" } };
        }
        return { ...previous, ...next, generation: { ...previous.generation, status: "failed", error: "后台生成已中断，请重试。" } };
      }
      const pollingSince = next.generation?.status === "running" ? previous?.pollingSince ?? Date.now() : undefined;
      return { ...next, pollingSince, takingLonger: pollingSince != null && Date.now() - pollingSince >= 120_000 };
    },
    enabled: !!brandId,
    retry: (failures, error) =>
      failures < 3 &&
      client.getQueryData<OverviewSummaryState>(queryKey)?.generation?.status === "running" &&
      (!(error instanceof ApiError) || [502, 503, 504].includes(error.status)),
    refetchInterval: (current) => {
      if (current.state.status === "error" || current.state.data?.generation?.status !== "running") return false;
      return current.state.data.takingLonger ? 10_000 : 3000;
    },
    staleTime: 10 * 60_000,
    gcTime: 24 * 60 * 60_000,
  });
  useAnalysisCompletion(query.data?.generation, query.refetch);
  const refresh = useMutation({
    mutationKey: queryKey,
    onMutate: () => client.cancelQueries({ queryKey, exact: true }),
    mutationFn: () => read({ refresh: true }),
    onSuccess: (next) => client.setQueryData<OverviewSummaryState>(queryKey, (previous) => ({
      ...(next.mode ? next : { ...previous, ...next }),
      pollingSince: next.generation?.status === "running" ? Date.now() : undefined,
      takingLonger: false,
    })),
  });
  const running = !query.isError && query.data?.generation?.status === "running";
  const takingLonger = running && query.data?.takingLonger === true;
  return {
    data: query.data?.mode ? query.data : undefined,
    generation: query.data?.generation,
    error: refresh.error?.message || query.error?.message || query.data?.generation?.error,
    pending: refresh.isPending || (!takingLonger && (query.isFetching || running)),
    takingLonger,
    refresh: () => {
      if (takingLonger) void query.refetch({ cancelRefetch: false });
      else refresh.mutate();
    },
  };
}

export function compareOptions(range?: TimeRange) {
  const rp = rangeParams(range);
  return queryOptions({
    queryKey: ["compare", rp],
    queryFn: () => api.get<{ brands: any[]; summary_preview?: import("./api").StrategySummary }>(`/api/compare${qs({ ...rp })}`),
  });
}

export function useCompare(range?: TimeRange) {
  return useQuery(compareOptions(range));
}

export function useMarketShare(brandIds: string[], model: MarketShareModelKey, country: string, range?: TimeRange, enabled = true) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["market-share", brandIds, model, country, rp],
    queryFn: () => api.get<MarketShareResponse>(`/api/market-share${qs({ brand_ids: brandIds.join(","), model, country, ...rp })}`),
    enabled: enabled && brandIds.length >= 2,
  });
}

export function useMarketShareTrend(brandIds: string[], model: MarketShareModelKey, country: string, range?: TimeRange, enabled = true) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["market-share-trend", brandIds, model, country, rp],
    queryFn: () => api.get<MarketShareTrendResponse>(`/api/market-share/trend${qs({ brand_ids: brandIds.join(","), model, country, ...rp })}`),
    enabled: enabled && brandIds.length >= 2,
  });
}

export function useMarketShareGrowth(brandIds: string[], country: string, range: TimeRange, enabled: boolean) {
  const params = { brand_ids: brandIds.join(","), country, ...rangeParams(range) };
  if (range.preset === "24h") params.start_date = range.end_date;
  return useQuery({
    queryKey: ["market-share-growth", params],
    queryFn: () => api.get<MarketShareGrowthResponse>(`/api/market-share/growth${qs(params)}`),
    enabled: enabled && brandIds.length >= 2,
  });
}

export function useMarketObservations(brandIds: string[], country: string, range: TimeRange, includeHistory = false) {
  const rp = rangeParams(range);
  const params = { brand_ids: brandIds.join(","), country, include_history: includeHistory, ...rp };
  return useQuery({
    queryKey: ["market-observations", params],
    queryFn: () => api.get<MarketObservationsResponse>(`/api/market-share/observations${qs(params)}`),
    enabled: brandIds.length > 0,
  });
}

export function useRefreshMarketShareData() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (brandIds: string[]) => {
      const result = await Promise.all(
        brandIds.flatMap((brandId) => ["app_store_reviews", "google_play_reviews"].map((sourceId) => api.post(`/api/sources/${sourceId}/collect${qs({ brand_id: brandId })}`))),
      );
      await api.post(`/api/market-share/snapshots/refresh${qs({ brand_ids: brandIds.join(",") })}`);
      return result;
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["market-share"] });
      qc.invalidateQueries({ queryKey: ["market-share-trend"] });
      qc.invalidateQueries({ queryKey: ["records"] });
      qc.invalidateQueries({ queryKey: ["sources"] });
    },
    onSettled: () => Promise.all([
      qc.invalidateQueries({ queryKey: ["market-observations"] }),
      qc.invalidateQueries({ queryKey: ["market-share-growth"] }),
    ]),
  });
}

// ---------------------------------------------------------------- voc
export function useVocSummary(brandId?: string, range?: TimeRange, sources?: string[]) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["voc-summary", brandId, rp, sources],
    queryFn: () => api.get<any>(`/api/voc/summary${qs({ brand_id: brandId, sources: sources?.join(","), ...rp })}`),
    enabled: !!brandId,
    staleTime: 30_000,
    retry: 1,
  });
}

export function useVocRecords(brandId?: string, range?: TimeRange, sources?: string[], limit = 40, sentiment?: string) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["voc-records", brandId, rp, sources, limit, sentiment],
    queryFn: () =>
      api
        .get<{ records: RecordItem[] }>(`/api/voc/records${qs({ brand_id: brandId, sources: sources?.join(","), sentiment, limit, ...rp })}`)
        .then((data) => data.records),
    enabled: !!brandId,
    staleTime: 30_000,
    retry: 1,
  });
}

export function useVocActions(brandId?: string) {
  return useQuery({
    queryKey: ["voc-actions", brandId],
    queryFn: () => api.get<{ actions: VocAction[] }>(`/api/voc/actions${qs({ brand_id: brandId })}`).then((d) => d.actions),
    enabled: !!brandId,
  });
}

export function useVocMutations() {
  const qc = useQueryClient();
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["voc-actions"] });
    qc.invalidateQueries({ queryKey: ["voc-summary"] });
  };
  return {
    addRecord: useMutation({
      mutationFn: (r: Record<string, unknown>) => api.post("/api/records", r),
      onSuccess: () => {
        qc.invalidateQueries({ queryKey: ["records"] });
        qc.invalidateQueries({ queryKey: ["voc-records"] });
        qc.invalidateQueries({ queryKey: ["voc-summary"] });
      },
    }),
    importRows: useMutation({
      mutationFn: (payload: Record<string, unknown>) => api.post("/api/import", payload),
      onSuccess: () => {
        qc.invalidateQueries({ queryKey: ["records"] });
        qc.invalidateQueries({ queryKey: ["voc-records"] });
        qc.invalidateQueries({ queryKey: ["voc-summary"] });
      },
    }),
    addAction: useMutation({ mutationFn: (a: Partial<VocAction>) => api.post("/api/voc/actions", a), onSuccess: invalidate }),
    updateAction: useMutation({
      mutationFn: ({ id, ...a }: Partial<VocAction> & { id: string }) => api.put(`/api/voc/actions/${id}`, a),
      onSuccess: invalidate,
    }),
    delAction: useMutation({ mutationFn: (id: string) => api.del(`/api/voc/actions/${id}`), onSuccess: invalidate }),
  };
}

// ---------------------------------------------------------------- marketing
export function useCommunitySummaries(records: RecordItem[]) {
  return useFeedbackSummaries(
    records.filter((record) => record.channel === "community" && !record.community_summary?.summary),
    "/api/records/community-summaries",
    3,
  );
}

export function useVoiceFeedbackSummaries(evidence: { record_id: string; title: string; text: string }[], batchSize = 12) {
  const records = Array.from(new Map(evidence.map((item) => [item.record_id, item])).values());
  return useFeedbackSummaries(
    records.map((item) => ({ id: item.record_id, title: item.title, body: item.text })),
    "/api/voc/record-summaries",
    batchSize,
  );
}

function useFeedbackSummaries(targets: { id: string; title?: string; body: string }[], endpoint: string, batchSize = 12) {
  const qc = useQueryClient();
  const queryKey = ["feedback-summaries", endpoint, targets.map((record) => [record.id, record.title, record.body])];
  const itemKey = (r: typeof targets[number]) => ["feedback-summary", endpoint, r.id, r.title, r.body];
  function readPrepared() {
    const ready: Record<string, CommunityPostSummary> = {};
    for (const record of targets) {
      const item = qc.getQueryData<CommunityPostSummary>(itemKey(record));
      if (item) ready[record.id] = item;
    }
    return ready;
  }
  return useQuery<Record<string, CommunityPostSummary>>({
    queryKey,
    enabled: targets.length > 0,
    placeholderData: readPrepared,
    staleTime: 5 * 60_000,
    retry: false,
    refetchOnWindowFocus: false,
    queryFn: async ({ signal }) => {
      const summaries = readPrepared();
      const pending = targets.filter(record => !summaries[record.id]);
      let next = 0;
      // The server admits two disjoint feedback batches at once. Put the
      // short remainder first so the first visible rows finish sooner.
      const firstSize = pending.length % batchSize || batchSize;
      async function consume() {
        while (next < pending.length && !signal.aborted) {
          const start = next;
          next += start === 0 ? firstSize : batchSize;
          const batch = pending.slice(start, next);
          let stop: "error" | "unconfigured" | undefined;
          try {
            const response = await api.post<{ summaries: Record<string, CommunityPostSummary> }>(
              endpoint, { record_ids: batch.map((record) => record.id) },
            );
            for (const record of batch) {
              const item = response.summaries[record.id];
              if (item?.status === "ready") qc.setQueryData(itemKey(record), item);
            }
            if (signal.aborted) return;
            Object.assign(summaries, response.summaries);
            if (Object.values(response.summaries).some((item) => item.status === "unconfigured")) stop = "unconfigured";
          } catch {
            stop = "error";
            for (const record of batch) summaries[record.id] = { status: stop, summary: null };
          }
          if (stop) {
            for (const record of pending.slice(next)) summaries[record.id] = { status: stop, summary: null };
            next = pending.length;
          }
          if (!signal.aborted) qc.setQueryData(queryKey, { ...summaries });
        }
      }
      await Promise.all([consume(), consume()]);
      return summaries;
    },
  });
}

export function useMarketingSummary(brandId?: string, channel?: string, range?: TimeRange, platform?: string, linkId?: string) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["marketing-summary", brandId, channel, rp, platform, linkId],
    queryFn: () => api.get<any>(`/api/marketing/summary${qs({ brand_id: brandId, channel, ...rp, platform, link_id: linkId })}`),
    enabled: !!brandId,
  });
}

export function marketingOverviewOptions(brandId?: string, range?: TimeRange) {
  const rp = rangeParams(range);
  return queryOptions({
    queryKey: ["marketing-overview", brandId, rp],
    queryFn: () => api.get<any>(`/api/marketing/overview${qs({ brand_id: brandId, ...rp })}`),
    enabled: !!brandId,
    staleTime: 60_000,
  });
}

export function useMarketingOverview(brandId?: string, range?: TimeRange) {
  return useQuery(marketingOverviewOptions(brandId, range));
}

export function useMarketingOverviewSummary(brandId?: string, range?: TimeRange) {
  return useExecutiveSummary("marketing/overview", brandId, range);
}

// Ad-library monitoring has a denormalized summary and a card-friendly list.
// Keep these separate from the generic marketing records so a missing ad
// source does not make the rest of the marketing page unusable.
export function useAdsSummary(brandId?: string, range?: TimeRange) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["marketing-ads-summary", brandId, rp],
    queryFn: () => api.get<MarketingAdsSummary>(`/api/marketing/ads-summary${qs({ brand_id: brandId, ...rp })}`),
    enabled: !!brandId,
    staleTime: 60_000,
  });
}

export function useAds(brandId?: string, range?: TimeRange, filters?: Record<string, unknown>) {
  const rp = rangeParams(range);
  const params = { brand_id: brandId, ...rp, ...(filters || {}) };
  return useQuery({
    queryKey: ["marketing-ads", params],
    queryFn: () =>
      api.get<{ ads: MarketingAd[] } | MarketingAd[]>(`/api/marketing/ads${qs(params)}`).then((data) => {
        const ads = Array.isArray(data) ? data : data?.ads;
        if (!Array.isArray(ads)) throw new Error("广告素材清单格式异常");
        return ads;
      }),
    enabled: !!brandId,
    staleTime: 60_000,
  });
}

// ---------------------------------------------------------------- insights summary (LLM)
export type SummaryFilters = {
  link_id?: string;
  sources?: string[];
  sentiment?: string;
  platform?: string;
  platforms?: string[];
  publication_domain?: string;
  publication_name?: string;
  q?: string;
  product_id?: string;
  matched_product_id?: string;
  intent?: string;
  region?: string;
  data_type?: string;
};

export function useInsightsSummary(brandId?: string, dimension?: string, channel?: string, range?: TimeRange, filters: SummaryFilters = {}) {
  const rp = rangeParams(range);
  const filterParams = { ...filters, sources: filters.sources?.join(","), platforms: filters.platforms?.join(",") };
  const queryClient = useQueryClient();
  const background = dimension === "marketing" || dimension === "voc";
  const namespace = dimension === "marketing" && channel === "community" ? "insights-community-v2" :
    dimension === "voc" ? "insights-summary-voc-v2" : background ? "marketing-insights-summary" : "insights-summary";
  const queryKey = [namespace, brandId, dimension, channel, rp, filterParams];
  const storageKey = persistentTaskKey(namespace, [brandId, dimension, channel, rp.start_date, rp.end_date, JSON.stringify(filterParams)]);
  const params = { brand_id: brandId, dimension, channel, background: background || undefined, ...filterParams, ...rp };
  const query = useQuery({
    queryKey,
    queryFn: () => api.get<any>(`/api/insights/summary${qs({ ...params, cached_only: true })}`),
    enabled: !!brandId,
    staleTime: 24 * 60 * 60 * 1000,
    retry: false,
    refetchOnMount: background ? "always" : true,
    refetchInterval: (query) => query.state.data?.generation?.status === "running" ? 2000
      : range?.preset === "7d" && query.state.data?.cache_miss ? 60_000 : false,
  });
  useAnalysisCompletion(query.data?.generation, query.refetch);
  const generate = usePersistentTaskMutation<any, { refresh?: boolean }>(
    storageKey,
    ({ refresh = false }) => api.get<any>(`/api/insights/summary${qs({ ...params, refresh })}`),
    async (data) => {
      await queryClient.cancelQueries({ queryKey });
      queryClient.setQueryData(queryKey, data);
    },
  );
  const generation = query.data?.generation as { status: "running" | "completed" | "failed"; error?: string } | undefined;
  const cached = query.data?.cache_miss ? undefined : query.data;
  return {
    ...query,
    data: background ? cached : generate.data || cached,
    generate,
    isGenerating: generate.isPending || generation?.status === "running",
    generationError: generation?.error,
    generation: query.data?.generation as AnalysisGeneration | undefined,
  };
}

// ---------------------------------------------------------------- creators
export function useCreatorsSummary(brandId?: string, platform?: string, productId?: string, range?: TimeRange) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["creators-summary", brandId, platform, productId, rp],
    queryFn: () => api.get<any>(`/api/creators/summary${qs({ brand_id: brandId, platform, product_id: productId, ...rp })}`),
    enabled: !!brandId,
  });
}

export function useCreatorsRoster(brandId?: string, platform?: string, productId?: string) {
  return useQuery({
    queryKey: ["creators-roster", brandId, platform, productId],
    queryFn: () =>
      api
        .get<{ roster: import("./api").CreatorRosterItem[] }>(`/api/creators/roster${qs({ brand_id: brandId, platform, product_id: productId })}`)
        .then((d) => d.roster),
    enabled: !!brandId,
  });
}

export function useCreatorCandidates(
  brandId?: string,
  platform?: string,
  productId?: string,
  reviewStatus?: string,
  q?: string,
  enabled = true,
) {
  return useQuery({
    queryKey: ["creator-candidates", brandId, platform, productId, reviewStatus, q],
    queryFn: () => api.get<import("./api").CreatorCandidatesResponse>(
      `/api/creators/candidates${qs({ brand_id: brandId, platform, product_id: productId, review_status: reviewStatus, q })}`,
    ),
    enabled: !!brandId && enabled,
  });
}

export function useCreatorCandidateEvidence(candidateId?: string, productId?: string) {
  return useQuery({
    queryKey: ["creator-candidate-evidence", candidateId, productId],
    queryFn: () => api
      .get<{ evidence: import("./api").CreatorCandidateEvidence[] }>(
        `/api/creators/candidates/${candidateId}/evidence${qs({ product_id: productId })}`,
      )
      .then((data) => data.evidence),
    enabled: !!candidateId,
  });
}

export function useCreatorMapSnapshots(brandId?: string, platform?: string, productId?: string) {
  return useQuery({
    queryKey: ["creator-map-snapshots", brandId, platform, productId],
    queryFn: () => api
      .get<{ snapshots: import("./api").CreatorMapSnapshot[] }>(
        `/api/creators/map-snapshots${qs({ brand_id: brandId, platform, product_id: productId })}`,
      )
      .then((data) => data.snapshots),
    enabled: !!brandId,
  });
}

export function useCreatorCurationMutations() {
  const qc = useQueryClient();
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["creator-candidates"] });
    qc.invalidateQueries({ queryKey: ["creator-candidate-evidence"] });
    qc.invalidateQueries({ queryKey: ["creator-map-snapshots"] });
  };
  return {
    rebuild: useMutation({
      mutationFn: (brandId: string) => api.post(`/api/creators/candidates/rebuild${qs({ brand_id: brandId })}`),
      onSuccess: invalidate,
    }),
    importCandidates: useMutation({
      mutationFn: (payload: { brand_id: string; rows: Record<string, unknown>[] }) =>
        api.post<{ created: number; updated: number }>("/api/creators/candidates/import", payload),
      onSuccess: invalidate,
    }),
    updateCandidate: useMutation({
      mutationFn: ({ id, ...payload }: { id: string; review_status?: import("./api").CreatorReviewStatus; relationship_status?: import("./api").CreatorRelationshipStatus; notes?: string }) =>
        api.put<import("./api").CreatorCandidate>(`/api/creators/candidates/${id}`, payload),
      onSuccess: invalidate,
    }),
    saveSnapshot: useMutation({
      mutationFn: (payload: { brand_id: string; product_id?: string; platform?: string; title?: string }) =>
        api.post<import("./api").CreatorMapSnapshot>("/api/creators/map-snapshots", payload),
      onSuccess: invalidate,
    }),
  };
}

export function useCreatorsSync() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ brandId, platform }: { brandId: string; platform?: string }) =>
      api.post<any>(`/api/creators/sync${qs({ brand_id: brandId, platform })}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["creators-summary"] });
      qc.invalidateQueries({ queryKey: ["creators-roster"] });
      qc.invalidateQueries({ queryKey: ["records"] });
    },
  });
}

export function useCreatorsReport(brandId?: string, productId?: string, range?: TimeRange, platform?: string) {
  const qc = useQueryClient();
  const params = { brand_id: brandId, product_id: productId, platform, ...rangeParams(range) };
  const queryKey = ["creators-report", params];
  const storageKey = persistentTaskKey("creators-report", [params]);
  const query = useQuery({
    queryKey,
    queryFn: () => api.get<{ report?: string; cache_miss?: boolean }>(`/api/creators/report${qs({ ...params, cached_only: true })}`),
    enabled: !!brandId,
    staleTime: 24 * 60 * 60 * 1000,
    refetchOnMount: "always",
    refetchInterval: (query) => range?.preset === "7d" && query.state.data?.cache_miss ? 60_000 : false,
    retry: false,
  });
  const generate = usePersistentTaskMutation<{ report: string }, { refresh?: boolean }>(
    storageKey,
    ({ refresh = false }) => api.get<{ report: string }>(`/api/creators/report${qs({ ...params, refresh })}`),
    (data) => qc.setQueryData(queryKey, data),
  );
  return { ...query, data: query.data?.report ? query.data : undefined, generate };
}

// ---------------------------------------------------------------- sales
export function salesSummaryOptions(brandId?: string, productId?: string, range?: TimeRange) {
  const rp = rangeParams(range);
  return queryOptions({
    queryKey: ["sales-summary", brandId, productId, rp],
    queryFn: () => api.get<any>(`/api/sales/summary${qs({ brand_id: brandId, product_id: productId, ...rp })}`),
    enabled: !!brandId,
  });
}

export function useSalesSummary(brandId?: string, productId?: string, range?: TimeRange) {
  return useQuery(salesSummaryOptions(brandId, productId, range));
}

export function useSalesChanges(brandId?: string, productId?: string, channel?: string, range?: TimeRange) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["sales-changes", brandId, productId, channel, rp],
    queryFn: () => api.get<SalesChangeLog>(`/api/sales/changes${qs({
      brand_id: brandId,
      product_id: productId,
      channel: channel === "all" ? undefined : channel,
      ...rp,
    })}`),
    enabled: !!brandId,
  });
}

export function useSalesMetrics(brandId?: string, channel?: string, productId?: string) {
  return useQuery({
    queryKey: ["sales-metrics", brandId, channel, productId],
    queryFn: () => api.get<{ metrics: SalesMetric[] }>(`/api/sales/metrics${qs({ brand_id: brandId, channel, product_id: productId })}`).then((d) => d.metrics),
    enabled: !!brandId,
  });
}

export function useSalesListings(brandId?: string, channel?: string, productId?: string) {
  return useQuery({
    queryKey: ["sales-listings", brandId, channel, productId],
    queryFn: () =>
      api
        .get<{ listings: import("./api").SalesListing[] }>(`/api/sales/listings${qs({ brand_id: brandId, channel: channel === "all" ? undefined : channel, product_id: productId })}`)
        .then((d) => d.listings),
    enabled: !!brandId,
  });
}

export function useListingHistory(listingId?: string) {
  return useQuery({
    queryKey: ["sales-listing-history", listingId],
    queryFn: () => api.get<any>(`/api/sales/listings/${listingId}/history`),
    enabled: !!listingId,
  });
}

function invalidateSales(qc: ReturnType<typeof useQueryClient>) {
  qc.invalidateQueries({ queryKey: ["sales-summary"] });
  qc.invalidateQueries({ queryKey: ["sales-metrics"] });
  qc.invalidateQueries({ queryKey: ["sales-listings"] });
  qc.invalidateQueries({ queryKey: ["sales-listing-history"] });
  qc.invalidateQueries({ queryKey: ["sales-changes"] });
}

export function useSalesMutations() {
  const qc = useQueryClient();
  const invalidate = () => invalidateSales(qc);
  return {
    add: useMutation({ mutationFn: (m: Partial<SalesMetric>) => api.post("/api/sales/metrics", m), onSuccess: invalidate }),
    remove: useMutation({ mutationFn: (id: string) => api.del(`/api/sales/metrics/${id}`), onSuccess: invalidate }),
  };
}

export function useSalesSync() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ brandId, linkId }: { brandId: string; linkId?: string }) =>
      api.post<any>(`/api/sales/sync${qs({ brand_id: brandId, link_id: linkId })}`),
    onSuccess: () => invalidateSales(qc),
  });
}

export function useListingMutations() {
  const qc = useQueryClient();
  const invalidate = () => invalidateSales(qc);
  return {
    update: useMutation({
      mutationFn: ({ id, ...patch }: { id: string; monitor?: boolean; status?: string; product_id?: string | null }) =>
        api.put(`/api/sales/listings/${id}`, patch),
      onSuccess: invalidate,
    }),
    remove: useMutation({ mutationFn: (id: string) => api.del(`/api/sales/listings/${id}`), onSuccess: invalidate }),
  };
}

export interface AutomapResult {
  candidates: number;
  mapped: number;
  results: { listing_id: string; product_id?: string | null; product_name?: string; confidence?: number | null; reason?: string; applied: boolean }[];
}

export function useListingAutomap() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ brandId, channel }: { brandId: string; channel?: string }) =>
      api.post<AutomapResult>(`/api/sales/listings/automap${qs({ brand_id: brandId, channel: channel === "all" ? undefined : channel })}`),
    onSuccess: () => invalidateSales(qc),
  });
}

// ---------------------------------------------------------------- hiring
export function hiringSummaryOptions(brandId?: string, platform?: string, range?: TimeRange) {
  const rp = rangeParams(range);
  return queryOptions({
    queryKey: ["hiring-summary", brandId, platform, rp],
    queryFn: () => api.get<import("./api").HiringSummary>(`/api/hiring/summary${qs({ brand_id: brandId, platform: platform === "all" ? undefined : platform, ...rp })}`),
    enabled: !!brandId,
  });
}

export function useHiringSummary(brandId?: string, platform?: string, range?: TimeRange) {
  return useQuery(hiringSummaryOptions(brandId, platform, range));
}

export function useHiringOrgRadar(brandId: string) {
  return useQuery({
    queryKey: ["hiring-org-radar", brandId],
    queryFn: () => api.get<import("./api").HiringOrgRadar>(`/api/hiring/org-radar${qs({ brand_id: brandId, scope: "all_history" })}`),
    enabled: !!brandId,
  });
}

export function useHiringOrgEstimate(brandId: string) {
  const qc = useQueryClient();
  const queryKey = ["hiring-org-estimate", brandId];
  const params = { brand_id: brandId, scope: "all_history" };
  const query = useQuery({
    queryKey,
    queryFn: () => api.get<import("./api").HiringOrgEstimateState>(`/api/hiring/org-estimate${qs(params)}`),
    enabled: !!brandId,
    refetchInterval: (query) => query.state.data?.generation?.status === "running" ? 2000 : false,
  });
  useAnalysisCompletion(query.data?.generation, query.refetch);
  const generate = useMutation({
    mutationFn: (refresh: boolean) => api.post<import("./api").HiringOrgEstimateState>(`/api/hiring/org-estimate${qs({ ...params, refresh, background: true })}`),
    onSuccess: async (data) => {
      await qc.cancelQueries({ queryKey });
      qc.setQueryData(queryKey, data);
    },
  });
  return { ...query, generate };
}

type HiringAnalysisRun = Pick<HiringStrategicSignals, "generation" | "analysis_status" | "previous_result"> & {
  headline?: unknown;
  summary?: string;
};

async function requestHiringAnalysis<T>(request: Promise<T>): Promise<T> {
  try {
    return await request;
  } catch (error) {
    if (error instanceof ApiError && ([502, 504].includes(error.status) ||
        /\b(bad gateway|gateway time.?out|service unavailable)\b/i.test(error.message))) {
      throw new ApiError("分析服务暂时无法连接，请稍后重试。", error.status);
    }
    throw error;
  }
}

function retryHiringAnalysis(failures: number, error: Error) {
  return failures < 2 && (!(error instanceof ApiError) || [502, 503, 504].includes(error.status));
}

function hiringRequestId() {
  return Array.from(crypto.getRandomValues(new Uint32Array(4)), part => part.toString(16)).join("-");
}

function mergeHiringAnalysisStatus<T extends HiringAnalysisRun>(previous: T, update: Partial<T>): T {
  if (update.generation && update.analysis_status === "fallback" &&
      (previous.analysis_status === "complete" || (previous.summary && previous.analysis_status !== "fallback"))) {
    return { ...previous, previous_result: true, generation: {
      ...update.generation, error: "本次生成未返回模型结果，已保留上次结果。",
    } };
  }
  return {
    ...previous,
    ...update,
    previous_result: update.headline || update.summary ? update.previous_result : previous.previous_result,
    generation: update.generation ?? { ...previous.generation, status: "failed", error: "分析任务已中断，请重新生成。" },
  };
}

export function useHiringStrategicSignals(brandId?: string) {
  const qc = useQueryClient();
  const queryKey = ["hiring-strategic-signals", brandId];
  const params = { brand_id: brandId, scope: "all_history", background: true };
  const query = useQuery({
    queryKey,
    queryFn: async () => {
      const previous = qc.getQueryData<HiringStrategicSignals>(queryKey);
      if (previous?.generation?.status === "running") {
        const update = await requestHiringAnalysis(api.get<Partial<HiringStrategicSignals>>(`/api/hiring/strategic-signals${qs({ ...params, poll: true })}`));
        return mergeHiringAnalysisStatus(previous, update);
      }
      return requestHiringAnalysis(api.get<HiringStrategicSignals>(`/api/hiring/strategic-signals${qs(params)}`));
    },
    enabled: !!brandId,
    retry: retryHiringAnalysis,
    refetchInterval: (query) => query.state.status !== "error" && query.state.data?.generation?.status === "running" ? 2000 : false,
  });
  useAnalysisCompletion(query.data?.generation, query.refetch);
  const refresh = useMutation({
    mutationFn: (request_id: string) => requestHiringAnalysis(api.get<HiringStrategicSignals>(`/api/hiring/strategic-signals${qs({ ...params, refresh: true, request_id })}`)),
    retry: retryHiringAnalysis,
    onSuccess: (data) => qc.setQueryData(queryKey, data),
  });
  return { ...query, refresh: { ...refresh, mutate: () => refresh.mutate(hiringRequestId()) } };
}

export function useJobPostings(brandId?: string, platform?: string, status?: string, filters: { page?: number; pageSize?: number; city?: string; q?: string } = {}) {
  const { page = 1, pageSize = 50, city, q } = filters;
  return useQuery({
    queryKey: ["job-postings", brandId, platform, status, page, pageSize, city, q],
    queryFn: () =>
      api
        .get<import("./api").JobPostingsPage>(
          `/api/hiring/postings${qs({ brand_id: brandId, platform: platform === "all" ? undefined : platform, status: status === "all" ? undefined : status, page, page_size: pageSize, city, q })}`,
        ),
    enabled: !!brandId,
  });
}

export function usePostingHistory(postingId?: string) {
  return useQuery({
    queryKey: ["job-posting-history", postingId],
    queryFn: () => api.get<any>(`/api/hiring/postings/${postingId}/history`),
    enabled: !!postingId,
  });
}

function invalidateHiring(qc: ReturnType<typeof useQueryClient>) {
  qc.invalidateQueries({ queryKey: ["hiring-summary"] });
  qc.invalidateQueries({ queryKey: ["job-postings"] });
  qc.invalidateQueries({ queryKey: ["hiring-org-radar"] });
  qc.invalidateQueries({ queryKey: ["hiring-org-estimate"] });
  qc.invalidateQueries({ queryKey: ["hiring-strategic-signals"] });
}

function invalidatePeople(qc: ReturnType<typeof useQueryClient>) {
  qc.invalidateQueries({ queryKey: ["li-employees"] });
  qc.invalidateQueries({ queryKey: ["li-employee-history"] });
  qc.invalidateQueries({ queryKey: ["li-activities"] });
  qc.invalidateQueries({ queryKey: ["hiring-org-radar"] });
  qc.invalidateQueries({ queryKey: ["hiring-org-estimate"] });
}

export function useHiringSync() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ brandId, linkId }: { brandId: string; linkId?: string }) =>
      api.post<any>(`/api/hiring/sync${qs({ brand_id: brandId, link_id: linkId })}`),
    onSuccess: () => invalidateHiring(qc),
  });
}

export function usePostingMutations() {
  const qc = useQueryClient();
  return {
    remove: useMutation({ mutationFn: (id: string) => api.del(`/api/hiring/postings/${id}`), onSuccess: () => invalidateHiring(qc) }),
  };
}

export function useEmployees(brandId?: string) {
  return useQuery({
    queryKey: ["li-employees", brandId],
    refetchInterval: (query) => query.state.data?.some((person) =>
      person.monitor && !person.last_attempt_at && person.created_at &&
      Date.now() - Date.parse(person.created_at) < 120_000
    ) ? 3000 : false,
    queryFn: () => api.get<{ employees: import("./api").LinkedInEmployee[] }>(`/api/hiring/employees${qs({ brand_id: brandId })}`).then((d) => d.employees),
    enabled: !!brandId,
  });
}

export function useEmployeesSync() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ brandId, linkId }: { brandId: string; linkId?: string }) =>
      api.post<any>(`/api/hiring/employees/sync${qs({ brand_id: brandId, link_id: linkId })}`),
    onSuccess: () => invalidatePeople(qc),
  });
}

export function useEmployeeImport() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ brandId, linkId }: { brandId: string; linkId?: string }) =>
      api.post<import("./api").LinkedInEmployeeImportResult>(
        `/api/hiring/employees/import${qs({ brand_id: brandId, link_id: linkId })}`,
      ),
    onSuccess: () => invalidatePeople(qc),
  });
}

export function useEmployeeMonitorSelection() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ brandId, profileIds }: { brandId: string; profileIds: string[] }) =>
      api.put<{ selected: number }>("/api/hiring/employees/monitor-selection", {
        brand_id: brandId,
        profile_ids: profileIds,
      }),
    onSuccess: () => invalidatePeople(qc),
  });
}

export function useEmployeeHistory(profileId?: string) {
  return useQuery({
    queryKey: ["li-employee-history", profileId],
    queryFn: () => api.get<any>(`/api/hiring/employees/${profileId}/history`),
    enabled: !!profileId,
  });
}

export function useEmployeeMutations() {
  const qc = useQueryClient();
  return {
    add: useMutation({
      mutationFn: (payload: {
        brand_id: string;
        profile_url: string;
        name?: string;
        title?: string;
        headline?: string;
        notes?: string;
        monitor?: boolean;
      }) => api.post<import("./api").LinkedInEmployee>("/api/hiring/employees", payload),
      onSuccess: () => invalidatePeople(qc),
    }),
    update: useMutation({
      mutationFn: ({ id, ...payload }: { id: string; monitor?: boolean; status?: string; name?: string; title?: string; headline?: string; notes?: string }) =>
        api.put<import("./api").LinkedInEmployee>(`/api/hiring/employees/${id}`, payload),
      onSuccess: () => invalidatePeople(qc),
    }),
    remove: useMutation({
      mutationFn: (id: string) => api.del(`/api/hiring/employees/${id}`),
      onSuccess: () => invalidatePeople(qc),
    }),
  };
}

export function useActivities(brandId?: string, profileId?: string, filters?: { profileIds?: string[]; activityType?: string; startDate?: string; endDate?: string; keyword?: string; limit?: number }) {
  return useQuery({
    queryKey: ["li-activities", brandId, profileId, filters],
    queryFn: () => api.get<{ activities: import("./api").LinkedInActivity[] }>(`/api/hiring/activities${qs({ brand_id: brandId, profile_id: profileId, profile_ids: filters?.profileIds?.join(","), activity_type: filters?.activityType, start_date: filters?.startDate, end_date: filters?.endDate, keyword: filters?.keyword, limit: filters?.limit })}`).then((d) => d.activities),
    enabled: !!brandId,
  });
}

export function useAnalyzeJd(brandId?: string, range?: TimeRange, filters: { platform?: string; status?: string } = {}) {
  const qc = useQueryClient();
  const rp = rangeParams(range);
  const filterParams = { platform: filters.platform && filters.platform !== "all" ? filters.platform : undefined, status: filters.status && filters.status !== "all" ? filters.status : undefined };
  const queryKey = ["hiring-analysis", brandId, rp, filterParams];
  const params = { brand_id: brandId, background: true, ...filterParams, ...rp };
  const query = useQuery({
    queryKey,
    queryFn: async () => {
      const previous = qc.getQueryData<any>(queryKey);
      if (previous?.generation?.status === "running") {
        const update = await requestHiringAnalysis(api.post<any>(`/api/hiring/analyze${qs({ ...params, poll: true })}`));
        return { ...mergeHiringAnalysisStatus(previous, update), cache_miss: !(update.summary || previous.summary) };
      }
      return requestHiringAnalysis(api.post<any>(`/api/hiring/analyze${qs({ ...params, cached_only: true })}`));
    },
    enabled: !!brandId,
    staleTime: 24 * 60 * 60 * 1000,
    refetchOnMount: "always",
    retry: retryHiringAnalysis,
    refetchInterval: (query) => query.state.status !== "error" && query.state.data?.generation?.status === "running" ? 2000
      : range?.preset === "7d" && query.state.data?.cache_miss ? 60_000 : false,
  });
  useAnalysisCompletion(query.data?.generation, query.refetch);
  const generate = useMutation({
    mutationFn: ({ refresh = false, request_id }: { refresh?: boolean; request_id: string }) => requestHiringAnalysis(api.post<any>(`/api/hiring/analyze${qs({ ...params, refresh, request_id })}`)),
    retry: retryHiringAnalysis,
    onSuccess: (data) => qc.setQueryData(queryKey, data),
  });
  return {
    ...query,
    generate: { ...generate, mutate: ({ refresh = false }: { refresh?: boolean }) => generate.mutate({ refresh, request_id: hiringRequestId() }) },
    isGenerating: generate.isPending || (!query.isError && query.data?.generation?.status === "running"),
  };
}

// ---------------------------------------------------------------- web
export function webMonitorsOptions(brandId?: string) {
  return queryOptions({
    queryKey: ["web-monitors", brandId],
    queryFn: () => api.get<{ monitors: WebMonitor[] }>(`/api/web/monitors${qs({ brand_id: brandId })}`).then((d) => d.monitors),
    enabled: !!brandId,
    refetchInterval: 60_000,
  });
}

export function useWebMonitors(brandId?: string) {
  return useQuery(webMonitorsOptions(brandId));
}

export function useWebSnapshots(brandId?: string, monitorId?: string, range?: TimeRange) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["web-snapshots", brandId, monitorId, rp.start_date, rp.end_date],
    queryFn: () => api.get<{ snapshots: WebSnapshot[] }>(`/api/web/snapshots${qs({ brand_id: brandId, monitor_id: monitorId, ...rp })}`).then((d) => d.snapshots),
    enabled: !!brandId,
  });
}

export function useWebSnapshotHistory(brandId?: string, monitorId?: string, enabled = false) {
  return useQuery({
    queryKey: ["web-snapshot-history", brandId, monitorId],
    queryFn: () => api.get<{ snapshots: WebSnapshot[] }>(`/api/web/snapshots${qs({ brand_id: brandId, monitor_id: monitorId, days: 36500 })}`).then((d) => d.snapshots),
    enabled: enabled && !!brandId,
  });
}

export function useWebSummary(brandId?: string, monitorId?: string, range?: TimeRange) {
  const rp = rangeParams(range);
  return useQuery({
    queryKey: ["web-summary", brandId, monitorId, rp.start_date, rp.end_date],
    queryFn: () => api.get<WebSummary>(`/api/web/summary${qs({ brand_id: brandId, monitor_id: monitorId, ...rp })}`),
    enabled: !!brandId,
  });
}

export function useWebAnalysis(brandId?: string, monitorId?: string, range?: TimeRange) {
  const qc = useQueryClient();
  const rp = rangeParams(range);
  const queryKey = ["web-analysis", brandId, monitorId, rp];
  type State = (WebAiAnalysis | { cache_miss: true }) & {
    generation?: AnalysisGeneration;
  };
  const request = (options: { cached_only?: boolean; refresh?: boolean }) =>
    api.post<State>(`/api/web/analyze${qs({ brand_id: brandId, monitor_id: monitorId, ...rp, background: true, prepared: range?.preset === "7d", ...options })}`);
  const query = useQuery({
    queryKey,
    queryFn: async () => {
      const previous = qc.getQueryData<State>(queryKey);
      const next = await request({ cached_only: true });
      if (previous?.generation?.status === "running" && !next.generation && !("summary" in next)) {
        return { ...next, generation: { ...previous.generation, status: "failed" as const, error: "分析任务已中断，请重新生成。" } };
      }
      return next;
    },
    enabled: !!brandId && !!range,
    refetchOnMount: "always",
    refetchInterval: (q) => q.state.data?.generation?.status === "running" ? 2000
      : range?.preset === "7d" && q.state.data && "cache_miss" in q.state.data ? 60_000 : false,
  });
  useAnalysisCompletion(query.data?.generation, query.refetch);
  const generate = useMutation({
    mutationKey: queryKey,
    mutationFn: (refresh: boolean) => request({ refresh }),
    onMutate: () => queryKey,
    onSuccess: async (data, _, key) => {
      await qc.cancelQueries({ queryKey: key, exact: true });
      qc.setQueryData(key, data);
    },
  });
  return {
    isLoading: query.isLoading,
    analysis: query.data && "summary" in query.data ? query.data : null,
    generation: query.data?.generation,
    pending: generate.isPending || query.data?.generation?.status === "running",
    error: generate.error?.message || query.error?.message || query.data?.generation?.error || "",
    generate: generate.mutate,
  };
}

export function useDeleteWebSnapshot() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => api.del<{ deleted: string; monitor_id?: string }>(`/api/web/snapshots/${id}`),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["web-monitors"] });
      qc.invalidateQueries({ queryKey: ["web-snapshots"] });
      qc.invalidateQueries({ queryKey: ["web-snapshot-history"] });
      qc.invalidateQueries({ queryKey: ["web-summary"] });
    },
  });
}

export function useWebMutations() {
  const qc = useQueryClient();
  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ["web-monitors"] });
    qc.invalidateQueries({ queryKey: ["web-snapshots"] });
    qc.invalidateQueries({ queryKey: ["web-summary"] });
  };
  return {
    create: useMutation({ mutationFn: (m: Record<string, unknown>) => api.post("/api/web/monitors", m), onSuccess: invalidate }),
    capture: useMutation({
      mutationFn: (id: string) => api.post(`/api/web/monitors/${id}/capture`),
      onSuccess: () => {
        invalidate();
        window.setTimeout(invalidate, 5_000);
        window.setTimeout(invalidate, 20_000);
      },
    }),
    update: useMutation({
      mutationFn: ({ id, ...m }: Record<string, unknown> & { id: string }) => api.put(`/api/web/monitors/${id}`, m),
      onSuccess: invalidate,
    }),
    remove: useMutation({ mutationFn: (id: string) => api.del(`/api/web/monitors/${id}`), onSuccess: invalidate }),
  };
}

// ---------------------------------------------------------------- monitoring status
export function useMonitoringStatus(brandId: string | undefined, dimension: "marketing" | "sales" | "voc") {
  return useQuery({
    queryKey: ["monitoring-status", brandId, dimension],
    queryFn: () => api.get<any>(`/api/sources/status${qs({ brand_id: brandId, dimension })}`),
    enabled: !!brandId,
    refetchInterval: 60_000,
  });
}

export function useMonitoringRefresh() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ brandId, dimension }: { brandId: string; dimension: "marketing" | "sales" }) =>
      api.post<any>(`/api/sources/refresh${qs({ brand_id: brandId, dimension })}`),
    onSuccess: (_d, vars) => {
      qc.invalidateQueries({ queryKey: ["monitoring-status"] });
      qc.invalidateQueries({ queryKey: ["sources"] });
      qc.invalidateQueries({ queryKey: ["records"] });
      qc.invalidateQueries({ queryKey: ["overview"] });
      if (vars.dimension === "marketing") {
        qc.invalidateQueries({ queryKey: ["marketing-summary"] });
      } else {
        qc.invalidateQueries({ queryKey: ["sales-summary"] });
        qc.invalidateQueries({ queryKey: ["sales-metrics"] });
        qc.invalidateQueries({ queryKey: ["sales-listings"] });
      }
    },
  });
}

// ---------------------------------------------------------------- sources
export function sourcesOptions() {
  return queryOptions({
    queryKey: ["sources"],
    queryFn: () => api.get<{ sources: Source[]; credentials: Record<string, boolean> }>("/api/sources"),
  });
}

export function useSources() {
  return useQuery(sourcesOptions());
}

export function useSourceMutations() {
  const qc = useQueryClient();
  return {
    collect: useMutation({
      mutationFn: ({ sourceId, brandId, lookbackDays, linkId }: { sourceId: string; brandId: string; lookbackDays?: number; linkId?: string }) =>
        api.post<any>(`/api/sources/${sourceId}/collect${qs({ brand_id: brandId, lookback_days: lookbackDays, link_id: linkId })}`),
      onSuccess: () => {
        qc.invalidateQueries({ queryKey: ["monitoring-status"] });
        qc.invalidateQueries({ queryKey: ["sources"] });
        qc.invalidateQueries({ queryKey: ["links"] });
        qc.invalidateQueries({ queryKey: ["records"] });
        qc.invalidateQueries({ queryKey: ["voc-records"] });
        qc.invalidateQueries({ queryKey: ["voc-summary"] });
        qc.invalidateQueries({ queryKey: ["overview"] });
        qc.invalidateQueries({ queryKey: ["marketing-summary"] });
      },
    }),
  };
}

// ---------------------------------------------------------------- theme
export function useTheme() {
  const [theme, setTheme] = useState<string>(() => localStorage.getItem("theme") || "dark");
  useEffect(() => {
    document.documentElement.classList.toggle("dark", theme === "dark");
    localStorage.setItem("theme", theme);
  }, [theme]);
  return { theme, toggle: () => setTheme((t) => (t === "dark" ? "light" : "dark")) };
}
