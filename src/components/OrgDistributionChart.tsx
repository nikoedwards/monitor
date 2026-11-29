import type { ReactNode } from "react";
import { Cell, Pie, PieChart } from "recharts";
import { formatHeadcount } from "../lib/hiringHeadcount";

export type ChartGroup = { name: string; estimate: { low: number; high: number; rough?: boolean } };
export type ChartProps = { groups: ChartGroup[]; selection: string; onSelect: (name: string) => void };

export function GroupLegendRow({ group, selected, onSelect, symbol, value }: {
  group: ChartGroup; selected: boolean; onSelect: (name: string) => void; symbol: ReactNode; value?: string;
}) {
  return (
    <button type="button" aria-pressed={selected} onClick={() => onSelect(group.name)}
      className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-xs hover:bg-[var(--bg-soft-2)]"
      style={{ background: selected ? "color-mix(in srgb, var(--accent) 8%, var(--panel))" : undefined }}>
      {symbol}
      <span className="min-w-0 flex-1 wrap-anywhere font-medium">{group.name}</span>
      <span className="tabular-nums text-[var(--body)]">{group.estimate.rough && "约 "}{formatHeadcount(group.estimate)}</span>
      {value && <strong className="w-12 text-right tabular-nums">{value}</strong>}
    </button>
  );
}

const COLORS = ["#1973c9", "#329c8b", "#8a69bd", "#d29436", "#c55b79", "#5889a0", "#788c44", "#ad7055"];
const percent = new Intl.NumberFormat("zh-CN", { style: "percent", maximumFractionDigits: 1 });

export function HeadcountPie({ groups, selection, onSelect }: ChartProps) {
  const slices = groups.map((row, i) => ({
    ...row,
    value: (row.estimate.low + row.estimate.high) / 2,
    color: COLORS[i] ?? `hsl(${Math.round((i * 137.5) % 360)} 50% 50%)`,
  }));
  const total = slices.reduce((sum, row) => sum + row.value, 0);
  if (!total) return <p className="p-3 text-[13px] text-[var(--mute)]">暂无可计算人数占比的估计数据。</p>;
  return (
    <div className="p-3">
      <h3 className="text-[13px] font-semibold">估计人数占比</h3>
      <p className="mt-1 text-xs text-[var(--body)]">按本维度全部分组的估计人数区间中点计算。</p>
      <div className="mx-auto w-fit py-2">
        <PieChart width={180} height={180} aria-label="估计人数占比">
          <Pie data={slices} dataKey="value" nameKey="name" outerRadius={83} startAngle={90} endAngle={-270}
            stroke="var(--panel)" strokeWidth={1.5} isAnimationActive={false}
            onClick={(_, i) => onSelect(slices[i].name)} className="cursor-pointer">
            {slices.map(row => <Cell key={row.name} fill={row.color} fillOpacity={row.name === selection ? 1 : 0.76} />)}
          </Pie>
        </PieChart>
      </div>
      <div className="max-h-64 overflow-y-auto">
        {slices.map(row => <GroupLegendRow key={row.name} group={row} selected={row.name === selection} onSelect={onSelect}
          symbol={<span className="size-2.5 shrink-0 rounded-full" style={{ background: row.color }} />}
          value={percent.format(row.value / total)} />)}
      </div>
    </div>
  );
}
