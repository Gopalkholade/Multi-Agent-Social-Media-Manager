"""Image & Carousel generators: LEAN (Free Web Image Search + Playwright fallback) vs PRO (Flux API)."""
from __future__ import annotations

import asyncio
import html
import re
import struct
import zlib
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

import httpx
from duckduckgo_search import DDGS

from src.core.doc_extractor import MAX_UPLOAD_BYTES, validate_image_magic_bytes
from src.providers.search_provider import (
    _PinnedHTTPTransport,
    _public_url_destination,
    fetch_pinned_public_bytes_sync,
)

_CHROMIUM_SEMAPHORE = asyncio.Semaphore(1)

_METRIC_RE = re.compile(
    r"(?<![A-Za-z])(\$\d+(?:\.\d+)?(?:\s*(?:k|M|B|/mo|/yr))?|\b\d+(?:\.\d+)?\s*(?:%|x|X|ms|s|min|mins|hr|hrs|k|M|B))(?=$|[^A-Za-z0-9])"
)


def extract_metric_highlights(statements: list[str], limit: int = 3) -> list[dict[str, str]]:
    """Pull up to `limit` short stat cards (metric value + context) from evidence statements."""
    tiles: list[dict[str, str]] = []
    for stmt in statements:
        m = _METRIC_RE.search(stmt)
        if not m:
            continue
        tiles.append({"metric": m.group(1).strip(), "label": stmt.strip()[:90]})
        if len(tiles) >= limit:
            break
    return tiles


