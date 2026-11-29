import { useEffect, useState } from "react";

export type RangePreset = "24h" | "7d" | "30d" | "3m" | "6m" | "1y" | "custom";

export interface TimeRange {
  preset: RangePreset;
  start_date: string; // YYYY-MM-DD
  end_date: string; // YYYY-MM-DD
}

export const RANGE_PRESETS: { value: Exclude<RangePreset, "custom">; label: string }[] = [
  { value: "24h", label: "24h" },
  { value: "7d", label: "7天" },
  { value: "30d", label: "30天" },
  { value: "3m", label: "3个月" },
  { value: "6m", label: "半年" },
  { value: "1y", label: "1年" },
];

function fmt(d: Date): string {
  return d.toISOString().slice(0, 10);
}

export function presetRange(preset: RangePreset, start?: string, end?: string): TimeRange {
  // Use the same Beijing calendar day as the daily summary worker.
  const today = new Date(Date.now() + 8 * 60 * 60 * 1000);
  const endStr = fmt(today);
  if (preset === "custom") {
    return { preset, start_date: start || endStr, end_date: end || endStr };
  }
  const d = new Date(today);
  switch (preset) {
    case "24h":
      d.setUTCDate(d.getUTCDate() - 1);
      break;
    case "7d":
      d.setUTCDate(d.getUTCDate() - 6);
      break;
    case "30d":
      d.setUTCDate(d.getUTCDate() - 29);
      break;
    case "3m":
      d.setUTCMonth(d.getUTCMonth() - 3);
      break;
    case "6m":
      d.setUTCMonth(d.getUTCMonth() - 6);
      break;
    case "1y":
      d.setUTCFullYear(d.getUTCFullYear() - 1);
      break;
  }
  return { preset, start_date: fmt(d), end_date: endStr };
}

export function rangeLabel(range: TimeRange): string {
  const found = RANGE_PRESETS.find((p) => p.value === range.preset);
  if (found) return `最近${found.label}`;
  return `${range.start_date} ~ ${range.end_date}`;
}

export function rangeParams(range?: TimeRange): { start_date?: string; end_date?: string } {
  if (!range) return {};
  return { start_date: range.start_date, end_date: range.end_date };
}

// Keep the selected range in sessionStorage so every browser tab owns its own
// copy. localStorage is shared by all tabs and caused changing the picker in
// one tab to overwrite the range shown by every other tab.
const KEY = "monitor.timeRange";
const EVENT = "monitor:timeRange";

export function loadRange(): TimeRange {
  try {
    const raw = sessionStorage.getItem(KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as TimeRange;
      // Recompute relative presets so "最近30天" stays anchored to today across sessions.
      if (RANGE_PRESETS.some(({ value }) => value === parsed.preset)) return presetRange(parsed.preset);
      if (parsed.preset === "custom" && parsed.start_date && parsed.end_date) return parsed;
    }
  } catch {
    /* ignore malformed storage */
  }
  return presetRange("7d");
}

/** Tab-local time range synced across pages in the same tab via a window event. */
export function useTimeRange(): [TimeRange, (r: TimeRange) => void] {
  const [range, setRange] = useState<TimeRange>(loadRange);
  useEffect(() => {
    const handler = () => setRange(loadRange());
    const updateDay = () => setRange((current) => {
      if (current.preset === "custom") return current;
      const next = presetRange(current.preset);
      return next.end_date === current.end_date ? current : next;
    });
    const timer = window.setInterval(updateDay, 60_000);
    window.addEventListener("focus", updateDay);
    window.addEventListener(EVENT, handler);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("focus", updateDay);
      window.removeEventListener(EVENT, handler);
    };
  }, []);
  const update = (r: TimeRange) => {
    try {
      sessionStorage.setItem(KEY, JSON.stringify(r));
    } catch {
      /* Keep the in-memory selection when storage is unavailable. */
    }
    setRange(r);
    window.dispatchEvent(new Event(EVENT));
  };
  return [range, update];
}
