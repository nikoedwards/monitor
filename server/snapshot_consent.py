"""Capture-only handling of consent UI. Never submit a privacy choice."""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops

from .snapshot_previews import PREVIEW_WIDTHS, preview_path


# A fixed panel is painted in *every* tile of a stitched screenshot. Use CSS
# for known hosts (including closed shadow roots and cross-origin frames) and
# check unbranded overlays again after scrolling. Strip these styles from the
# interactive archive, which has its own dialog handling.
CONSENT_GUARD = r"""() => {
  const known = [
    '#cmpwrapper', '#onetrust-consent-sdk', '#onetrust-banner-sdk',
    '#shopify-pc__banner', '#CybotCookiebotDialog', '#CybotCookiebotDialogBodyUnderlay',
    '#usercentrics-root', '#didomi-host', '.cky-consent-container', '.cky-overlay',
    '#iubenda-cs-banner', '#trustarc-consent-track', '#consent-bump',
    '#ip-guide-section:has(.ip-guide-bar__desc)',
    'iframe[id^="sp_message_iframe_"]', 'iframe[title*="consent" i]',
    'iframe[title*="cookie" i]', 'iframe[src*="consentmanager.net"]'
  ].join(',');
  const marker = 'data-monitor-consent';
  const targets = known + ',[' + marker + ']';
  // Script-driven entrance effects are absent from getAnimations(). A
  // stitched photo can otherwise be half transparent across the tile seam.
  const rules = targets + '{display:none!important}' +
    'motion-element.scroll-trigger.slide_in{opacity:1!important;transform:none!important}';
  const coverHost = el => {
    if (!el.isConnected || el.closest('[data-monitor-cover]')) return;
    const cover = document.createElement('div');
    cover.setAttribute('data-monitor-cover', '');
    cover.style.setProperty('display', 'none', 'important');
    el.replaceWith(cover);
    cover.appendChild(el);
  };
  const install = root => {
    if (root.querySelector('style[data-monitor-capture]')) return;
    const sheet = document.createElement('style');
    sheet.setAttribute('data-monitor-capture', '');
    sheet.textContent = rules;
    (root.head || root).appendChild(sheet);
    // A widget may mount after the last evaluate() but before the compositor
    // paints the PNG. Cover its host before the browser's next paint, even
    // if the shadow tree and its :host rules haven't been attached yet.
    const watch = new MutationObserver(records => {
      for (const record of records) {
        for (const el of record.addedNodes) {
          if (el.nodeType !== 1 || !el.isConnected) continue;
          if (el.id === 'cmpwrapper') coverHost(el);
          else for (const host of el.querySelectorAll('#cmpwrapper')) coverHost(host);
        }
      }
    });
    watch.observe(root, {childList:true, subtree:true});
  };
  const privacy = /\bcookies?\b|we (?:value|respect) your privacy|privacy (?:choices|preferences|settings)|consent preferences|隐私偏好|隐私设置|我们重视您的隐私/i;
  const action = /accept|reject|decline|allow all|agree|manage (?:choices|preferences)|cookie settings|同意|接受|拒绝|允许|管理偏好/i;
  const dialogs = 'dialog,[role="dialog"],[role="alertdialog"],[aria-modal="true"]';
  const candidates = dialogs + ',[id*="cookie" i],[class*="cookie" i],[id*="consent" i],' +
    '[class*="consent" i],[id*="privacy" i],[class*="privacy" i],button,[role="button"]';
  const scan = root => {
    install(root);
    for (const el of root.querySelectorAll(candidates)) {
      if (el.matches('button,[role="button"]') && !action.test(el.textContent)) continue;
      for (let node = el; node && !node.matches('body,html,main'); node = node.parentElement) {
        if (node.hasAttribute(marker)) break;
        const dialog = node.matches(dialogs);
        if (!dialog && !['fixed','sticky'].includes(getComputedStyle(node).position)) continue;
        const label = node.innerText || '';
        if (label.length > 5000 || !privacy.test(label) || !action.test(label)) continue;
        if (node.querySelector('main,[role="main"]')) break;
        // Prefer a dedicated modal wrapper if it also owns the backdrop.
        const parent = node.parentElement;
        const wrapper = parent && !parent.matches('body,html,main') &&
          getComputedStyle(parent).position === 'fixed' && parent.innerText === label;
        (wrapper ? parent : node).setAttribute(marker, '');
        break;
      }
    }
    // Consentmanager's shadow :host !important can beat even an inline
    // !important on the host. Hide it behind a separate rendering boundary.
    for (const el of root.querySelectorAll(targets)) {
      if (el.id === 'cmpwrapper' || getComputedStyle(el).display !== 'none') coverHost(el);
    }
  };
  scan(document);
  for (const el of document.querySelectorAll('*')) {
    if (el.shadowRoot && !el.matches(known)) scan(el.shadowRoot);
  }
  if (document.querySelector(targets)) {
    for (const el of [document.documentElement, document.body]) {
      if (!el) continue;
      const style = getComputedStyle(el);
      if (style.overflowY === 'hidden' || style.overflowY === 'clip' ||
          (el === document.body && style.position === 'fixed')) {
        el.setAttribute('data-monitor-unlock', '');
      }
    }
    const sheet = document.querySelector('style[data-monitor-capture]');
    if (sheet && !sheet.textContent.includes('data-monitor-unlock')) {
      sheet.textContent += '[data-monitor-unlock]{overflow-y:auto!important;height:auto!important}' +
        'body[data-monitor-unlock]{position:static!important}';
    }
  }
}"""


