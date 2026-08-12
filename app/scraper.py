import asyncio
import os
import random
import re
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from playwright.async_api import async_playwright, BrowserContext, Page

BASE_URL = "https://www.cssbuy.com"
BROWSER_DATA_DIR = Path(__file__).resolve().parent.parent / "browser_data"
ITEM_URL_RE = re.compile(r"item-([a-zA-Z0-9]+)-(\d+)\.html")
IMG_SRC_RE = re.compile(r"""src\s*=\s*["']([^"']+)["']""", re.IGNORECASE)

# En servidores Linux, Cloudflare suele rechazar Chromium headless; con
# SCRAPER_HEADLESS=false se usa modo headed (requiere display o xvfb).
PREFER_HEADLESS = os.getenv("SCRAPER_HEADLESS", "true").lower() not in ("0", "false", "no")


def _normalize_img_url(url: str) -> str | None:
    if not url or not isinstance(url, str):
        return None
    url = url.strip()
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith("http"):
        return None
    return url


def _dedupe(urls: list[str]) -> list[str]:
    seen, out = set(), []
    for u in urls:
        u = _normalize_img_url(u)
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _to_float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _readable_segments(properties_name: str) -> list[str]:
    """'0:0;Color:D541;1:0;Size:Adjustable' -> ['Color:D541', 'Size:Adjustable']"""
    parts = []
    for seg in (properties_name or "").split(";"):
        seg = seg.strip()
        if seg and ":" in seg and any(ch.isalpha() for ch in seg):
            parts.append(seg)
    return parts


def _group_skus(skus: list[dict], prop_photo_map: dict[str, str]) -> list[dict]:
    """Agrupa los SKUs por la propiedad principal (color/modelo).

    Cada grupo queda como una sola variante con todos sus talles:
    'Remera roja' -> sizes: ['S', 'M', 'L', 'XL'], precio del grupo.
    """
    groups: dict[str, dict] = {}
    for sku in skus:
        if not isinstance(sku, dict):
            continue
        first_prop = (sku.get("properties") or "").split(";")[0]
        segments = _readable_segments(sku.get("properties_name") or "")
        name = segments[0].replace(":", ": ", 1) if segments else (sku.get("properties_name") or "")
        size_values = [s.partition(":")[2] or s for s in segments[1:]]
        price = _to_float(sku.get("price"))

        group = groups.setdefault(first_prop, {
            "sku_id": str(sku["sku_id"]) if sku.get("sku_id") is not None else None,
            "name": name,
            "image_url": prop_photo_map.get(first_prop),
            "sizes": [],
            "_prices": [],
        })
        group["_prices"].append(price)
        if size_values:
            group["sizes"].append({"name": " / ".join(size_values), "price": price})

    variants = []
    for group in groups.values():
        prices = [p for p in group["_prices"] if p is not None]
        variants.append({
            "sku_id": group["sku_id"],
            "name": group["name"],
            "price_cny": min(prices) if prices else None,
            "sizes": group["sizes"],
            "image_url": group["image_url"],
        })
    return variants


class ScraperError(Exception):
    pass


