import land from "../assets/world-land.svg";
import cityData from "../assets/office-cities.tsv?raw";
import { formatHeadcount } from "../lib/hiringHeadcount";
import { GroupLegendRow, type ChartProps } from "./OrgDistributionChart";

// Natural Earth 1:50m populated places (public domain), plus local office-city aliases.
// TSV columns: city names, accepted region/country qualifiers, longitude, latitude.
function normalize(text: string) {
  return text.normalize("NFKC").trim().toLowerCase().replace(/市$/, "");
}

type City = { qualifiers: string[]; longitude: number; latitude: number };
const cities = new Map<string, City[]>();
for (const line of cityData.trim().split(/\r?\n/)) {
  const [aliases, regions, lng, lat] = line.split("\t");
  const city = { qualifiers: regions.split("|").map(normalize), longitude: Number(lng), latitude: Number(lat) };
  for (const alias of new Set(aliases.split("|").map(normalize))) {
    const matches = cities.get(alias) ?? [];
    matches.push(city);
    cities.set(alias, matches);
  }
}

function findCity(label: string) {
  const [name, ...regions] = normalize(label).split(/\s*,\s*/);
  const matches = cities.get(name)?.filter(city => regions.every(region => city.qualifiers.includes(region)));
  return matches?.length === 1 ? matches[0] : undefined;
}

type Marker = { x: number; y: number; pinX: number; pinY: number; index: number };
// Displace nearby labels only. Connector lines keep the true coordinates visible.
function placeMarkers(groups: ChartProps["groups"]) {
  const markers: Marker[] = [];
  groups.forEach((group, index) => {
    const city = findCity(group.name);
    if (!city) return;
    const x = (city.longitude + 180) * 2;
    const y = (85 - city.latitude) * 2;
    let pinX = x;
    let pinY = y;
    for (let step = 0; step < 480; step++) {
      const angle = step * 2.4;
      const radius = 8 * Math.sqrt(step);
      pinX = Math.min(708, Math.max(12, x + radius * Math.cos(angle)));
      pinY = Math.min(288, Math.max(12, y + radius * Math.sin(angle)));
      if (markers.every(pin => Math.hypot(pin.pinX - pinX, pin.pinY - pinY) >= 24)) break;
    }
    markers.push({ x, y, pinX, pinY, index });
  });
  return markers;
}

export default function OfficeWorldMap({ groups, selection, onSelect }: ChartProps) {
  const markers = placeMarkers(groups);
  const located = new Set(markers.map(m => m.index));
  return (
    <div className="p-3">
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-[13px] font-semibold">招聘地点分布</h3>
        <span className="text-xs text-[var(--body)]">已定位 {markers.length} / {groups.length}</span>
      </div>
      <svg viewBox="0 0 720 300" role="group" aria-label="全球招聘地点地图" className="block w-full rounded-lg border bg-[var(--bg-soft)]">
        <defs><pattern id="org-map-grid" width="60" height="60" patternUnits="userSpaceOnUse">
          <path d="M 60 0 H 0 V 60" fill="none" stroke="var(--hairline)" />
        </pattern><mask id="org-land-mask" style={{ maskType: "alpha" }}><image href={land} width="720" height="300" /></mask></defs>
        <rect width="720" height="300" fill="url(#org-map-grid)" />
        <rect width="720" height="300" mask="url(#org-land-mask)" fill="color-mix(in srgb, var(--mute) 40%, var(--bg-soft-2))" />
        {markers.map(({ x, y, pinX, pinY, index }) => <g key={index} stroke="var(--accent)">
          <line x1={x} y1={y} x2={pinX} y2={pinY} strokeWidth="1.5" />
          <circle cx={x} cy={y} r="2" fill="var(--accent)" />
        </g>)}
        {markers.map(({ pinX, pinY, index }) => {
          const row = groups[index];
          const active = row.name === selection;
          const label = row.name + " · " + formatHeadcount(row.estimate);
          return <g key={row.name} transform={`translate(${pinX} ${pinY})`} role="button" tabIndex={0}
            className="cursor-pointer" aria-label={label} aria-pressed={active} onClick={() => onSelect(row.name)}
            onKeyDown={event => {
              if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onSelect(row.name); }
            }}>
            <title>{label}</title>
            <circle r="10.5" fill={active ? "var(--accent)" : "var(--panel)"} stroke="var(--accent)" strokeWidth="2" />
            <text textAnchor="middle" dy=".35em" fontSize="13" fontWeight="600" fill={active ? "white" : "var(--ink)"}>{index + 1}</text>
          </g>;
        })}
      </svg>
      <div className="mt-2 max-h-64 overflow-y-auto">
        {groups.map((row, i) => <GroupLegendRow key={row.name} group={row} selected={row.name === selection} onSelect={onSelect}
          symbol={located.has(i)
            ? <span className="min-w-5 rounded bg-[var(--bg-soft-2)] text-center font-semibold tabular-nums text-[var(--accent)]">{i + 1}</span>
            : <span className="text-[var(--mute)]">未定位</span>} />)}
      </div>
    </div>
  );
}
