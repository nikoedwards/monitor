"""Web page snapshot engine: visual capture, offline archive, and change analysis.

Capture strategy (first that works wins):
  1. Playwright Chromium: full-page PNG plus a self-contained HTML archive.
  2. Installed Edge/Chrome: PNG plus a limited HTML fallback.
  Failed browser captures raise SnapshotCaptureError so the scheduler can retry.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
import zlib
from difflib import SequenceMatcher
from html import escape as html_escape
from itertools import chain
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

from .browser_jobs import BROWSER_SLOT as CAPTURE_SLOT
from .browser_jobs import available_memory_mb as _available_memory_mb
from .browser_jobs import kill_process_tree
from .config import ROOT, SNAPSHOT_DIR
from .fetchers import _is_blocked_host
from .snapshot_consent import CONSENT_GUARD, without_consent_text
from .util import clean_text

_PLAYWRIGHT_AVAILABLE: bool | None = None
logger = logging.getLogger(__name__)

ARCHIVE_TOTAL_LIMIT = 30_000_000
ARCHIVE_RESOURCE_LIMIT = 6_000_000
ARCHIVE_RESOURCE_COUNT_LIMIT = 160
ARCHIVE_REPLAY_VERSION = 5
ARCHIVE_IMAGE_OPTIMIZE_THRESHOLD = 96_000
ARCHIVE_IMAGE_MAX_DIMENSION = 1600
ARCHIVE_IMAGE_WEBP_QUALITY = 78
CAPTURE_MAX_ATTEMPTS = 2
CAPTURE_RETRY_DELAYS_MS = (2_000,)
# Chromium routinely needs several hundred MB at startup. Keep a large safety
# margin on small VPS hosts so a screenshot cannot take down SSH/Docker itself.
# The production container is capped at 640 MB. The 320 MB floor reserves
# roughly 160 MB for the API, 120 MB for Chromium startup, and 40 MB for one
# screenshot tile and its temporary PNG. Larger pages are stitched tile by
# tile, so their height does not multiply the browser raster allocation.
CAPTURE_MIN_AVAILABLE_MB = int(os.environ.get("MONITOR_CAPTURE_MIN_AVAILABLE_MB", "320"))
CAPTURE_SAFE_MEMORY_MB = int(os.environ.get("MONITOR_CAPTURE_SAFE_MEMORY_MB", "768"))
CAPTURE_CHUNK_MAX_HEIGHT = int(os.environ.get("MONITOR_CAPTURE_CHUNK_MAX_HEIGHT", "900"))
CAPTURE_EMERGENCY_VIEWPORT_WIDTH = int(
    os.environ.get("MONITOR_CAPTURE_EMERGENCY_VIEWPORT_WIDTH", "1024")
)
CAPTURE_EMERGENCY_CHUNK_MAX_HEIGHT = int(
    os.environ.get("MONITOR_CAPTURE_EMERGENCY_CHUNK_MAX_HEIGHT", "420")
)
CAPTURE_EMERGENCY_MAX_STITCH_HEIGHT = int(
    os.environ.get("MONITOR_CAPTURE_EMERGENCY_MAX_STITCH_HEIGHT", "8000")
)
CAPTURE_MAX_STITCH_HEIGHT = int(os.environ.get("MONITOR_CAPTURE_MAX_STITCH_HEIGHT", "16000"))
CAPTURE_NAVIGATION_TIMEOUT_MS = 15_000
CAPTURE_RENDER_WAIT_TIMEOUT_MS = 8_000
CAPTURE_JOB_TIMEOUT_SECONDS = int(os.environ.get("MONITOR_CAPTURE_JOB_TIMEOUT_SECONDS", "90"))
CAPTURE_START_HEADROOM_MB = int(os.environ.get("MONITOR_CAPTURE_START_HEADROOM_MB", "192"))
CAPTURE_RESERVE_MB = int(os.environ.get("MONITOR_CAPTURE_RESERVE_MB", "96"))
CAPTURE_IO_FULL_LIMIT = float(os.environ.get("MONITOR_CAPTURE_IO_FULL_LIMIT", "35"))
CAPTURE_ISOLATED = os.environ.get("MONITOR_CAPTURE_ISOLATED", "0").strip().lower() in {"1", "true", "yes"}
_CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.I)
_ARCHIVE_GUARD_MARKER = f'data-monitor-archive-guard="{ARCHIVE_REPLAY_VERSION}"'
_ARCHIVE_GUARD_TAG_RE = re.compile(
    r'<script\b[^>]*data-monitor-archive-guard="\d+"[^>]*>.*?</script>',
    re.I | re.S,
)
_ARCHIVE_SCRIPT_TAG_RE = re.compile(r"<script\b(?P<attrs>[^>]*)>(?P<body>.*?)</script>", re.I | re.S)
_ARCHIVE_DATA_IMAGE_RE = re.compile(
    r"data:(?P<mime>image/(?:png|jpe?g|webp|avif));base64,(?P<payload>[A-Za-z0-9+/=]+)",
    re.I,
)
_FALLBACK_FONT_CACHE: dict[bool, object] = {}


class SnapshotCaptureError(RuntimeError):
    """A rendered page is not a trustworthy visual snapshot and must not be persisted."""


class SnapshotResourceDeferred(SnapshotCaptureError):
    """Host pressure interrupted a capture that should be retried after cooldown."""


class SnapshotCaptureBusy(RuntimeError):
    """A Chromium capture is already running in this process."""


def _io_pressure_percent() -> float | None:
    """Measure how much of the last ten seconds all runnable work waited on I/O."""
    try:
        full = next(line for line in Path("/proc/pressure/io").read_text().splitlines() if line.startswith("full "))
        return float(full.split()[1].removeprefix("avg10="))
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def _capture_error_reason(status: int | None, page_url: str, body_text: str) -> str:
    """Return a reason when Chromium rendered a transient block/error page instead of the target."""
    normalized = clean_text(body_text or "").casefold()
    if (page_url or "").casefold().startswith(("chrome-error://", "edge-error://")):
        return "browser navigation error page"
    if status in {401, 403, 407, 408, 425, 429} or (status is not None and status >= 500):
        return f"HTTP {status} returned by rendered page"
    if len(normalized) <= 1_000:
        if "local_rate_limited" in normalized:
            return "local_rate_limited"
        if re.fullmatch(
            r"(?:rate[_ -]?limited|too many requests|429(?: too many requests)?|"
            r"service (?:temporarily )?unavailable|bad gateway|gateway timeout|"
            r"access denied|forbidden|this site can(?:not|'t) be reached)",
            normalized,
            re.I,
        ):
            return normalized
    return ""


def _inspect_playwright_page(page, response) -> str:
    try:
        status = int(response.status) if response is not None else None
    except Exception:
        status = None
    try:
        body_text = page.locator("body").inner_text(timeout=2_000)
    except Exception:
        body_text = ""
    return _capture_error_reason(status, page.url or "", body_text)


def _wait_for_loading_overlay(page) -> None:
    """Let a viewport-covering loader finish before capturing the page beneath it."""
    # Pocket's Preloadify layer is aria-hidden and ignores pointer events.
    # Hit testing and body.innerText both see through it while it is still white.
    blocked = """() => {
      if (document.readyState === 'loading' || !document.body) return true;
      const loaders = document.querySelectorAll(
        '.c-preloaderapp, #preloader, .preloader, #loading-screen, .loading-screen, .loading-overlay'
      );
      return Array.from(loaders).some(loader => {
        const rect = loader.getBoundingClientRect();
        return rect.left <= 1 && rect.top <= 1 &&
          rect.right >= document.documentElement.clientWidth - 1 && rect.bottom >= innerHeight - 1 &&
          loader.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
      });
    }"""
    deadline = time.monotonic() + CAPTURE_RENDER_WAIT_TIMEOUT_MS / 1000
    while page.evaluate(blocked):
        if time.monotonic() >= deadline:
            raise SnapshotCaptureError("全屏加载层未消失，截图暂缓")
        page.wait_for_timeout(200)


_ARCHIVE_REPLAY_GUARD = r"""
(() => {
  if (window.__monitorArchiveReplayGuardV5) return;
  window.__monitorArchiveReplayGuardV5 = true;

  const blocked = () => Promise.reject(new Error('Archived page: network access disabled'));
  try { window.fetch = blocked; } catch (_) {}
  try { XMLHttpRequest.prototype.open = function () { throw new Error('Archived page: network access disabled'); }; } catch (_) {}

  const cookieSelector = [
    '#onetrust-banner-sdk',
    '#onetrust-consent-sdk',
    '#shopify-pc__banner',
    '[id*="shopify-pc__banner" i]',
    '[class*="shopify-pc__banner" i]',
    '[id*="cookie" i]',
    '[class*="cookie" i]',
    '[data-testid*="cookie" i]',
    '[aria-label*="cookie" i]',
    '[id*="consent-banner" i]',
    '[class*="consent-banner" i]',
    '[data-testid*="consent-banner" i]',
    '[aria-label*="consent banner" i]'
  ].join(',');
  const dialogSelector = [
    '[role="dialog"]',
    '[role="alertdialog"]',
    '[aria-modal="true"]',
    'dialog',
    '[data-testid="POPUP"]',
    '[data-testid*="popup"]',
    '[data-testid*="modal"]',
    '[class*="popup"]',
    '[class*="modal"]',
    '[id*="popup"]',
    '[id*="modal"]',
    cookieSelector
  ].join(',');
  const semanticDialogSelector = '[role="dialog"],[role="alertdialog"],[aria-modal="true"],dialog';
  const controlSelector = 'button,[role="button"],a,input[type="button"],input[type="reset"],input[type="submit"]';
  const dismissedDialogKeys = new Set();
  const dismissedDialogSelectors = new Set();
  const dismissalStyle = document.createElement('style');
  dismissalStyle.setAttribute('data-monitor-archive-dismissals', '');
  (document.head || document.documentElement).appendChild(dismissalStyle);
  const scrollUnlockStyle = document.createElement('style');
  scrollUnlockStyle.setAttribute('data-monitor-archive-scroll-unlock', '');
  scrollUnlockStyle.textContent = `
    html[data-monitor-archive-scroll-unlocked] {
      overflow-y: auto !important;
      position: static !important;
      top: auto !important;
      height: auto !important;
      max-height: none !important;
      width: auto !important;
      padding-right: 0 !important;
    }
    body[data-monitor-archive-scroll-unlocked] {
      overflow: visible !important;
      overflow-y: visible !important;
      position: static !important;
      top: auto !important;
      right: auto !important;
      bottom: auto !important;
      left: auto !important;
      height: auto !important;
      max-height: none !important;
      width: auto !important;
      padding-right: 0 !important;
      margin-right: 0 !important;
      touch-action: auto !important;
      overscroll-behavior: auto !important;
    }
  `;
  (document.head || document.documentElement).appendChild(scrollUnlockStyle);

  const controlLabel = (control) => [
    control.getAttribute('aria-label'),
    control.getAttribute('title'),
    control.getAttribute('data-testid'),
    control.id,
    typeof control.className === 'string' ? control.className : '',
    control.value,
    control.textContent
  ].filter(Boolean).join(' ').replace(/\s+/g, ' ').trim();

  const isCloseControl = (control) => {
    const label = controlLabel(control);
    return /(?:^|[\s_-])(close|dismiss)(?:$|[\s_-])|关闭|關閉|取消|klaviyo-close|modal-close|popup-close/i.test(label)
      || /^[x×✕✖]$/i.test(label);
  };

  const isCookieDismissControl = (control) => {
    const label = controlLabel(control);
    return /\b(?:accept|reject|decline|agree|allow|continue|save|confirm|okay|ok|close|dismiss)\b|\bgot\s+it\b|接受|同意|允许|允許|拒绝|拒絕|不同意|仅必要|僅必要|只允许必要|只允許必要|保存(?:设置|設置|偏好)?|继续|繼續|知道了|我知道了|关闭|關閉/i.test(label);
  };

  const overlayFor = (dialog) => {
    let node = dialog;
    for (let depth = 0; node && depth < 5; depth += 1, node = node.parentElement) {
      try {
        if (getComputedStyle(node).position === 'fixed') return node;
      } catch (_) {}
    }
    return dialog;
  };

  const dialogKey = (dialog) => {
    for (const attribute of ['aria-label', 'data-testid', 'id']) {
      const value = String(dialog.getAttribute(attribute) || '').trim();
      if (value) return `${attribute}:${value}`;
    }
    const text = String(dialog.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 160);
    return text ? `text:${text}` : '';
  };

  const escapedAttribute = (value) => String(value).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  const dialogCssSelector = (dialog) => {
    const ariaLabel = String(dialog.getAttribute('aria-label') || '').trim();
    if (ariaLabel) {
      const value = escapedAttribute(ariaLabel);
      return `[aria-label="${value}"]`;
    }
    const testId = String(dialog.getAttribute('data-testid') || '').trim();
    if (testId) return `[data-testid="${escapedAttribute(testId)}"]`;
    const id = String(dialog.id || '').trim();
    if (id) return `[id="${escapedAttribute(id)}"]`;
    return '';
  };

  const refreshDismissalStyle = () => {
    dismissalStyle.textContent = dismissedDialogSelectors.size
      ? `${Array.from(dismissedDialogSelectors).join(',')}{display:none!important;visibility:hidden!important;pointer-events:none!important;}`
      : '';
  };

  const hideOverlay = (overlay) => {
    if (!overlay || !overlay.isConnected) return;
    if (overlay.style.getPropertyValue('display') !== 'none' || overlay.style.getPropertyPriority('display') !== 'important') {
      overlay.style.setProperty('display', 'none', 'important');
    }
    if (overlay.style.getPropertyValue('visibility') !== 'hidden' || overlay.style.getPropertyPriority('visibility') !== 'important') {
      overlay.style.setProperty('visibility', 'hidden', 'important');
    }
    if (overlay.style.getPropertyValue('pointer-events') !== 'none' || overlay.style.getPropertyPriority('pointer-events') !== 'important') {
      overlay.style.setProperty('pointer-events', 'none', 'important');
    }
    if (overlay.getAttribute('aria-hidden') !== 'true') overlay.setAttribute('aria-hidden', 'true');
    if (overlay.getAttribute('data-monitor-archive-dismissed') !== 'true') overlay.setAttribute('data-monitor-archive-dismissed', 'true');
  };

  const restoreScroll = () => {
    const commonOverrides = {
      position: 'static',
      top: 'auto',
      right: 'auto',
      bottom: 'auto',
      left: 'auto',
      height: 'auto',
      'max-height': 'none',
      width: 'auto',
      'padding-right': '0px',
      'touch-action': 'auto',
      'overscroll-behavior': 'auto'
    };
    for (const element of [document.documentElement, document.body]) {
      if (!element) continue;
      if (element.getAttribute('data-monitor-archive-scroll-unlocked') !== 'true') {
        element.setAttribute('data-monitor-archive-scroll-unlocked', 'true');
      }
      const overrides = element === document.documentElement
        ? { ...commonOverrides, 'overflow-x': 'hidden', 'overflow-y': 'auto' }
        : { ...commonOverrides, 'overflow-x': 'visible', 'overflow-y': 'visible' };
      for (const property of [
        'overflow-x', 'overflow-y', 'position', 'top', 'right', 'bottom', 'left',
        'height', 'max-height', 'width', 'max-width', 'padding-right', 'margin-right',
        'touch-action', 'overscroll-behavior'
      ]) {
        const safeValue = overrides[property];
        if (safeValue !== undefined) {
          if (element.style.getPropertyValue(property) !== safeValue || element.style.getPropertyPriority(property) !== 'important') {
            element.style.setProperty(property, safeValue, 'important');
          }
        } else if (element.style.getPropertyValue(property)) {
          element.style.removeProperty(property);
        }
      }
      element.removeAttribute('data-scroll-locked');
      element.removeAttribute('data-kl-scroll-locking-modal');
      element.removeAttribute('data-lenis-prevent');
    }
  };

  const enforceDismissedDialogs = () => {
    restoreScroll();
    if (dismissedDialogKeys.size) {
      for (const dialog of document.querySelectorAll(dialogSelector)) {
        if (dismissedDialogKeys.has(dialogKey(dialog))) hideOverlay(overlayFor(dialog));
      }
    }
  };

  const dismiss = (dialog, key = dialogKey(dialog)) => {
    if (key) dismissedDialogKeys.add(key);
    const cssSelector = dialog ? dialogCssSelector(dialog) : '';
    if (cssSelector) {
      dismissedDialogSelectors.add(cssSelector);
      refreshDismissalStyle();
    }
    if (!dialog || !dialog.isConnected) {
      enforceDismissedDialogs();
      return;
    }
    const overlay = overlayFor(dialog);
    try {
      if (overlay.tagName === 'DIALOG' && typeof overlay.close === 'function') overlay.close();
    } catch (_) {}
    hideOverlay(overlay);
    restoreScroll();
  };

  document.addEventListener('submit', (event) => event.preventDefault(), true);
  document.addEventListener('click', (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    const link = target.closest('a[data-archive-href]');
    if (link) event.preventDefault();

    const control = target.closest(controlSelector);
    if (!control) return;
    const closeControl = isCloseControl(control);
    const candidateCookie = control.closest(cookieSelector);
    const cookie = candidateCookie === document.body || candidateCookie === document.documentElement
      ? null
      : candidateCookie;
    const dialog = cookie && (closeControl || isCookieDismissControl(control))
      ? cookie
      : closeControl
        ? control.closest(semanticDialogSelector) || control.closest(dialogSelector)
        : null;
    if (!dialog) return;
    const key = dialogKey(dialog);
    setTimeout(() => {
      dismiss(dialog, key);
    }, 0);
  }, true);
  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Escape') return;
    const dialogs = Array.from(document.querySelectorAll(dialogSelector)).filter((dialog) => {
      try { return getComputedStyle(dialog).display !== 'none'; } catch (_) { return true; }
    });
    const dialog = dialogs[dialogs.length - 1];
    if (dialog) setTimeout(() => dismiss(dialog), 0);
  }, true);
  new MutationObserver(enforceDismissedDialogs).observe(document.documentElement, {
    subtree: true,
    childList: true
  });
  const observeScrollRoot = (element) => {
    if (!element || element.hasAttribute('data-monitor-archive-scroll-observed')) return;
    element.setAttribute('data-monitor-archive-scroll-observed', 'true');
    new MutationObserver(restoreScroll).observe(element, {
      attributes: true,
      attributeFilter: ['style', 'data-scroll-locked', 'data-kl-scroll-locking-modal', 'data-lenis-prevent']
    });
  };
  const initializeScrollRestore = () => {
    restoreScroll();
    observeScrollRoot(document.documentElement);
    observeScrollRoot(document.body);
  };
  initializeScrollRestore();
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initializeScrollRestore, { once: true });
  }
  window.addEventListener('load', initializeScrollRestore, { once: true });
  for (const delay of [0, 100, 500, 1500]) setTimeout(initializeScrollRestore, delay);
})();
""".strip()


def _archive_guard_tag() -> str:
    return f'<script {_ARCHIVE_GUARD_MARKER}>{_ARCHIVE_REPLAY_GUARD}</script>'


def _optimize_archive_image(mime: str, body: bytes) -> tuple[str, bytes]:
    """Shrink raster assets for replay; the lossless PNG screenshot remains the visual source of truth."""
    if len(body) < ARCHIVE_IMAGE_OPTIMIZE_THRESHOLD:
        return mime, body
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(body)) as source:
            if bool(getattr(source, "is_animated", False)):
                return mime, body
            image = ImageOps.exif_transpose(source)
            image.thumbnail(
                (ARCHIVE_IMAGE_MAX_DIMENSION, ARCHIVE_IMAGE_MAX_DIMENSION),
                Image.Resampling.LANCZOS,
            )
            has_alpha = "A" in image.getbands()
            image = image.convert("RGBA" if has_alpha else "RGB")
            output = io.BytesIO()
            image.save(
                output,
                format="WEBP",
                quality=ARCHIVE_IMAGE_WEBP_QUALITY,
                method=4,
            )
            optimized = output.getvalue()
            if len(optimized) >= len(body) * 0.92:
                return mime, body
            return "image/webp", optimized
    except Exception:
        return mime, body


def _optimize_archive_data_images(content: str) -> str:
    """Re-encode data-URI images in archives already stored on the persistent volume."""
    cache: dict[str, str] = {}

    def replace(match: re.Match) -> str:
        value = match.group(0)
        cached = cache.get(value)
        if cached is not None:
            return cached
        try:
            body = base64.b64decode(match.group("payload"), validate=True)
        except Exception:
            cache[value] = value
            return value
        mime, optimized = _optimize_archive_image(match.group("mime").lower(), body)
        replacement = _data_uri(mime, optimized)
        cache[value] = replacement
        return replacement

    return _ARCHIVE_DATA_IMAGE_RE.sub(replace, content)


def _move_archive_scripts_to_body(content: str) -> str:
    """Let archived markup and styles paint before original site scripts initialize."""
    scripts: list[str] = []

    def collect(match: re.Match) -> str:
        attrs = match.group("attrs")
        if "data-monitor-archive-guard" in attrs.lower():
            return match.group(0)
        if re.search(r"\bsrc\s*=", attrs, re.I) and not re.search(r"\b(?:async|defer)\b", attrs, re.I):
            attrs = f"{attrs} defer"
        scripts.append(f"<script{attrs}>{match.group('body')}</script>")
        return ""

    updated = _ARCHIVE_SCRIPT_TAG_RE.sub(collect, content)
    if not scripts:
        return updated
    closing_body = re.search(r"</body\s*>", updated, re.I)
    block = "".join(scripts)
    if closing_body:
        return updated[:closing_body.start()] + block + updated[closing_body.start():]
    return updated + block


def upgrade_snapshot_archives(root: Path = SNAPSHOT_DIR) -> int:
    """Upgrade stored archives once: fast raster assets, non-blocking scripts, current guard."""
    root.mkdir(parents=True, exist_ok=True)
    marker = _ARCHIVE_GUARD_MARKER.encode("utf-8")
    tag = _archive_guard_tag()
    upgraded = 0
    for path in root.glob("*.html"):
        temporary = path.with_name(f".{path.name}.archive-upgrade.tmp")
        try:
            with path.open("rb") as handle:
                if marker in handle.read(262_144):
                    continue
            content = path.read_text(encoding="utf-8")
            content = _ARCHIVE_GUARD_TAG_RE.sub("", content)
            content = _optimize_archive_data_images(content)
            content = _move_archive_scripts_to_body(content)
            head = re.search(r"<head(?:\s[^>]*)?>", content, re.I)
            if head:
                content = content[:head.end()] + tag + content[head.end():]
            else:
                content = tag + content
            temporary.write_text(content, encoding="utf-8")
            os.replace(temporary, path)
            upgraded += 1
        except Exception:
            # Preflight mounts production snapshots read-only. If the
            # migration cannot write its temporary file, cleanup must not
            # turn that expected limitation into a startup failure.
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            logger.exception("Failed to upgrade archived snapshot %s", path)
    return upgraded


def text_hash(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _prepare_page_for_full_capture(page) -> dict:
    """Scroll through the document so lazy media is loaded before capture."""
    media = page.evaluate(
        """
        async () => {
          const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
          const copyAttr = (element, source, target) => {
            const value = element.getAttribute(source);
            const current = element.getAttribute(target);
            if (value && (!current || current.startsWith('data:image/'))) element.setAttribute(target, value);
          };
          const isNearViewport = (element) => {
            const rect = element.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0 && rect.bottom >= -window.innerHeight * 0.25 && rect.top <= window.innerHeight * 1.25;
          };
          const promoteVisibleMedia = () => {
            for (const image of Array.from(document.querySelectorAll('img')).filter(isNearViewport)) {
              image.loading = 'eager';
              copyAttr(image, 'data-src', 'src');
              copyAttr(image, 'data-lazy-src', 'src');
              copyAttr(image, 'data-original', 'src');
              copyAttr(image, 'data-srcset', 'srcset');
              copyAttr(image, 'data-lazy-srcset', 'srcset');
            }
            for (const source of Array.from(document.querySelectorAll('picture source, video source')).filter((source) => isNearViewport(source.parentElement || source))) {
              copyAttr(source, 'data-src', 'src');
              copyAttr(source, 'data-srcset', 'srcset');
            }
            for (const frame of Array.from(document.querySelectorAll('iframe')).filter(isNearViewport)) {
              frame.loading = 'eager';
              copyAttr(frame, 'data-src', 'src');
            }
            for (const video of Array.from(document.querySelectorAll('video')).filter(isNearViewport)) {
              video.preload = 'auto';
              video.muted = true;
              copyAttr(video, 'data-src', 'src');
              copyAttr(video, 'data-poster', 'poster');
              try { video.load(); } catch (_) {}
              try {
                const play = video.play();
                if (play) play.catch(() => {});
              } catch (_) {}
            }
            for (const element of Array.from(document.querySelectorAll('[data-bg], [data-background], [data-background-image]')).filter(isNearViewport)) {
              const value = element.getAttribute('data-bg') || element.getAttribute('data-background') || element.getAttribute('data-background-image');
              if (value && !element.style.backgroundImage) {
                element.style.backgroundImage = value.startsWith('url(') ? value : `url("${value.replaceAll('"', '\\"')}")`;
              }
            }
          };
          const waitForVisibleImages = async () => {
            const pending = Array.from(document.images).filter((image) => isNearViewport(image) && !image.complete);
            if (!pending.length) {
              await sleep(350);
              return;
            }
            const settled = Promise.all(pending.map((image) => new Promise((resolve) => {
              image.addEventListener('load', resolve, { once: true });
              image.addEventListener('error', resolve, { once: true });
            })));
            await Promise.race([settled, sleep(1800)]);
            await sleep(250);
          };

          promoteVisibleMedia();
          await waitForVisibleImages();
          let stableBottomPasses = 0;
          let previousHeight = 0;
          const deadline = Date.now() + 45000;
          for (let step = 0; step < 120 && Date.now() < deadline; step += 1) {
            const root = document.documentElement;
            const height = Math.max(root.scrollHeight, document.body?.scrollHeight || 0);
            const distance = Math.max(window.innerHeight * 0.7, 560);
            const nextY = Math.min(window.scrollY + distance, Math.max(0, height - window.innerHeight));
            window.scrollTo(0, nextY);
            promoteVisibleMedia();
            await waitForVisibleImages();

            const newHeight = Math.max(root.scrollHeight, document.body?.scrollHeight || 0);
            const atBottom = window.scrollY + window.innerHeight >= newHeight - 4;
            if (atBottom) {
              await sleep(1000);
              promoteVisibleMedia();
              await waitForVisibleImages();
              const settledHeight = Math.max(root.scrollHeight, document.body?.scrollHeight || 0);
              stableBottomPasses = settledHeight <= Math.max(previousHeight, newHeight) + 4 ? stableBottomPasses + 1 : 0;
              previousHeight = settledHeight;
              if (stableBottomPasses >= 2) break;
            } else {
              stableBottomPasses = 0;
              previousHeight = newHeight;
            }
          }

          for (const video of document.querySelectorAll('video')) {
            try { video.pause(); } catch (_) {}
          }

          window.scrollTo(0, 0);
          await sleep(700);
          const renderedImages = Array.from(document.images).filter((image) => {
            const rect = image.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0;
          });
          return {
            images: document.images.length,
            loaded_images: Array.from(document.images).filter((image) => image.complete && image.naturalWidth > 0).length,
            rendered_images: renderedImages.length,
            loaded_rendered_images: renderedImages.filter((image) => image.complete && image.naturalWidth > 0).length,
            videos: document.querySelectorAll('video').length,
            iframes: document.querySelectorAll('iframe').length,
            height: Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0),
          };
        }
        """
    )
    return media


def _capture_chunk_height(available_memory_mb: int | None) -> int:
    """Choose a viewport tile height that leaves room for the API process."""
    if available_memory_mb is None:
        return min(CAPTURE_CHUNK_MAX_HEIGHT, 800)
    if available_memory_mb < CAPTURE_MIN_AVAILABLE_MB:
        return min(CAPTURE_EMERGENCY_CHUNK_MAX_HEIGHT, 420)
    if available_memory_mb < 420:
        return min(CAPTURE_CHUNK_MAX_HEIGHT, 520)
    if available_memory_mb < 600:
        return min(CAPTURE_CHUNK_MAX_HEIGHT, 700)
    return CAPTURE_CHUNK_MAX_HEIGHT


def _write_png_strips(path: Path, width: int, height: int, strips) -> None:
    """Encode one RGB strip at a time in a single PNG deflate stream."""
    with path.open("wb") as output:
        def chunk(kind, data):
            output.write(struct.pack(">I", len(data)))
            output.write(kind)
            output.write(data)
            output.write(struct.pack(">I", zlib.crc32(data, zlib.crc32(kind))))

        output.write(b"\x89PNG\r\n\x1a\n")
        chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        compressor = zlib.compressobj()
        stride = width * 3
        for strip in strips:
            pixels = memoryview(strip.tobytes())
            # Each PNG scanline starts with its filter byte (0 = unfiltered).
            scanlines = b"".join(b"\0" + pixels[i:i + stride] for i in range(0, len(pixels), stride))
            compressed = compressor.compress(scanlines)
            if compressed:
                chunk(b"IDAT", compressed)
        chunk(b"IDAT", compressor.flush())
        chunk(b"IEND", b"")


def _warm_lazy_media(page, chunk_height: int) -> None:
    """Trigger intersection observers before measuring an image-heavy page."""
    height = page.evaluate("""() => document.images.length >= 10 &&
        document.documentElement.offsetHeight > innerHeight * 2
        ? document.documentElement.offsetHeight : 0""")
    if not height:
        return
    # Bound the pass even on infinite-scroll pages. No extra PNGs or
    # resource archives are held by the low-memory worker.
    for y in range(0, min(int(height), chunk_height * 24), chunk_height):
        page.evaluate("(scrollY) => window.scrollTo({top: scrollY, behavior: 'instant'})", y)
        page.wait_for_timeout(135)
    page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
    page.wait_for_timeout(350)
    page.evaluate(CONSENT_GUARD)


def _settle_visible_media(page, timeout_ms: int) -> None:
    """Avoid comparing lazy placeholders with loaded photos on later visits."""
    page.evaluate("""(async (timeout) => {
      const pending = [];
      for (const image of document.images) {
        if (image.complete || !image.currentSrc && !image.src && !image.srcset) continue;
        const rect = image.getBoundingClientRect();
        if (!rect.width || !rect.height || rect.top >= innerHeight || rect.bottom <= 0 ||
            rect.left >= innerWidth || rect.right <= 0) continue;
        image.loading = 'eager';
        pending.push(image.decode().catch(() => {}));
      }
      if (pending.length) await Promise.race([
        Promise.all(pending), new Promise(resolve => setTimeout(resolve, timeout))
      ]);
    })""" + f"({timeout_ms})")


def _capture_chunked_screenshot(
    page, png_path: Path, chunk_height: int, *, max_height: int | None = None,
) -> dict:
    """Capture and stitch one viewport at a time, writing only the final PNG."""
    from PIL import Image

    page.evaluate(CONSENT_GUARD)
    _warm_lazy_media(page, chunk_height)
    dimensions = page.evaluate(
        """() => {
          // Overlap tiles by the height of top bars so their repeated pixels
          // are cropped without altering the page's sticky layout.
          let headerBottom = 0;
          for (let y = 1; y < innerHeight / 2; y += 24) {
            for (const el of document.elementsFromPoint(innerWidth / 2, y)) {
              if (!['fixed', 'sticky'].includes(getComputedStyle(el).position)) continue;
              const rect = el.getBoundingClientRect();
              if (rect.width >= innerWidth / 2 && rect.bottom <= innerHeight / 2) {
                headerBottom = Math.max(headerBottom, Math.ceil(rect.bottom));
              }
            }
          }
          return {
            width: Math.max(document.documentElement.scrollWidth, document.body?.scrollWidth || 0, innerWidth),
            height: Math.max(document.documentElement.scrollHeight, document.body?.scrollHeight || 0, innerHeight),
            viewport: innerHeight, headerBottom
          };
        }"""
    )
    width = max(1, min(int(dimensions.get("width") or 1440), 1440))
    document_height = max(1, int(dimensions.get("height") or chunk_height))
    max_height = max(1, max_height if max_height is not None else CAPTURE_MAX_STITCH_HEIGHT)
    scale = min(1.0, max_height / document_height)
    output_width = max(1, int(round(width * scale)))
    output_height = max(1, int(round(document_height * scale)))
    viewport_height = max(1, min(chunk_height, int(dimensions.get("viewport") or chunk_height)))
    stride = max(1, viewport_height - int(dimensions.get("headerBottom") or 0))
    positions = range(0, max(1, document_height - viewport_height + 1), stride)
    bottom = max(0, document_height - viewport_height)
    tail = (bottom,) if positions[-1] != bottom else ()
    chunks = 0

    def capture_strips():
        nonlocal chunks
        previous_end = 0
        # Keep the low-memory worker within its existing deadline even when
        # many media URLs are slow. Never promote offscreen media in bulk.
        media_budget_ms = 3000
        for y in chain(positions, tail):
            end = min(y + viewport_height, document_height)
            rows = round(end * scale) - round(previous_end * scale)
            source_top = previous_end - y
            previous_end = end
            if rows == 0:
                continue
            page.evaluate("(scrollY) => window.scrollTo({top: scrollY, left: 0, behavior: 'instant'})", y)
            page.wait_for_timeout(80)
            if media_budget_ms > 0:
                started = time.monotonic()
                _settle_visible_media(page, min(1500 if not chunks else 650, media_budget_ms))
                media_budget_ms -= round((time.monotonic() - started) * 1000)
            page.evaluate(CONSENT_GUARD)
            png_data = page.screenshot(full_page=False, animations="disabled", caret="hide")
            chunks += 1
            with Image.open(io.BytesIO(png_data)) as chunk:
                piece = chunk.crop((0, source_top, width, end - y)).convert("RGB")
                if piece.size != (output_width, rows):
                    piece = piece.resize(
                        (output_width, rows), Image.Resampling.LANCZOS,
                    )
                yield piece

    with tempfile.TemporaryDirectory(dir=png_path.parent, prefix=".stitch-") as directory:
        staged = Path(directory) / "capture.png"
        _write_png_strips(staged, output_width, output_height, capture_strips())
        page.evaluate("window.scrollTo(0, 0)")
        staged.replace(png_path)
    return {
        "width": width,
        "output_width": output_width,
        "height": output_height,
        "document_height": document_height,
        "chunk_height": viewport_height,
        "chunks": chunks,
        "scaled": scale < 1.0,
        "scale": round(scale, 4),
    }


def _resource_url_allowed(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and not _is_blocked_host(parsed.hostname or "")


def _mime_type(url: str, headers: dict | None = None) -> str:
    value = ((headers or {}).get("content-type") or "").split(";", 1)[0].strip().lower()
    if value:
        return value
    return mimetypes.guess_type(urlparse(url).path)[0] or "application/octet-stream"


def _data_uri(mime: str, body: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(body).decode('ascii')}"


def _capture_loaded_resource(cache: dict[str, tuple[str, bytes]], response) -> None:
    """Keep already-loaded page assets so archive creation rarely refetches them."""
    try:
        if response.status < 200 or response.status >= 400:
            return
        if response.request.resource_type not in {"stylesheet", "script", "image", "font"}:
            return
        url = urldefrag(response.url)[0]
        if not _resource_url_allowed(url) or url in cache:
            return
        length = int(response.headers.get("content-length") or 0)
        if length > ARCHIVE_RESOURCE_LIMIT:
            return
        body = response.body()
        if not body or len(body) > ARCHIVE_RESOURCE_LIMIT:
            return
        cache[url] = (_mime_type(url, response.headers), body)
    except Exception:
        return


def _archive_manifest(page) -> list[dict]:
    return page.evaluate(
        r"""
        () => {
          const result = [];
          const add = (url, kind) => {
            if (!url || !/^https?:/i.test(url)) return;
            if (!result.some((item) => item.url === url)) result.push({ url, kind });
          };
          for (const image of document.images) add(image.currentSrc || image.src, 'image');
          for (const input of document.querySelectorAll('input[type="image"]')) add(input.src, 'image');
          for (const link of document.querySelectorAll('link[rel~="stylesheet"]')) add(link.href, 'stylesheet');
          for (const script of document.querySelectorAll('script[src]')) add(script.src, 'script');
          for (const video of document.querySelectorAll('video[poster]')) add(video.poster, 'image');
          for (const image of document.querySelectorAll('svg image')) add(image.href?.baseVal || image.getAttribute('href'), 'image');
          const cssUrls = (value, base) => {
            for (const match of String(value || '').matchAll(/url\(\s*['"]?([^'"\)]+)['"]?\s*\)/gi)) {
              try { add(new URL(match[1], base).href, 'style-asset'); } catch (_) {}
            }
          };
          for (const style of document.querySelectorAll('style')) cssUrls(style.textContent, document.baseURI);
          for (const element of document.querySelectorAll('[style]')) cssUrls(element.getAttribute('style'), document.baseURI);
          return result.slice(0, 160);
        }
        """
    )


def _build_archive_resource_map(context, manifest: list[dict], loaded: dict[str, tuple[str, bytes]]) -> tuple[dict[str, str], dict]:
    resources: dict[str, str] = {}
    failures: list[str] = []
    loading: set[str] = set()
    total_bytes = 0

    def load(url: str, kind: str = "", depth: int = 0) -> str:
        nonlocal total_bytes
        clean_url = urldefrag(url)[0]
        if not clean_url or clean_url in resources:
            return resources.get(clean_url, "")
        if clean_url in loading or depth > 3 or not _resource_url_allowed(clean_url):
            return ""
        if len(resources) >= ARCHIVE_RESOURCE_COUNT_LIMIT or total_bytes >= ARCHIVE_TOTAL_LIMIT:
            return ""
        loading.add(clean_url)
        mime = ""
        body = b""
        try:
            if clean_url in loaded:
                mime, body = loaded[clean_url]
            else:
                response = context.request.get(clean_url, timeout=12000, fail_on_status_code=False)
                try:
                    if 200 <= response.status < 400:
                        length = int(response.headers.get("content-length") or 0)
                        if length <= ARCHIVE_RESOURCE_LIMIT:
                            body = response.body()
                            mime = _mime_type(clean_url, response.headers)
                finally:
                    response.dispose()
            if not body or len(body) > ARCHIVE_RESOURCE_LIMIT:
                failures.append(clean_url)
                return ""
            if mime == "text/css" or kind == "stylesheet":
                css = body.decode("utf-8", errors="replace")

                def replace_css(match: re.Match) -> str:
                    raw = match.group(2).strip()
                    if not raw or raw.startswith(("data:", "blob:", "#")):
                        return match.group(0)
                    nested = load(urljoin(clean_url, raw), "style-asset", depth + 1)
                    return f'url("{nested}")' if nested else "url(\"\")"

                body = _CSS_URL_RE.sub(replace_css, css).encode("utf-8")
                mime = "text/css"
            elif mime.startswith("image/"):
                mime, body = _optimize_archive_image(mime, body)
            if total_bytes + len(body) > ARCHIVE_TOTAL_LIMIT:
                failures.append(clean_url)
                return ""
            total_bytes += len(body)
            value = _data_uri(mime or _mime_type(clean_url), body)
            resources[clean_url] = value
            resources[url] = value
            return value
        except Exception:
            failures.append(clean_url)
            return ""
        finally:
            loading.discard(clean_url)

    for item in manifest[:ARCHIVE_RESOURCE_COUNT_LIMIT]:
        load(str(item.get("url") or ""), str(item.get("kind") or ""))
    return resources, {
        "resource_count": len({urldefrag(key)[0] for key in resources}),
        "resource_bytes": total_bytes,
        "resource_failures": len(set(failures)),
        "self_contained": True,
    }


def _serialize_archive(page, resources: dict[str, str], original_url: str) -> str:
    return page.evaluate(
        r"""
        ({ resources, originalUrl, guardScript, guardVersion }) => {
          const clone = document.documentElement.cloneNode(true);
          for (const cover of clone.querySelectorAll('[data-monitor-cover]')) cover.replaceWith(...cover.childNodes);
          for (const style of clone.querySelectorAll('style[data-monitor-capture]')) style.remove();
          for (const el of [clone, ...clone.querySelectorAll('[data-monitor-consent],[data-monitor-unlock]')]) {
            el.removeAttribute('data-monitor-consent');
            el.removeAttribute('data-monitor-unlock');
          }
          const head = clone.querySelector('head') || clone.insertBefore(document.createElement('head'), clone.firstChild);
          for (const base of clone.querySelectorAll('base')) base.remove();
          for (const refresh of clone.querySelectorAll('meta[http-equiv="refresh" i]')) refresh.remove();

          const csp = document.createElement('meta');
          csp.setAttribute('http-equiv', 'Content-Security-Policy');
          csp.setAttribute('content', "default-src 'none'; img-src data: blob:; style-src 'unsafe-inline' data:; font-src data:; script-src 'unsafe-inline' data: blob:; media-src data: blob:; connect-src 'none'; frame-src 'none'; form-action 'none'; base-uri 'none'; object-src 'none'");
          head.prepend(csp);

          const absolute = (value, base = document.baseURI) => {
            try { return new URL(value, base).href; } catch (_) { return ''; }
          };
          const mapped = (value, base = document.baseURI) => resources[absolute(value, base)] || resources[value] || '';
          const rewriteCss = (css, base = document.baseURI) => String(css || '').replace(/url\(\s*(['"]?)(.*?)\1\s*\)/gi, (_all, _quote, raw) => {
            if (!raw || /^(data:|blob:|#)/i.test(raw)) return `url("${raw}")`;
            return `url("${mapped(raw, base)}")`;
          });

          const liveImages = Array.from(document.querySelectorAll('img'));
          const clonedImages = Array.from(clone.querySelectorAll('img'));
          clonedImages.forEach((copy, index) => {
            const live = liveImages[index];
            const source = live?.currentSrc || live?.src || copy.getAttribute('src') || '';
            copy.setAttribute('src', mapped(source));
            copy.removeAttribute('srcset');
            copy.setAttribute('loading', 'eager');
          });
          const liveInputs = Array.from(document.querySelectorAll('input[type="image"]'));
          Array.from(clone.querySelectorAll('input[type="image"]')).forEach((copy, index) => copy.setAttribute('src', mapped(liveInputs[index]?.src || copy.getAttribute('src') || '')));
          const liveLinks = Array.from(document.querySelectorAll('link[rel~="stylesheet"]'));
          Array.from(clone.querySelectorAll('link[rel~="stylesheet"]')).forEach((copy, index) => {
            const value = mapped(liveLinks[index]?.href || copy.getAttribute('href') || '');
            if (value) copy.setAttribute('href', value); else copy.remove();
            copy.removeAttribute('integrity');
            copy.removeAttribute('crossorigin');
          });
          const liveScripts = Array.from(document.querySelectorAll('script[src]'));
          Array.from(clone.querySelectorAll('script[src]')).forEach((copy, index) => {
            const value = mapped(liveScripts[index]?.src || copy.getAttribute('src') || '');
            if (value) copy.setAttribute('src', value); else copy.remove();
            copy.removeAttribute('integrity');
            copy.removeAttribute('crossorigin');
            copy.removeAttribute('nonce');
          });
          Array.from(clone.querySelectorAll('script:not([src])')).forEach((script) => script.removeAttribute('nonce'));
          const replayBody = clone.querySelector('body') || clone.appendChild(document.createElement('body'));
          for (const script of Array.from(clone.querySelectorAll('script'))) {
            if (script.src && !script.hasAttribute('async') && !script.hasAttribute('defer')) script.setAttribute('defer', '');
            replayBody.appendChild(script);
          }
          Array.from(clone.querySelectorAll('style')).forEach((style) => { style.textContent = rewriteCss(style.textContent); });
          Array.from(clone.querySelectorAll('[style]')).forEach((element) => element.setAttribute('style', rewriteCss(element.getAttribute('style'))));

          const liveVideos = Array.from(document.querySelectorAll('video'));
          Array.from(clone.querySelectorAll('video')).forEach((copy, index) => {
            const live = liveVideos[index];
            copy.setAttribute('poster', mapped(live?.poster || copy.getAttribute('poster') || ''));
            copy.removeAttribute('src');
            copy.removeAttribute('autoplay');
            copy.setAttribute('controls', '');
            for (const source of copy.querySelectorAll('source')) source.remove();
          });
          for (const frame of Array.from(clone.querySelectorAll('iframe'))) {
            const placeholder = document.createElement('div');
            placeholder.textContent = '嵌入内容未离线保存';
            placeholder.setAttribute('style', 'display:flex;align-items:center;justify-content:center;min-height:120px;padding:16px;background:#f3f4f6;color:#6b7280;border:1px dashed #d1d5db;font:14px system-ui,sans-serif;');
            frame.replaceWith(placeholder);
          }
          for (const object of clone.querySelectorAll('object, embed')) object.remove();
          for (const source of clone.querySelectorAll('picture source')) source.remove();

          for (const anchor of clone.querySelectorAll('a[href]')) {
            const href = absolute(anchor.getAttribute('href') || '', originalUrl);
            if (href.includes('#') && href.split('#')[0] === originalUrl.split('#')[0]) {
              anchor.setAttribute('href', `#${href.split('#').slice(1).join('#')}`);
            } else {
              anchor.setAttribute('data-archive-href', href);
              anchor.setAttribute('href', '#');
            }
          }
          for (const form of clone.querySelectorAll('form')) form.setAttribute('action', '');

          const guard = document.createElement('script');
          guard.setAttribute('data-monitor-archive-guard', String(guardVersion));
          guard.textContent = guardScript;
          head.insertBefore(guard, csp.nextSibling);
          clone.setAttribute('data-monitor-archive-url', originalUrl);
          clone.setAttribute('data-monitor-archive-created-at', new Date().toISOString());
          return '<!doctype html>\n' + clone.outerHTML;
        }
        """,
        {
            "resources": resources,
            "originalUrl": original_url,
            "guardScript": _ARCHIVE_REPLAY_GUARD,
            "guardVersion": ARCHIVE_REPLAY_VERSION,
        },
    )


def _write_fallback_archive(
    filename: str,
    url: str,
    title: str,
    html: str,
    text: str,
    error: str = "",
    *,
    root: Path | None = None,
) -> str:
    """Write a limited offline HTML artifact when Playwright archiving is unavailable."""
    output_root = root or SNAPSHOT_DIR
    output_root.mkdir(parents=True, exist_ok=True)
    path = output_root / filename
    excerpt = "\n".join(clean_text(line) for line in (text or "").splitlines() if clean_text(line))[:30000]
    original = (html or "")[:3_000_000]
    page = f"""<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'none'; base-uri 'none'">
<title>{html_escape(title or url)}</title><style>body{{font:15px/1.6 system-ui,sans-serif;max-width:1000px;margin:32px auto;padding:0 24px;color:#111}}.note{{padding:12px;background:#fff7ed;border:1px solid #fed7aa;border-radius:8px}}pre{{white-space:pre-wrap}}details{{margin-top:24px}}</style></head><body>
<h1>{html_escape(title or url)}</h1><p>{html_escape(url)}</p><div class="note">该快照使用受限归档回退生成，部分样式和交互不可用。{html_escape(error)}</div>
<pre>{html_escape(excerpt)}</pre><details><summary>原始 HTML 源码</summary><pre>{html_escape(original)}</pre></details></body></html>"""
    path.write_text(page, encoding="utf-8")
    return filename


def _capture_visible_text(page) -> str:
    page.evaluate(CONSENT_GUARD)
    text = page.evaluate("(document.body?.innerText || '').slice(0, 200000)")
    if not text.strip():
        raise SnapshotCaptureError("移除隐私提示后页面没有可见正文，截图暂缓")
    return text


def _playwright_capture(
    url: str,
    png_path: Path,
    html_path: Path,
    source_html: str = "",
    *,
    safe_mode: bool = False,
) -> dict | None:
    global _PLAYWRIGHT_AVAILABLE
    if _PLAYWRIGHT_AVAILABLE is False:
        return None
    try:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except Exception:
        _PLAYWRIGHT_AVAILABLE = False
        return None
    browser = None
    context = None
    page = None
    try:
        with sync_playwright() as pw:
            browser_options = {
                "headless": True,
                "timeout": CAPTURE_NAVIGATION_TIMEOUT_MS,
                "args": [
                    "--disable-dev-shm-usage", "--no-sandbox", "--disable-extensions",
                    "--disable-background-networking", "--disable-sync", "--renderer-process-limit=1",
                    "--disable-gpu",
                ],
            }
            try:
                # Production Docker images install Playwright's pinned
                # Chromium under PLAYWRIGHT_BROWSERS_PATH.
                browser = pw.chromium.launch(**browser_options)
            except Exception:
                # Desktop installs may only have Edge/Chrome available.
                candidates = _browser_candidates()
                if not candidates:
                    raise
                browser_options["executable_path"] = candidates[0]
                browser = pw.chromium.launch(**browser_options)
            capture_memory_mb = _available_memory_mb() if safe_mode else None
            chunk_height = _capture_chunk_height(capture_memory_mb) if safe_mode else 1200
            viewport_width = (
                min(CAPTURE_EMERGENCY_VIEWPORT_WIDTH, 1440)
                if capture_memory_mb is not None
                and capture_memory_mb < CAPTURE_MIN_AVAILABLE_MB
                else 1440
            )
            context = browser.new_context(viewport={"width": viewport_width, "height": chunk_height})
            loaded: dict[str, tuple[str, bytes]] = {}
            navigation_error = ""
            archive_error = ""
            archive_meta: dict = {"self_contained": False}
            page = None
            capture_error = ""
            attempt_count = 0
            source_html_fallback = False
            for attempt_count in range(1, CAPTURE_MAX_ATTEMPTS + 1):
                if page is not None:
                    page.close()
                page = context.new_page()
                loaded.clear()
                if not safe_mode:
                    page.on("response", lambda response: _capture_loaded_resource(loaded, response))
                navigation_error = ""
                response = None
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=CAPTURE_NAVIGATION_TIMEOUT_MS)
                except PlaywrightTimeoutError as exc:
                    navigation_error = str(exc)[:300]
                capture_error = _inspect_playwright_page(page, response)
                if not capture_error:
                    try:
                        page.wait_for_function(
                            "() => document.body && document.body.innerText.length > 100 && document.documentElement.scrollHeight > window.innerHeight",
                            timeout=CAPTURE_RENDER_WAIT_TIMEOUT_MS,
                        )
                    except PlaywrightTimeoutError:
                        page.wait_for_timeout(2000)
                    capture_error = _inspect_playwright_page(page, response)
                if not capture_error:
                    break
                if attempt_count < CAPTURE_MAX_ATTEMPTS:
                    page.wait_for_timeout(CAPTURE_RETRY_DELAYS_MS[attempt_count - 1])
            if capture_error and source_html:
                if page is not None:
                    page.close()
                page = context.new_page()
                loaded.clear()
                if not safe_mode:
                    page.on("response", lambda response: _capture_loaded_resource(loaded, response))
                source_served = False

                def serve_fetched_document(route):
                    nonlocal source_served
                    if not source_served and route.request.resource_type == "document":
                        source_served = True
                        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=source_html)
                    else:
                        route.continue_()

                page.route("**/*", serve_fetched_document)
                response = None
                navigation_error = ""
                try:
                    response = page.goto(url, wait_until="domcontentloaded", timeout=CAPTURE_NAVIGATION_TIMEOUT_MS)
                except PlaywrightTimeoutError as exc:
                    navigation_error = str(exc)[:300]
                capture_error = _inspect_playwright_page(page, response)
                if not capture_error:
                    try:
                        page.wait_for_function(
                            "() => document.body && document.body.innerText.length > 100 && document.documentElement.scrollHeight > window.innerHeight",
                            timeout=CAPTURE_RENDER_WAIT_TIMEOUT_MS,
                        )
                    except PlaywrightTimeoutError:
                        page.wait_for_timeout(2000)
                    capture_error = _inspect_playwright_page(page, response)
                if not capture_error:
                    source_html_fallback = True
                    attempt_count += 1
            if capture_error:
                try:
                    browser.close()
                except Exception:
                    pass
                raise SnapshotCaptureError(
                    f"截图连续 {attempt_count} 次返回无效错误页：{capture_error}"
                )
            _wait_for_loading_overlay(page)
            if safe_mode:
                # On the small production host, avoid the expensive full-page
                # lazy-media pass and the in-memory resource archive. The
                # page is captured as bounded viewport tiles, so Chromium
                # never allocates one giant full-page raster.
                chunk_meta = _capture_chunked_screenshot(
                    page, png_path, chunk_height,
                    max_height=(CAPTURE_EMERGENCY_MAX_STITCH_HEIGHT
                                if capture_memory_mb is not None
                                and capture_memory_mb < CAPTURE_MIN_AVAILABLE_MB
                                else CAPTURE_MAX_STITCH_HEIGHT),
                )
                media = {
                    "safe_mode": True,
                    "available_memory_mb": capture_memory_mb,
                    "emergency_mode": bool(
                        capture_memory_mb is not None
                        and capture_memory_mb < CAPTURE_MIN_AVAILABLE_MB
                    ),
                    "viewport_width": viewport_width,
                    "chunked_screenshot": chunk_meta,
                }
                archive_url = url if source_html_fallback else (page.url or url)
                rendered_text = _capture_visible_text(page)
                _write_fallback_archive(
                    html_path.name,
                    archive_url,
                    page.title() or "",
                    source_html[:1_000_000],
                    rendered_text,
                    "低内存安全模式：已生成分块整页截图，未生成自包含资源归档",
                    root=html_path.parent,
                )
                archive_meta = {
                    "self_contained": False,
                    "safe_mode": True,
                    "chunked_screenshot": chunk_meta,
                    "archive_size": html_path.stat().st_size if html_path.exists() else 0,
                }
            else:
                page.evaluate(CONSENT_GUARD)
                media = _prepare_page_for_full_capture(page)
                try:
                    page.wait_for_load_state("networkidle", timeout=5_000)
                except PlaywrightTimeoutError:
                    page.wait_for_timeout(1000)
                page.evaluate(CONSENT_GUARD)
                page.screenshot(path=str(png_path), full_page=True, animations="disabled", caret="hide")
                rendered_text = _capture_visible_text(page)
                try:
                    manifest = _archive_manifest(page)
                    resources, archive_meta = _build_archive_resource_map(context, manifest, loaded)
                    archive_url = url if source_html_fallback else (page.url or url)
                    html_path.write_text(_serialize_archive(page, resources, archive_url), encoding="utf-8")
                    archive_meta["archive_size"] = html_path.stat().st_size
                except Exception as exc:
                    archive_error = str(exc)[:300]
            try:
                page_data = {
                    "final_url": page.url or url,
                    "title": page.title(),
                    "text": rendered_text,
                    "html": source_html[:3_000_000] if safe_mode else page.content()[:3_000_000],
                }
            except Exception:
                page_data = {"final_url": page.url or url, "title": "", "text": rendered_text, "html": ""}
            browser.close()
        _PLAYWRIGHT_AVAILABLE = True
        if png_path.exists() and png_path.stat().st_size > 0:
            result = {
                "method": "playwright",
                "media": media,
                "archive": archive_meta,
                "attempts": attempt_count,
                "source_html_fallback": source_html_fallback,
                "page": page_data,
            }
            if navigation_error:
                result["navigation_warning"] = navigation_error
            if archive_error:
                result["archive_error"] = archive_error
            return result
    except SnapshotCaptureError:
        raise
    except Exception as exc:
        return {"error": str(exc)[:300]}
    finally:
        # Navigation, page inspection, or archive serialization can fail
        # before the normal success-path browser.close(). Always release all
        # Playwright objects so scheduled snapshots cannot leak Chromium
        # processes/threads and eventually stall the scheduler.
        for resource in (page, context, browser):
            if resource is None:
                continue
            try:
                resource.close()
            except Exception:
                pass
    return None


def _kill_capture_process(process: subprocess.Popen) -> None:
    """Terminate an isolated browser worker and every Chromium child it owns."""
    kill_process_tree(process)


def _isolated_playwright_capture(
    url: str,
    png_path: Path,
    html_path: Path,
    source_html: str = "",
    *,
    safe_mode: bool = False,
) -> dict | None:
    """Run Chromium outside the API process so a stuck browser is disposable."""
    parsed_url = urlparse(url)
    target = parsed_url.hostname or parsed_url.scheme
    available = _available_memory_mb()
    io_pressure = _io_pressure_percent()
    if io_pressure is not None and io_pressure >= CAPTURE_IO_FULL_LIMIT:
        logger.warning("Snapshot deferred host=%s io_full_avg10=%.1f%%", target, io_pressure)
        return {"error": f"截图暂缓：主机 I/O 阻塞率为 {io_pressure:.1f}%", "resource_deferred": True}
    if available is not None and available < CAPTURE_START_HEADROOM_MB:
        logger.warning("Snapshot deferred host=%s available_mib=%s", target, available)
        return {
            "error": f"截图暂缓：可用内存 {available} MiB，低于启动余量 {CAPTURE_START_HEADROOM_MB} MiB",
            "resource_deferred": True,
        }
    started = time.monotonic()
    deadline = started + CAPTURE_JOB_TIMEOUT_SECONDS
    can_retry = sys.platform.startswith("linux")
    # Keep time for a fresh browser when a site hangs during rendering. Both
    # attempts together still have the original hard deadline.
    first_deadline = deadline
    if can_retry and CAPTURE_JOB_TIMEOUT_SECONDS >= 24:
        first_deadline = started + CAPTURE_JOB_TIMEOUT_SECONDS / 2
    result = _capture_in_staging(url, png_path, html_path, source_html, safe_mode, available, target, first_deadline)
    if can_retry and result.get("retry_reason") and deadline - time.monotonic() >= 2:
        available = _available_memory_mb()
        io_pressure = _io_pressure_percent()
        if (
            (available is None or available >= CAPTURE_START_HEADROOM_MB)
            and (io_pressure is None or io_pressure < CAPTURE_IO_FULL_LIMIT)
        ):
            reason = result["retry_reason"]
            logger.warning("Snapshot retry host=%s reason=%s mode=scriptless", target, reason)
            result = _capture_in_staging(
                url, png_path, html_path, source_html, True, available, target, deadline, scriptless=True,
                prefer_prefetched=reason == "deadline",
            )
    return result


def _capture_in_staging(
    url: str,
    png_path: Path,
    html_path: Path,
    source_html: str,
    safe_mode: bool,
    available: int | None,
    target: str,
    deadline: float,
    *,
    scriptless: bool = False,
    prefer_prefetched: bool = False,
) -> dict:
    # Keep every intermediate file in a directory owned by the supervising
    # process. A killed renderer cannot clean up its tiles or Chromium profile.
    with tempfile.TemporaryDirectory(prefix=".capture-", dir=png_path.parent, ignore_cleanup_errors=True) as directory:
        staging = Path(directory).resolve()
        staged_png = staging / png_path.name
        staged_archive = staging / html_path.name
        request = {
            "url": url,
            "png_path": str(staged_png),
            "html_path": str(staged_archive),
            "source_html": source_html[:1_000_000 if safe_mode else 3_000_000],
            "safe_mode": safe_mode,
            "scriptless": scriptless,
            "prefer_prefetched": prefer_prefetched,
        }
        result = _run_snapshot_worker(request, staging, available, target, deadline)
        if not result.get("error"):
            if not staged_png.is_file() or staged_png.stat().st_size == 0:
                return {"error": "截图进程没有写入 PNG"}
            if staged_archive.exists():
                staged_archive.replace(html_path)
            try:
                staged_png.replace(png_path)
            except OSError:
                html_path.unlink(missing_ok=True)
                raise
        return result


def _run_snapshot_worker(
    request: dict,
    staging: Path,
    available: int | None,
    target: str,
    deadline: float,
) -> dict:
    env = os.environ.copy()
    env.update(MONITOR_CAPTURE_ISOLATED="0", TMPDIR=str(staging), TMP=str(staging), TEMP=str(staging))
    started = time.monotonic()
    low_water = available
    outcome = "worker_error"
    stderr = b""

    def last_stage():
        stages = re.findall(rb"(?m)^SNAPSHOT_STAGE=([a-z_]+)\r?$", stderr)
        return stages[-1].decode("ascii") if stages else "-"

    def stage_hint():
        names = {"launch": "启动浏览器", "navigation": "打开网页", "prepare": "准备页面",
                 "screenshot": "渲染截图", "archive": "写入归档"}
        label = names.get(last_stage())
        return f"（{label}）" if label else ""
    logger.warning(
        "Snapshot start host=%s safe_mode=%s scriptless=%s available_mib=%s",
        target, request["safe_mode"], request["scriptless"], available,
    )
    # After communicate() times out, POSIX cannot resume a partially sent
    # stdin pipe on later polls. Give the child a complete, seekable stdin.
    with tempfile.TemporaryFile(mode="w+", encoding="utf-8", dir=staging) as worker_input:
        json.dump(request, worker_input, ensure_ascii=False)
        worker_input.seek(0)
        process = subprocess.Popen(
            [sys.executable, "-m", "server.snapshot_worker"],
            cwd=str(ROOT),
            stdin=worker_input,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=(os.name != "nt"),
            env=env,
        )
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                outcome = "deadline"
                return {"error": f"隔离截图进程超过本次渲染时限{stage_hint()}，已强制终止", "retry_reason": "deadline"}
            try:
                stdout, stderr = process.communicate(timeout=min(0.5, remaining))
                break
            except subprocess.TimeoutExpired as exc:
                stderr = exc.stderr or stderr
                available = _available_memory_mb()
                if available is not None:
                    low_water = available if low_water is None else min(low_water, available)
                    if available < CAPTURE_RESERVE_MB:
                        outcome = "memory_reserve"
                        return {
                            "error": f"截图已结束以保护服务器：可用内存 {available} MiB，低于保留量 {CAPTURE_RESERVE_MB} MiB",
                            "retry_reason": "memory_reserve",
                            "resource_deferred": True,
                        }
                io_pressure = _io_pressure_percent()
                if io_pressure is not None and io_pressure >= CAPTURE_IO_FULL_LIMIT:
                    outcome = "io_pressure"
                    return {
                        "error": f"截图已结束以保护服务器：主机 I/O 阻塞率为 {io_pressure:.1f}%{stage_hint()}",
                        "resource_deferred": True,
                    }
        if process.returncode:
            detail = stderr or stdout or f"worker exit {process.returncode}".encode()
            return {"error": detail.decode("utf-8", errors="replace").strip()[-500:]}
        try:
            result = json.loads(stdout.decode("utf-8", errors="replace").strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return {"error": "截图进程未返回有效结果"}
        if not isinstance(result, dict):
            return {"error": "截图进程未返回有效结果"}
        if result.get("error_type") == "snapshot_capture":
            raise SnapshotCaptureError(result.get("error") or "隔离截图失败")
        if not result.get("error"):
            outcome = "success"
        return result
    finally:
        if os.name != "nt" or process.returncode is None:
            _kill_capture_process(process)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            logger.error("Snapshot worker did not reap promptly pid=%s", process.pid)
        logger.warning(
            "Snapshot finish host=%s pid=%s outcome=%s stage=%s elapsed_s=%.1f min_available_mib=%s exit=%s",
            target, process.pid, outcome, last_stage(), time.monotonic() - started, low_water, process.returncode,
        )


def _browser_candidates() -> list[str]:
    candidates: list[str] = []
    env_browser = os.environ.get("SNAPSHOT_BROWSER", "").strip()
    if env_browser:
        candidates.append(env_browser)
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        candidates += [
            str(Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            str(Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            str(Path(local) / "Microsoft" / "Edge" / "Application" / "msedge.exe"),
            str(Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe"),
            str(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe"),
        ]
    for name in ("msedge", "microsoft-edge", "google-chrome", "chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    seen, available = set(), []
    for candidate in candidates:
        if candidate and candidate not in seen and Path(candidate).exists():
            seen.add(candidate)
            available.append(candidate)
    return available


def _subprocess_capture(url: str, png_path: Path, html_path: Path, html: str) -> dict:
    # The plain --screenshot CLI cannot clean overlays or read rendered text.
    from .snapshot_cdp import capture as capture_cdp

    return capture_cdp(url, png_path, html_path, html)


def _fallback_font(*, bold: bool = False):
    """Return a font with CJK coverage when the raster fallback is used.

    SVG text is rendered with LCD subpixel antialiasing by Chromium. When the
    resulting SVG is scaled down into a timeline card, the red/blue subpixels
    become visible as coloured ghosts around every glyph. Drawing the fallback
    with Pillow avoids that artifact and also gives Chinese text a predictable
    font on Windows and Linux.
    """
    cached = _FALLBACK_FONT_CACHE.get(bold)
    if cached is not None:
        return cached
    try:
        from PIL import ImageFont

        configured = os.environ.get("MONITOR_SNAPSHOT_FONT", "").strip()
        candidates = [configured] if configured else []
        if os.name == "nt":
            candidates += [
                r"C:\Windows\Fonts\msyh.ttc",
                r"C:\Windows\Fonts\msyhbd.ttc",
                r"C:\Windows\Fonts\segoeui.ttf",
            ]
        candidates += [
            str(Path(__file__).resolve().parent / "assets" / "fonts" / "NotoSansCJKsc-Regular.otf"),
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
        ]
        for candidate in candidates:
            if not candidate or not Path(candidate).is_file():
                continue
            try:
                font = ImageFont.truetype(candidate, 26, index=0)
                _FALLBACK_FONT_CACHE[bold] = font
                return font
            except Exception:
                continue
        font = ImageFont.load_default()
    except Exception:
        font = None
    _FALLBACK_FONT_CACHE[bold] = font
    return font


def _fit_text(draw, text: str, font, max_width: int) -> str:
    """Trim a single line to a pixel width without splitting surrogate text."""
    if not text:
        return ""
    try:
        if draw.textlength(text, font=font) <= max_width:
            return text
        suffix = "…"
        value = text
        while value and draw.textlength(value + suffix, font=font) > max_width:
            value = value[:-1]
        return (value + suffix) if value else suffix
    except Exception:
        return text[:150]


def _wrap_fallback_lines(draw, text: str, font, max_width: int) -> list[str]:
    lines: list[str] = []
    for raw in (text or "").splitlines():
        line = clean_text(raw)
        if not line:
            continue
        current = ""
        for character in line:
            candidate = current + character
            try:
                fits = draw.textlength(candidate, font=font) <= max_width
            except Exception:
                fits = len(candidate) <= 150
            if current and not fits:
                lines.append(current)
                current = character
            else:
                current = candidate
        if current:
            lines.append(current)
    return lines


def _write_raster_fallback(
    filename: str,
    url: str,
    title: str,
    text: str,
    error: str = "",
    *,
    root: Path | None = None,
) -> str:
    """Write a crisp PNG fallback instead of an SVG with coloured text fringes."""
    from PIL import Image, ImageDraw, ImageFont

    output_root = root or SNAPSHOT_DIR
    output_root.mkdir(parents=True, exist_ok=True)
    path = output_root / filename
    image = Image.new("RGB", (1440, 1200), (10, 10, 10))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((48, 48, 1392, 1152), radius=16, fill=(17, 17, 17), outline=(42, 42, 42), width=2)
    body_font = _fallback_font() or ImageFont.load_default()
    muted_font = body_font
    title_font = body_font
    url_font = body_font
    draw.text((72, 72), "Generated visual snapshot fallback", fill=(150, 150, 150), font=muted_font)
    draw.text((72, 124), _fit_text(draw, title or "Untitled page", title_font, 1296), fill=(250, 250, 250), font=title_font)
    draw.text((72, 174), _fit_text(draw, url or "", url_font, 1296), fill=(59, 130, 246), font=url_font)
    lines = []
    if error:
        lines.append(f"Capture note: {error[:180]}")
    lines.extend(_wrap_fallback_lines(draw, text, body_font, 1296))
    y = 226
    for line in lines[:22]:
        draw.text((72, y), line, fill=(229, 229, 229), font=body_font)
        y += 42
    image.save(path, format="PNG", optimize=True)
    return filename


def _write_svg(filename: str, url: str, title: str, text: str, error: str = "") -> str:
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    path = SNAPSHOT_DIR / filename
    lines = [clean_text(line) for line in (text or "").splitlines() if clean_text(line)][:18]
    if not lines:
        lines = ["No readable page text was captured."]
    if error:
        lines.insert(0, f"Capture note: {error[:180]}")
    rows, y = [], 214
    for line in lines:
        rows.append(f'<text x="72" y="{y}" class="body">{html_escape(line[:150])}</text>')
        y += 42
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="1440" height="1200" viewBox="0 0 1440 1200">
  <style>.bg {{ fill: #0a0a0a; }}.panel {{ fill: #111; stroke: #2a2a2a; stroke-width: 2; }}.muted {{ fill: #888; font: 24px ui-sans-serif,system-ui,sans-serif; }}.title {{ fill: #fafafa; font: 700 48px ui-sans-serif,system-ui,sans-serif; }}.body {{ fill: #e5e5e5; font: 26px ui-sans-serif,system-ui,sans-serif; }}.url {{ fill: #3b82f6; font: 22px ui-monospace,monospace; }}</style>
  <rect class="bg" width="1440" height="1200"/><rect class="panel" x="48" y="48" width="1344" height="1104" rx="16"/>
  <text class="muted" x="72" y="104">Generated visual snapshot fallback</text><text class="title" x="72" y="166">{html_escape((title or "Untitled page")[:80])}</text><text class="url" x="72" y="204">{html_escape(url[:120])}</text>{''.join(rows)}</svg>"""
    path.write_text(svg, encoding="utf-8")
    return filename


def upgrade_snapshot_fallback_images(root: Path = SNAPSHOT_DIR) -> dict[str, str]:
    """Rasterize legacy SVG fallback snapshots and return old->new filenames."""
    root.mkdir(parents=True, exist_ok=True)
    migrated: dict[str, str] = {}
    for svg_path in root.glob("*.svg"):
        try:
            source = svg_path.read_text(encoding="utf-8")
            if "Generated visual snapshot fallback" not in source:
                continue
            document = ET.fromstring(source)
            values = [clean_text("".join(node.itertext())) for node in document.iter() if node.tag.rsplit("}", 1)[-1] == "text"]
            values = [value for value in values if value]
            if len(values) < 3:
                continue
            title = values[1]
            url = values[2]
            body = values[3:]
            error = ""
            if body and body[0].startswith("Capture note:"):
                error = body.pop(0)
            png_name = f"{svg_path.stem}.png"
            png_path = root / png_name
            if not png_path.exists():
                _write_raster_fallback(png_name, url, title, "\n".join(body), error, root=root)
            migrated[svg_path.name] = png_name
        except Exception:
            logger.exception("Failed to rasterize legacy fallback snapshot %s", svg_path)
    return migrated


def _capture_artifacts_unlocked(
    url: str,
    title: str,
    text: str,
    html: str,
    base_name: str,
    *,
    prefetch_error: str = "",
    safe_mode: bool = False,
) -> tuple[str, str, dict]:
    """Return ``(screenshot filename, archive filename, metadata)``."""
    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    png_filename = f"{base_name}.png"
    html_filename = f"{base_name}.html"
    png_path = SNAPSHOT_DIR / png_filename
    html_path = SNAPSHOT_DIR / html_filename

    try:
        capture_function = _isolated_playwright_capture if CAPTURE_ISOLATED else _playwright_capture
        if safe_mode:
            pw_result = capture_function(url, png_path, html_path, html, safe_mode=True)
        else:
            # Keep the legacy call shape for tests and integrations that
            # provide a lightweight four-argument capture function.
            pw_result = capture_function(url, png_path, html_path, html)
    except SnapshotCaptureError as exc:
        png_path.unlink(missing_ok=True)
        html_path.unlink(missing_ok=True)
        if prefetch_error:
            raise SnapshotCaptureError(
                f"HTML 预抓失败：{prefetch_error}；Chromium 直接访问也失败：{exc}"
            ) from exc
        raise
    if pw_result and "error" not in pw_result:
        rendered = pw_result.get("page") or {}
        fallback_url = rendered.get("final_url") or url
        fallback_title = rendered.get("title") or title
        fallback_text = rendered.get("text") or text
        fallback_html = rendered.get("html") or html
        if not html_path.exists() or html_path.stat().st_size == 0:
            _write_fallback_archive(
                html_filename,
                fallback_url,
                fallback_title,
                fallback_html,
                fallback_text,
                pw_result.get("archive_error", ""),
            )
            pw_result.setdefault("archive", {}).update({"self_contained": False, "archive_size": html_path.stat().st_size})
        if prefetch_error:
            pw_result["prefetch_error"] = prefetch_error
            pw_result["browser_prefetch_fallback"] = True
        return png_filename, html_filename, pw_result

    # When isolation is enabled, never retry browser work in the API process.
    # A failed worker must stay a failure. A rasterized error message is not
    # a screenshot and would poison change analysis and reset retry backoff.
    if CAPTURE_ISOLATED:
        png_path.unlink(missing_ok=True)
        html_path.unlink(missing_ok=True)
        error = (pw_result or {}).get("error", "") or "隔离截图进程不可用"
        if (pw_result or {}).get("resource_deferred"):
            raise SnapshotResourceDeferred(error)
        raise SnapshotCaptureError(f"浏览器截图失败：{error}")

    if prefetch_error:
        png_path.unlink(missing_ok=True)
        html_path.unlink(missing_ok=True)
        error = (pw_result or {}).get("error", "") or "Playwright Chromium unavailable"
        raise SnapshotCaptureError(
            f"HTML 预抓失败：{prefetch_error}；Chromium 直接访问也失败：{error}"
        )

    sub_result = _subprocess_capture(url, png_path, html_path, html)
    if sub_result and "error" not in sub_result:
        return png_filename, html_filename, sub_result

    error = (pw_result or {}).get("error", "") or (sub_result or {}).get("error", "") or "No headless browser available"
    png_path.unlink(missing_ok=True)
    html_path.unlink(missing_ok=True)
    raise SnapshotCaptureError(f"浏览器截图失败：{error}")


def capture_artifacts(
    url: str,
    title: str,
    text: str,
    html: str,
    base_name: str,
    *,
    prefetch_error: str = "",
    wait_for_browser: bool = False,
) -> tuple[str, str, dict]:
    """Capture one page while protecting the host from Chromium pile-ups.

    Scheduled and interactive callers normally skip a busy slot. The single
    manual queue worker may wait for a collector before continuing.
    """
    if wait_for_browser:
        acquired = CAPTURE_SLOT.acquire(timeout=max(
            CAPTURE_JOB_TIMEOUT_SECONDS,
            int(os.environ.get("MONITOR_COLLECTOR_TIMEOUT_SECONDS", "90")),
        ) + 10)
    else:
        acquired = CAPTURE_SLOT.acquire(blocking=False)
    if not acquired:
        raise SnapshotCaptureBusy("截图引擎正在处理另一个任务，请稍后重试")
    try:
        available_memory_mb = _available_memory_mb()
        safe_mode = available_memory_mb is not None and available_memory_mb < CAPTURE_SAFE_MEMORY_MB
        return _capture_artifacts_unlocked(
            url, title, text, html, base_name,
            prefetch_error=prefetch_error,
            safe_mode=safe_mode,
        )
    finally:
        CAPTURE_SLOT.release()


def capture_image(url: str, title: str, text: str, base_name: str) -> tuple[str, dict]:
    """Backward-compatible screenshot-only wrapper."""
    screenshot, _archive, meta = capture_artifacts(url, title, text, "", base_name)
    return screenshot, meta


def compare_visuals(current_filename: str, previous_filename: str | None) -> dict:
    """Compare two screenshots with a noise-tolerant, deterministic visual diff."""
    if not previous_filename:
        return {"available": False, "score": 0.0, "ratio": 0.0, "regions": []}
    try:
        from PIL import Image, ImageChops, ImageFilter

        current_path = Path(current_filename)
        previous_path = Path(previous_filename)
        if not current_path.is_absolute():
            current_path = SNAPSHOT_DIR / current_path
        if not previous_path.is_absolute():
            previous_path = SNAPSHOT_DIR / previous_path
        target_width = 560

        def normalized(path):
            with Image.open(path) as raw:
                size = {"width": raw.width, "height": raw.height}
                height = max(1, min(10000, round(raw.height * target_width / max(raw.width, 1))))
                with raw.convert("RGB") as image:
                    reduced = image.resize((target_width, height))
            with reduced:
                return reduced.filter(ImageFilter.GaussianBlur(radius=0.8)), size

        current_small, source_size = normalized(current_path)
        previous_small, previous_size = normalized(previous_path)
        with current_small, previous_small:
            canvas_height = max(current_small.height, previous_small.height)
            current_canvas = Image.new("RGB", (target_width, canvas_height), "white")
            previous_canvas = Image.new("RGB", (target_width, canvas_height), "white")
            current_canvas.paste(current_small, (0, 0))
            previous_canvas.paste(previous_small, (0, 0))
            gray = ImageChops.difference(current_canvas, previous_canvas).convert("L")
            mask = gray.point(lambda value: 255 if value >= 24 else 0)
            histogram = mask.histogram()
            changed_pixels = histogram[255]
            total_pixels = target_width * canvas_height
            ratio = changed_pixels / max(total_pixels, 1)
            height_delta = abs(current_small.height - previous_small.height) / max(canvas_height, 1)
            score = min(1.0, max(ratio, height_delta * 0.35))
            if score < 0.004:
                score = 0.0

            regions = []
            # An otherwise identical long page can be captured before
            # several lazy photos load. Track evidence on each side; a
            # single changed hero or two different photos do not qualify.
            blank_rows = [{}, {}]
            tile = 140
            for top in range(0, canvas_height, tile):
                for left in range(0, target_width, tile):
                    right, bottom = min(target_width, left + tile), min(canvas_height, top + tile)
                    region_histogram = mask.crop((left, top, right, bottom)).histogram()
                    region_ratio = region_histogram[255] / max((right - left) * (bottom - top), 1)
                    if region_ratio >= .2 and bottom - top == tile:
                        histograms = [canvas.crop((left, top, right, bottom)).convert("L").histogram()
                                      for canvas in (current_canvas, previous_canvas)]
                        for side in (0, 1):
                            if (max(histograms[side][168:]) >= .78 * tile * tile
                                    and max(histograms[1 - side]) < .60 * tile * tile):
                                rows = blank_rows[side]
                                rows[top] = rows.get(top, 0) + region_histogram[255]
                    if region_ratio >= 0.035:
                        regions.append({
                            "x": round(left / target_width, 4),
                            "y": round(top / canvas_height, 4),
                            "width": round((right - left) / target_width, 4),
                            "height": round((bottom - top) / canvas_height, 4),
                            "change_ratio": round(region_ratio, 4),
                        })
            regions.sort(key=lambda item: item["change_ratio"], reverse=True)
            missing_media = any(
                sum(rows.values()) >= .35 * changed_pixels and
                any(b - a >= 3 * tile for a, b in zip(rows, list(rows)[1:]))
                for rows in blank_rows
            )
            return {
                "available": True,
                "possible_missing_media": missing_media,
                "score": round(score, 4),
                "ratio": round(ratio, 4),
                "regions": regions[:8],
                "source_size": source_size,
                "previous_size": previous_size,
            }
    except Exception as exc:
        return {"available": False, "score": 0.0, "ratio": 0.0, "regions": [], "error": str(exc)[:200]}


_comparison_image_lock = threading.Lock()


def visual_comparison_image(previous_filename: str, current_filename: str, regions: list[dict] | None = None) -> dict | None:
    """Create a compact before/after JPEG for a multimodal model."""
    try:
        from PIL import Image, ImageDraw

        def open_image(filename: str):
            path = Path(filename)
            if not path.is_absolute():
                path = SNAPSHOT_DIR / path
            with _comparison_image_lock, Image.open(path) as source:
                return crop(source).convert("RGB")

        region = (regions or [{}])[0] if regions else {}

        def crop(image):
            if region:
                x = float(region.get("x") or 0)
                y = float(region.get("y") or 0)
                width = float(region.get("width") or 1)
                height = float(region.get("height") or 1)
                padding_x, padding_y = width * 0.35, height * 0.35
                left = max(0.0, x - padding_x)
                top = max(0.0, y - padding_y)
                right = min(1.0, x + width + padding_x)
                bottom = min(1.0, y + height + padding_y)
                image = image.crop((round(left * image.width), round(top * image.height), round(right * image.width), round(bottom * image.height)))
            image.thumbnail((700, 900))
            return image

        previous = open_image(previous_filename)
        current = open_image(current_filename)
        panel_width = max(previous.width, current.width)
        panel_height = max(previous.height, current.height)
        sheet = Image.new("RGB", (panel_width * 2 + 24, panel_height + 48), "white")
        sheet.paste(previous, ((panel_width - previous.width) // 2, 42))
        sheet.paste(current, (panel_width + 24 + (panel_width - current.width) // 2, 42))
        draw = ImageDraw.Draw(sheet)
        draw.text((8, 12), "BEFORE", fill="black")
        draw.text((panel_width + 32, 12), "AFTER", fill="black")
        buffer = io.BytesIO()
        sheet.save(buffer, format="JPEG", quality=82, optimize=True)
        return {"media_type": "image/jpeg", "data": base64.b64encode(buffer.getvalue()).decode("ascii")}
    except Exception:
        return None


def _normalized_comparison_text(text: str) -> str:
    """Normalize presentation-only differences without hiding real copy edits."""
    return clean_text(unicodedata.normalize("NFKC", text or "")).casefold()


def _comparison_key(text: str) -> str:
    """Return a compact key so line wrapping and punctuation do not create false changes."""
    return re.sub(r"[\W_]+", "", _normalized_comparison_text(text), flags=re.UNICODE)


def _meaningful_lines(text: str) -> list[str]:
    result, seen = [], set()
    for line in (text or "").splitlines():
        normalized = clean_text(line)
        key = _comparison_key(normalized)
        if 18 <= len(normalized) <= 260 and key and key not in seen:
            seen.add(key)
            result.append(normalized)
    return result


def _comparison_copy(text: str) -> str:
    # Countdown widgets sometimes repeat the banner as an accessible label
    # followed by a machine timestamp. Keep the actual offer, including its
    # amount, whether the widget hydrated or only static HTML was rendered.
    text = without_consent_text(text)
    text = re.sub(
        r"(?im)^(?:\d{1,3}\n){1,3}days?\n(?:\d{1,2}\n){1,2}hours?\n"
        r"(?:\d{1,2}\n){1,2}min(?:ute)?s?\n(?:\d{1,2}\n){1,2}sec(?:ond)?s?\n?",
        "", text,
    )
    text = re.sub(
        r"(?im)[ \t]+days?,\s*hours?,\s*min(?:ute)?s?,\s*sec(?:ond)?s?:\s*\d{4}-\d\d-\d\dT[\d:]+Z?[ \t]*$",
        "", text,
    )
    return re.sub(r"(?m)^([^\n]{12,260})\n(?:\1\n)+", r"\1\n", text)


def analyze_change(current: dict, previous: dict | None) -> tuple[float, str, list[dict]]:
    current_text = _comparison_copy(current.get("text") or "")
    current_title = current.get("title", "")
    if not previous:
        return 0.0, "已保存基线快照，后续快照将与其比较。", []

    previous_text = _comparison_copy(previous.get("text_excerpt") or "")
    previous_title = previous.get("title") or ""
    changes: list[dict] = []
    if previous_title and current_title and previous_title != current_title:
        changes.append({"type": "title", "from": previous_title, "to": current_title})

    old_lines = _meaningful_lines(previous_text)
    new_lines = _meaningful_lines(current_text)
    old_text_key = _comparison_key(previous_text)
    new_text_key = _comparison_key(current_text)
    # Compare each candidate against the whole opposing document, not only an
    # exact line set. Sites frequently split one existing sentence into
    # several DOM nodes (or merge nodes together), which must not be reported
    # as user-visible copy being added or removed.
    added = [line for line in new_lines if _comparison_key(line) not in old_text_key][:6]
    removed = [line for line in old_lines if _comparison_key(line) not in new_text_key][:6]
    changes.extend({"type": "added", "text": line} for line in added)
    changes.extend({"type": "removed", "text": line} for line in removed)

    old_sample = _normalized_comparison_text(previous_text[:20_000])
    new_sample = _normalized_comparison_text(current_text[:20_000])
    if (
        previous.get("text_hash")
        and previous["text_hash"] == current.get("text_hash")
    ) or old_sample == new_sample:
        return 0.0, "与上一张快照相比，可见文本没有变化。", changes

    if not old_sample and not new_sample:
        score = 0.0
    elif not old_sample or not new_sample:
        score = 1.0
    else:
        score = max(0.0, min(1.0, 1 - SequenceMatcher(None, old_sample, new_sample).ratio()))

    if score < 0.02 and not changes:
        summary = "未检测到有意义的可见文本变化。"
    elif score < 0.15:
        summary = f"页面有轻微更新：新增 {len(added)} 项，移除 {len(removed)} 项。"
    else:
        summary = f"页面有明显更新：新增 {len(added)} 项，移除 {len(removed)} 项。"
    if any(change["type"] == "title" for change in changes):
        summary += " 页面标题已变化。"
    return round(score, 4), summary, changes