# Legacy body.innerText can contain a separate notice, links and buttons.
# Only remove a bounded block with both a notice and a consent action. Keep
# policy pages, footer links and commercial copy mentioning privacy intact.
_NOTICE = re.compile(
    r"^(?:we (?:value|respect) your privacy|(?:we|this (?:site|website)) use[s]? cookies\b|"
    r"cookies on (?:our|this) (?:site|website)|我们重视您的隐私|我们使用\s*cookie)", re.I,
)
_CONTROL = re.compile(
    r"^(?:(?:accept|reject|decline|allow)(?: all)?(?: cookies)?|cookie settings|"
    r"manage (?:choices|preferences)|(?:全部|全都)?(?:同意|拒绝|接受))[\s.!。]*$", re.I,
)
_NOTICE_LINE = re.compile(r"cookies?|privacy|preferences|consent|隐私|偏好|^×$", re.I)


def without_consent_text(text: str) -> str:
    lines = text.splitlines()
    kept = []
    i = 0
    while i < len(lines):
        if _NOTICE.match(lines[i].strip()):
            end = i
            for j in range(i + 1, min(i + 10, len(lines))):
                line = lines[j].strip()
                if _CONTROL.fullmatch(line):
                    end = j + 1
                elif line and not _NOTICE_LINE.search(line):
                    break
            if end > i:
                i = end
                continue
        kept.append(lines[i])
        i += 1
    return "\n".join(kept) if len(kept) != len(lines) else text


def repeated_panel(preview: Image.Image, tile_fraction: float) -> bool:
    """Look for repeated high-contrast content at the same x one viewport apart.

    Old CDP captures read innerText before rendering. Shadow DOM never
    appeared in that text, so check the cached top crop for a tiled panel.
    Ignore plain backgrounds and thin, repeated navigation bars.
    """
    width = 256
    gray = preview.convert("L").resize((width, 192))
    edges = ImageChops.difference(gray, ImageChops.offset(gray, 2, 0))
    edges = edges.point(lambda value: 255 if value >= 32 else 0)
    stride = round(width * tile_fraction)
    # The stitcher also overlaps adjacent tiles to crop sticky headers.
    for step in range(min(150, stride + 1), max(48, int(stride * .65)), -1):
        top = edges.crop((2, 0, width, min(step, gray.height - step)))
        bottom = edges.crop((2, step, width, step + top.height))
        # Fractional scaling during stitching can shift a row by one pixel.
        shifted = edges.crop((2, step + 1, width, step + top.height + 1))
        shared = ImageChops.darker(top, ImageChops.lighter(bottom, shifted))
        if shared.histogram()[255] < 110:
            continue
        for x in range(0, 180, 22):
            box = (x, 0, x + 78, top.height)
            match = shared.crop(box)
            count = match.histogram()[255]
            if count < 110 or sum(match.getprojection()[1]) < 20:
                continue
            total = top.crop(box).histogram()[255] + bottom.crop(box).histogram()[255]
            if 2 * count >= .70 * total:
                return True
    return False


@lru_cache(maxsize=2048)
def _legacy_panel(path: Path, tile_fraction: float) -> bool:
    # Capture filenames are immutable. Never decode a full-page PNG on a
    # timeline request, or depend on the screenshot still being available.
    try:
        with Image.open(path) as preview:
            return repeated_panel(preview, tile_fraction)
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def _has_panel(root: Path, filename: str | None, meta: dict) -> bool:
    tiles = (meta.get("media") or {}).get("chunked_screenshot") or {}
    if not filename or meta.get("consent_guard") or (tiles.get("chunks") or 0) < 2:
        return False
    width, height = tiles.get("width"), tiles.get("chunk_height")
    if not isinstance(width, (float, int)) or not isinstance(height, (float, int)) or width <= 0:
        return False
    path = preview_path(root / Path(filename).name, PREVIEW_WIDTHS[0])
    return path.is_file() and _legacy_panel(path, height / width)


def visual_exclusion(root: Path, current: dict, previous: dict) -> str:
    """Compare capture conditions, not the magnitude of the pixel diff."""
    def has_notice(item):
        text = item.get("text_excerpt") or ""
        return text != without_consent_text(text)

    if has_notice(current) != has_notice(previous):
        return "隐私提示遮挡了页面"
    a, b = current["meta"], previous["meta"]
    if _has_panel(root, current.get("screenshot_path"), a) != _has_panel(root, previous.get("screenshot_path"), b):
        return "截图中有重复浮层"
    if a.get("script_execution_disabled", False) != b.get("script_execution_disabled", False):
        return "两次采集的脚本渲染模式不同"
    return ""
