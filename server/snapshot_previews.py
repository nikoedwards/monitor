"""Cached 4:3 crops for snapshot timeline cards."""
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from PIL import Image, ImageOps


PREVIEW_WIDTHS = (480, 960, 1440)
# Decoding several full-page PNGs at once can exhaust the capture host.
_preview_lock = Lock()


def _preview_path(source: Path, width: int) -> Path:
    return source.with_name(f"{source.name}.card-{width}.webp")


def ensure_preview(source: Path, width: int) -> Path:
    if width not in PREVIEW_WIDTHS:
        raise ValueError("Unsupported snapshot preview width")
    target = _preview_path(source, width)
    if target.is_file():
        return target
    with _preview_lock:
        if target.is_file():
            return target
        with Image.open(source) as image:
            # Match CSS object-cover / object-top, including short, wide pages.
            crop_width = max(1, min(width, image.width, image.height * 4 // 3))
            size = (crop_width, max(1, round(crop_width * 3 / 4)))
            preview = ImageOps.fit(image, size, Image.Resampling.LANCZOS, centering=(0.5, 0))
        with NamedTemporaryFile(dir=target.parent, delete=False) as staging:
            staged_path = Path(staging.name)
        try:
            preview.save(staged_path, format="WEBP", lossless=True, method=2)
            staged_path.replace(target)
        finally:
            staged_path.unlink(missing_ok=True)
        return target


def delete_screenshot(source: Path) -> None:
    with _preview_lock:
        source.unlink(missing_ok=True)
        for width in PREVIEW_WIDTHS:
            _preview_path(source, width).unlink(missing_ok=True)