class CssbuyScraper:
    """Scrapes cssbuy product data using a real browser session.

    Cloudflare blocks plain HTTP clients, so we drive a real Chromium
    instance. Once the session passes the Cloudflare check, product data
    is fetched through the site's own internal API (POST /api/v2/item)
    from inside the page, which returns clean JSON.
    """

    def __init__(self):
        self._pw = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._session_validated = False

    async def start(self, headless: bool = True):
        await self.close()
        self._pw = await async_playwright().start()
        self._context = await self._pw.chromium.launch_persistent_context(
            user_data_dir=str(BROWSER_DATA_DIR),
            headless=headless,
            viewport={"width": 1440, "height": 900},
            locale="en-US",
        )
        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
        self._session_validated = False

    async def close(self):
        if self._context:
            await self._context.close()
            self._context = None
            self._page = None
        if self._pw:
            await self._pw.stop()
            self._pw = None
        self._session_validated = False

    async def _session_ready(self) -> bool:
        try:
            title = await self._page.title()
        except Exception:
            return False
        return "just a moment" not in title.lower()

    async def ensure_session(self, force: bool = False):
        """Load cssbuy and wait until Cloudflare lets us through.

        The validated session is cached: subsequent calls are instant until
        a fetch fails (Cloudflare re-challenge), which forces re-validation.

        Strategy order: headless first (unless disabled via env), then a
        visible browser window (more trustworthy fingerprint) — only when
        a display is available (Windows, o Linux con X/xvfb).
        """
        if self._page and self._session_validated and not force:
            return

        has_display = os.name == "nt" or bool(os.environ.get("DISPLAY"))
        attempts = []
        if PREFER_HEADLESS or not has_display:
            attempts.append(True)
        if has_display:
            attempts.append(False)

        for headless in attempts:
            await self.start(headless=headless)
            await self._page.goto(BASE_URL + "/", wait_until="domcontentloaded")
            for _ in range(60):  # up to ~60s for the challenge to clear
                if await self._session_ready():
                    self._session_validated = True
                    return
                await asyncio.sleep(1)
        raise ScraperError(
            "No se pudo pasar el chequeo de Cloudflare. Probá de nuevo en unos minutos."
        )

    async def _fetch_item_json(self, source_type: str, item_id: str) -> dict:
        """Call the site's internal API from within the page context.

        If the session went stale (Cloudflare re-challenge or dead page),
        re-validate it once and retry.
        """
        for attempt in (1, 2):
            result = await self._page.evaluate(
                """async ({sourceType, itemId}) => {
                    const body = new URLSearchParams({type: sourceType, itemId: itemId, lang: 'en'});
                    const resp = await fetch('/api/v2/item', {
                        method: 'POST',
                        headers: {'X-Requested-With': 'XMLHttpRequest'},
                        body
                    });
                    const text = await resp.text();
                    try { return {ok: true, status: resp.status, json: JSON.parse(text)}; }
                    catch (e) { return {ok: false, status: resp.status, text: text.slice(0, 200)}; }
                }""",
                {"sourceType": source_type, "itemId": item_id},
            )
            if result.get("ok"):
                break
            # Sesión vieja o página muerta: re-validar una vez y reintentar
            self._session_validated = False
            if attempt == 2:
                raise ScraperError(f"Respuesta no-JSON de cssbuy (HTTP {result.get('status')})")
            try:
                await self.ensure_session(force=True)
            except ScraperError:
                raise ScraperError(f"Respuesta no-JSON de cssbuy (HTTP {result.get('status')})")

        payload = result["json"]
        if payload.get("code") != 0:
            raise ScraperError(f"cssbuy devolvió error: {payload.get('msg', 'desconocido')}")
        data = payload.get("data")
        if not data or not data[0]:
            raise ScraperError("cssbuy no devolvió datos del producto")
        info = data[0]
        if info.get("notFound") or (not info.get("title") and not info.get("title_cn")):
            raise ScraperError("Producto no encontrado en cssbuy (link viejo o inválido)")
        return info

    @staticmethod
    def parse_item_url(url: str) -> tuple[str, str]:
        """Extract (source_type, item_id) from a cssbuy or direct marketplace link."""
        url = url.strip()

        # Link de cssbuy: item-<tipo>-<id>.html
        match = ITEM_URL_RE.search(url)
        if match:
            return match.group(1).lower(), match.group(2)

        parsed = urlparse(url)
        host = parsed.netloc.lower()
        query = parse_qs(parsed.query)

        # Link directo de 1688: detail.1688.com/offer/<id>.html
        if "1688.com" in host:
            match = re.search(r"/offer/(\d+)\.html", parsed.path)
            if match:
                return "1688", match.group(1)

        # Taobao / Tmall: item.htm?id=<id>
        if "taobao.com" in host or "tmall.com" in host:
            ids = query.get("id") or query.get("item_id")
            if ids and ids[0].isdigit():
                source = "tmall" if "tmall.com" in host else "taobao"
                return source, ids[0]

        # Weidian: item.html?itemID=<id>
        if "weidian.com" in host:
            ids = query.get("itemID") or query.get("itemId")
            if ids and ids[0].isdigit():
                return "weidian", ids[0]

        raise ScraperError(
            f"Link no reconocido: {url}\n"
            "Formatos válidos: cssbuy (item-<tipo>-<id>.html), 1688 (detail.1688.com/offer/<id>.html), "
            "Taobao/Tmall (item.htm?id=<id>) o Weidian (item.html?itemID=<id>)"
        )

    async def scrape_url(self, url: str) -> dict:
        source_type, item_id = self.parse_item_url(url.strip())
        info = await self._fetch_item_json(source_type, item_id)

        # Galería principal: portada + fotos del producto
        main_images = [info.get("pic_url")]
        for img in info.get("item_imgs") or []:
            if isinstance(img, dict):
                main_images.append(img.get("url"))
            elif isinstance(img, str):
                main_images.append(img)
        main_images = _dedupe(main_images)

        # Mapa de fotos por propiedad ("0:0" -> url) para asignar a cada variante
        prop_photo_map: dict[str, str] = {}
        prop_imgs = info.get("prop_imgs") or {}
        for img in prop_imgs.get("prop_img") or []:
            if isinstance(img, dict):
                u = _normalize_img_url(img.get("url"))
                if u and img.get("properties"):
                    prop_photo_map[img["properties"]] = u
        props_img = info.get("props_img") or {}
        if isinstance(props_img, dict):
            for key, value in props_img.items():
                u = _normalize_img_url(value)
                if u and key not in prop_photo_map:
                    prop_photo_map[key] = u

        # Variantes agrupadas por color/modelo, cada una con todos sus talles
        variants = _group_skus((info.get("skus") or {}).get("sku") or [], prop_photo_map)

        # Fotos de la descripción: array desc_img + <img> embebidos en el HTML de desc
        desc_images = list(info.get("desc_img") or [])
        desc_html = info.get("desc") or ""
        if isinstance(desc_html, str):
            desc_images.extend(IMG_SRC_RE.findall(desc_html))
        desc_images = _dedupe(desc_images)

        return {
            "source_type": source_type,
            "item_id": item_id,
            "title": info.get("title") or info.get("title_cn"),
            "title_cn": info.get("title_cn"),
            "price_cny": _to_float(info.get("price")),
            "image_urls": main_images,
            "desc_images": desc_images,
            "product_url": f"{BASE_URL}/item-{source_type}-{item_id}.html",
            "detail_url": info.get("detail_url"),
            "variants": variants,
        }

    async def scrape_many(self, urls: list[str]):
        """Scrape a list of URLs. Yields (url, product|None, error|None)."""
        if not self._page:
            await self.ensure_session()
        for i, url in enumerate(urls):
            if i > 0:
                await asyncio.sleep(random.uniform(1.5, 3))
            try:
                product = await self.scrape_url(url)
                yield url, product, None
            except Exception as exc:
                yield url, None, str(exc)


_scraper: CssbuyScraper | None = None


async def get_scraper() -> CssbuyScraper:
    global _scraper
    if _scraper is None:
        _scraper = CssbuyScraper()
    return _scraper


async def shutdown_scraper():
    global _scraper
    if _scraper is not None:
        await _scraper.close()
        _scraper = None
