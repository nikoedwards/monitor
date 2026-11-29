import { useState } from "react";
import type { Brand } from "../lib/api";

// Official site icons bundled for the existing catalog, including older records without a website.
const catalogSites = new Map([
  ["bee", "bee.computer"],
  ["comulytic", "comu.com"],
  ["friend", "friend.com"],
  ["omi", "omi.me"],
  ["plaud", "plaud.ai"],
  ["heypocket", "heypocket.com"],
]);
const iconDomains = new Set(catalogSites.values());

function websiteUrl(value?: string) {
  if (!value?.trim()) return undefined;
  try {
    const url = new URL(value.includes("://") ? value : `https://${value}`);
    if (url.protocol === "https:" || url.protocol === "http:") return url;
  } catch {
    // A brand can still use its saved logo without a valid website.
  }
}

export function BrandIcon({ brand }: { brand?: Brand }) {
  const site = websiteUrl(brand?.official_website?.trim());
  const domain = site?.hostname.replace(/^www\./, "") ?? catalogSites.get(brand?.slug ?? "");
  const sources = [
    brand?.logo_url?.trim(),
    domain && iconDomains.has(domain) && new URL(`../assets/brand-icons/${domain}.png`, import.meta.url).href,
    site && new URL("/favicon.ico", site).href,
  ].filter((url): url is string => Boolean(url));

  return <IconImage key={JSON.stringify([brand?.id, ...sources])} sources={sources} name={brand?.name} />;
}

function IconImage({ sources, name }: { sources: string[]; name?: string }) {
  const [index, setIndex] = useState(0);
  const src = sources[index];
  return src ? (
    <img key={src} src={src} alt="" referrerPolicy="no-referrer"
      className="h-5 w-5 shrink-0 rounded bg-white object-contain"
      onError={() => setIndex(index + 1)} />
  ) : (
    <span aria-hidden="true" className="h-5 w-5 shrink-0 rounded grid place-items-center text-[11px] font-bold"
      style={{ background: "var(--ink)", color: "var(--bg)" }}>
      {Array.from(name?.trim() || "?")[0].toUpperCase()}
    </span>
  );
}