def _write_fallback_card_png(out_path: Path, width: int = 1200, height: int = 675) -> None:
    """Write a valid 1200x675 dark-slate gradient PNG using Python stdlib (no Pillow required)."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", crc)

    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter type 0
        # Top-to-bottom subtle dark slate -> deep sky-indigo gradient with top accent stripe
        if y < 10:
            r, g, b = 56, 189, 248  # sky-400 top bar
        else:
            t = y / max(height - 1, 1)
            r = int(15 + 15 * t)
            g = int(23 + 18 * t)
            b = int(42 + 32 * t)
        raw_rows.extend(bytes((r, g, b)) * width)

    ihdr = struct.pack("!IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )
    out_path.write_bytes(png_bytes)


@dataclass
class ImageResult:
    file_path: str
    format_type: str  # png | pdf | jpg | webp
    mime_type: str
    public_url: str | None = None
    source: str = "generated"


class ImageGenerator(ABC):
    @abstractmethod
    async def render_diagram(self, title: str, mermaid_code: str, output_dir: Path) -> ImageResult:
        raise NotImplementedError

    @abstractmethod
    async def render_carousel(self, title: str, slides: list[str], output_dir: Path) -> ImageResult:
        raise NotImplementedError

    @abstractmethod
    async def generate_editorial_image(self, prompt: str, output_dir: Path) -> ImageResult:
        raise NotImplementedError


class PlaywrightTemplateAdapter(ImageGenerator):
    """LEAN tier: renders HTML/CSS & Mermaid.js templates via headless Chromium to PNG/PDF."""

    async def render_diagram(self, title: str, mermaid_code: str, output_dir: Path) -> ImageResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        out_path = output_dir / "diagram.png"
        html_doc = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    body {{ font-family: Inter, system-ui, sans-serif; background: #0f172a; color: #f8fafc; padding: 48px; }}
    .card {{ background: #1e293b; border-radius: 16px; padding: 32px; border: 1px solid #334155; }}
    h1 {{ font-size: 28px; margin-bottom: 24px; }}
  </style>
  <script src="https://cdn.jsdelivr.net/npm/mermaid@11.4.1/dist/mermaid.min.js" integrity="sha384-rbtjAdnIQE/aQJGEgXrVUlMibdfTSa4PQju4HDhN3sR2PmaKFzhEafuePsl9H/9I" crossorigin="anonymous"></script>
</head>
<body>
  <div class="card">
    <h1>{html.escape(title)}</h1>
    <div class="mermaid">{html.escape(mermaid_code)}</div>
  </div>
  <script>mermaid.initialize({{ startOnLoad: true, theme: 'dark' }});</script>
</body>
</html>"""
        rendered = await self._render_with_playwright(html_doc, out_path, as_pdf=False)
        if not rendered:
            (output_dir / "diagram.html").write_text(html_doc, encoding="utf-8")
            return ImageResult(
                file_path=str(output_dir / "diagram.html"),
                format_type="html",
                mime_type="text/html",
            )
        return ImageResult(file_path=str(out_path), format_type="png", mime_type="image/png")

    async def render_carousel(self, title: str, slides: list[str], output_dir: Path) -> ImageResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        out_path = output_dir / "carousel.pdf"
        slides_html = "\n".join(
            f'<section class="slide"><h2>{html.escape(title)}</h2>'
            f'<p>{html.escape(slide)}</p>'
            f'<span class="page">{idx + 1} / {len(slides)}</span></section>'
            for idx, slide in enumerate(slides)
        )
        html_doc = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    @page {{ size: 1080px 1350px; margin: 0; }}
    body {{ margin: 0; font-family: Inter, system-ui, sans-serif; }}
    .slide {{ width: 1080px; height: 1350px; page-break-after: always; background: #0f172a;
              color: #f8fafc; padding: 96px; box-sizing: border-box; position: relative; }}
    h2 {{ font-size: 40px; color: #38bdf8; }}
    p {{ font-size: 32px; line-height: 1.5; margin-top: 48px; }}
    .page {{ position: absolute; bottom: 48px; right: 64px; font-size: 22px; color: #94a3b8; }}
  </style>
</head>
<body>{slides_html}</body>
</html>"""
        rendered = await self._render_with_playwright(html_doc, out_path, as_pdf=True)
        if not rendered:
            (output_dir / "carousel.html").write_text(html_doc, encoding="utf-8")
            return ImageResult(
                file_path=str(output_dir / "carousel.html"),
                format_type="html",
                mime_type="text/html",
            )
        return ImageResult(file_path=str(out_path), format_type="pdf", mime_type="application/pdf")

    async def generate_editorial_image(self, prompt: str, output_dir: Path) -> ImageResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        out_path = output_dir / "editorial.png"
        headline = html.escape(prompt.strip()[:140] or "Research-Backed Insight")
        html_doc = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      width: 1200px; height: 675px;
      font-family: Inter, system-ui, -apple-system, sans-serif;
      background: linear-gradient(135deg, #0f172a 0%, #1e1b4b 55%, #0c4a6e 100%);
      color: #f8fafc;
      display: flex; align-items: center; justify-content: center;
      padding: 64px;
    }}
    .card {{
      width: 100%; height: 100%;
      border-radius: 28px;
      background: rgba(15, 23, 42, 0.78);
      border: 2px solid rgba(56, 189, 248, 0.35);
      padding: 56px 64px;
      display: flex; flex-direction: column; justify-content: space-between;
    }}
    .badge {{
      display: inline-block; width: fit-content;
      padding: 8px 18px; border-radius: 999px;
      background: rgba(56, 189, 248, 0.16);
      border: 1px solid rgba(56, 189, 248, 0.45);
      color: #38bdf8; font-size: 18px; font-weight: 700; letter-spacing: 0.08em;
      text-transform: uppercase;
    }}
    h1 {{ font-size: 46px; line-height: 1.24; font-weight: 800; color: #f8fafc; }}
    .footer {{ font-size: 20px; color: #94a3b8; display: flex; justify-content: space-between; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="badge">Verified Evidence Brief</div>
    <h1>{headline}</h1>
    <div class="footer"><span>Key Takeaway &amp; Benchmarks</span><span>Swipe / Read Breakdown →</span></div>
  </div>
</body>
</html>"""
        rendered = await self._render_with_playwright(html_doc, out_path, as_pdf=False)
        if not rendered:
            _write_fallback_card_png(out_path)
        return ImageResult(file_path=str(out_path), format_type="png", mime_type="image/png")

    async def render_metric_card(
        self, title: str, metric_tiles: list[dict[str, str]], output_dir: Path
    ) -> ImageResult:
        """Render a comparison / benchmark stat-tile PNG card from EvidenceLedger numbers."""
        output_dir.mkdir(parents=True, exist_ok=True)
        out_path = output_dir / "metric_card.png"
        headline = html.escape(title.strip()[:120] or "Benchmark Comparison")
        tiles_html = "\n".join(
            f'<div class="tile"><div class="val">{html.escape(t["metric"])}</div>'
            f'<div class="lbl">{html.escape(t["label"])}</div></div>'
            for t in metric_tiles[:3]
        )
        html_doc = f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      width: 1200px; height: 675px;
      font-family: Inter, system-ui, -apple-system, sans-serif;
      background: linear-gradient(135deg, #090d16 0%, #0f172a 55%, #082f49 100%);
      color: #f8fafc; padding: 52px; display: flex; flex-direction: column; justify-content: space-between;
    }}
    .hdr {{ font-size: 34px; font-weight: 800; line-height: 1.2; color: #f8fafc; }}
    .tag {{ font-size: 14px; font-weight: 700; color: #38bdf8; letter-spacing: 0.1em; text-transform: uppercase; margin-bottom: 10px; }}
    .grid {{ display: grid; grid-template-columns: repeat({max(1, min(len(metric_tiles), 3))}, 1fr); gap: 20px; margin: 24px 0; }}
    .tile {{ background: rgba(30, 41, 59, 0.88); border: 1px solid rgba(56, 189, 248, 0.35); border-radius: 18px; padding: 24px; }}
    .val {{ font-size: 44px; font-weight: 800; color: #38bdf8; margin-bottom: 10px; }}
    .lbl {{ font-size: 17px; line-height: 1.4; color: #cbd5e1; }}
    .ftr {{ font-size: 16px; color: #64748b; display: flex; justify-content: space-between; }}
  </style>
</head>
<body>
  <div><div class="tag">Verified Metrics &amp; Tradeoffs</div><div class="hdr">{headline}</div></div>
  <div class="grid">{tiles_html}</div>
  <div class="ftr"><span>Grounded in Verified Sources</span><span>Full Analysis in Post</span></div>
</body>
</html>"""
        rendered = await self._render_with_playwright(html_doc, out_path, as_pdf=False)
        if not rendered:
            _write_fallback_card_png(out_path)
        return ImageResult(file_path=str(out_path), format_type="png", mime_type="image/png")

    async def _render_with_playwright(self, html_doc: str, out_path: Path, *, as_pdf: bool) -> bool:
        try:
            from playwright.async_api import async_playwright

            async with _CHROMIUM_SEMAPHORE:
                async with async_playwright() as p:
                    browser = await p.chromium.launch()
                    page = await browser.new_page(viewport={"width": 1200, "height": 900})
                    await page.set_content(html_doc, wait_until="networkidle")
                    if as_pdf:
                        await page.pdf(path=str(out_path), print_background=True)
                    else:
                        await page.screenshot(path=str(out_path), full_page=True)
                    await browser.close()
            return True
        except Exception:
            return False


class WebSearchImageAdapter(PlaywrightTemplateAdapter):
    """LEAN tier: searches free web stock photos (Pexels / DuckDuckGo) with Playwright fallback."""

    prefer_web_search = True

    _MIME_TO_EXT = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }
    _EXT_TO_MIME = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
    }

    def __init__(self, pexels_key: str = "") -> None:
        self.pexels_key = pexels_key

    @staticmethod
    def _clean_image_query(prompt: str) -> str:
        without_urls = re.sub(r"https?://\S+", " ", prompt or "")
        tokens = re.findall(r"[A-Za-z0-9]+", without_urls)
        return " ".join(tokens[:7]) or "technology workspace"

    @staticmethod
    def _ddgs_images_sync(query: str, max_results: int = 6) -> list[str]:
        for lic in ("Share", "Public"):
            try:
                with DDGS() as ddgs:
                    hits = ddgs.images(
                        query,
                        safesearch="on",
                        size="Large",
                        type_image="photo",
                        license_image=lic,
                        max_results=max_results,
                    )
                    urls = [
                        str(item.get("image") or "")
                        for item in hits
                        if str(item.get("image") or "").startswith(("http://", "https://"))
                    ]
                    if urls:
                        return urls
            except Exception:
                continue
        return []

    @staticmethod
    def _new_pinned_image_client(hostname: str, addresses: list[str]) -> httpx.Client:
        return httpx.Client(
            timeout=12.0,
            follow_redirects=False,
            trust_env=False,
            transport=_PinnedHTTPTransport(hostname, addresses),
        )

    @classmethod
    def _detect_verified_image_format(
        cls, data: bytes, content_type: str = ""
    ) -> tuple[str, str] | None:
        if len(data) < 16:
            return None
        ctype = content_type.split(";", 1)[0].strip().lower()
        preferred_ext = cls._MIME_TO_EXT.get(ctype)
        candidates = (
            [preferred_ext] if preferred_ext else [".jpg", ".png", ".webp", ".gif"]
        )
        for ext in candidates:
            if validate_image_magic_bytes(ext, data):
                return ext, cls._EXT_TO_MIME[ext]
        return None

    @classmethod
    def _download_verified_image_sync(
        cls, url: str, output_dir: Path, *, source: str = "web_search"
    ) -> ImageResult | None:
        fetched = fetch_pinned_public_bytes_sync(
            url,
            max_bytes=MAX_UPLOAD_BYTES,
            timeout=12.0,
            destination_fn=_public_url_destination,
            client_factory=cls._new_pinned_image_client,
        )
        if fetched is None:
            return None
        raw, content_type = fetched
        detected = cls._detect_verified_image_format(raw, content_type)
        if detected is None:
            return None
        ext, mime = detected
        output_dir.mkdir(parents=True, exist_ok=True)
        out_path = output_dir / f"editorial{ext}"
        out_path.write_bytes(raw)
        return ImageResult(
            file_path=str(out_path),
            format_type=ext.lstrip("."),
            mime_type=mime,
            public_url=None,
            source=source,
        )

    @staticmethod
    async def _search_pexels_images(
        query: str, pexels_key: str, max_results: int = 5
    ) -> list[str]:
        if not pexels_key:
            return []
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                resp = await client.get(
                    "https://api.pexels.com/v1/search",
                    headers={"Authorization": pexels_key},
                    params={"query": query, "orientation": "landscape", "per_page": max_results},
                )
                if resp.status_code != 200:
                    return []
                photos = resp.json().get("photos", [])
                urls = []
                for photo in photos:
                    src = photo.get("src") or {}
                    url = src.get("large") or src.get("landscape") or src.get("medium") or ""
                    if str(url).startswith(("http://", "https://")):
                        urls.append(str(url))
                return urls
        except Exception:
            return []

    async def generate_editorial_image(self, prompt: str, output_dir: Path) -> ImageResult:
        query = self._clean_image_query(prompt)
        candidates: list[str] = []
        if self.pexels_key:
            candidates.extend(await self._search_pexels_images(query, self.pexels_key))
        if not candidates:
            candidates.extend(await asyncio.to_thread(self._ddgs_images_sync, query))

        for url in candidates:
            img = await asyncio.to_thread(self._download_verified_image_sync, url, output_dir)
            if img is not None:
                return img

        return await super().generate_editorial_image(prompt, output_dir)


class FluxImageAdapter(PlaywrightTemplateAdapter):
    """PRO/STUDIO tier: Flux editorial image generation via fal.ai with Playwright carousel support."""

    def __init__(self, fal_key: str) -> None:
        self.fal_key = fal_key

    async def generate_editorial_image(self, prompt: str, output_dir: Path) -> ImageResult:
        if not self.fal_key:
            return await super().generate_editorial_image(prompt, output_dir)

        output_dir.mkdir(parents=True, exist_ok=True)
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:
            resp = await client.post(
                "https://fal.run/fal-ai/flux/schnell",
                headers={"Authorization": f"Key {self.fal_key}"},
                json={"prompt": prompt, "image_size": "landscape_16_9"},
            )
            resp.raise_for_status()
            images = resp.json().get("images", [])
            if not images:
                return await super().generate_editorial_image(prompt, output_dir)
            image_url = str(images[0].get("url") or "")
        verified = await asyncio.to_thread(
            WebSearchImageAdapter._download_verified_image_sync,
            image_url,
            output_dir,
            source="fal_flux",
        )
        if verified is None:
            return await super().generate_editorial_image(prompt, output_dir)
        verified.public_url = image_url
        return verified
