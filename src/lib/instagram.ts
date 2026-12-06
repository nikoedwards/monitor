import type { Link } from "./api";

export function instagramAccountName(link: Link) {
  const handle = link.url?.match(/instagram\.com\/([^/?#]+)/i)?.[1];
  return [link.region, handle && `@${handle}`].filter(Boolean).join(" · ") || link.label || "Instagram";
}
