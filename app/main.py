import asyncio
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.db import (
    count_products,
    create_category,
    init_db,
    list_categories,
    list_products,
    set_product_category,
    upsert_product,
)
from app.scraper import get_scraper, shutdown_scraper
from app.supabase_sync import sync_to_supabase

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

app = FastAPI(title="CSSBuy Scraper")

# Estado del job de scraping en curso (uno a la vez, alcanza para uso ocasional)
scrape_job = {
    "running": False,
    "total": 0,
    "done": 0,
    "results": [],
    "phase": "",
    "started_at": None,
}


class ScrapeRequest(BaseModel):
    url: str
    category_id: int | None = None


class CategoryRequest(BaseModel):
    name: str


class ProductCategoryRequest(BaseModel):
    category_id: int | None = None


@app.on_event("startup")
async def startup():
    init_db()


@app.on_event("shutdown")
async def shutdown():
    await shutdown_scraper()


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request=request, name="index.html")


# ---------- Categorías ----------

@app.get("/api/categories")
async def api_list_categories():
    return {"categories": list_categories()}


@app.post("/api/categories")
async def api_create_category(req: CategoryRequest):
    try:
        category = create_category(req.name)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return category


@app.patch("/api/products/{product_id}/category")
async def api_set_product_category(product_id: int, req: ProductCategoryRequest):
    set_product_category(product_id, req.category_id)
    return {"ok": True}


# ---------- Productos ----------

@app.get("/api/products")
async def api_products(category_id: int | None = None):
    products = list_products(category_id=category_id)
    for p in products:
        if p.get("price_cny") is not None:
            p["price_cny"] = float(p["price_cny"])
        if p.get("created_at"):
            p["created_at"] = p["created_at"].isoformat()
        for v in p.get("variants", []):
            if v.get("price_cny") is not None:
                v["price_cny"] = float(v["price_cny"])
    return {"count": count_products(), "products": products}


# ---------- Sync a Supabase ----------

class SyncRequest(BaseModel):
    product_ids: list[int] | None = None

@app.post("/sync-supabase")
async def api_sync_supabase(req: SyncRequest = SyncRequest()):
    """Push selected products to the ecommerce Supabase DB."""
    import asyncio
    result = await asyncio.to_thread(sync_to_supabase, req.product_ids)
    status = 200 if result.get("ok") else 500
    return JSONResponse(result, status_code=status)


# ---------- Scrape ----------

@app.post("/scrape")
async def scrape(req: ScrapeRequest):
    if scrape_job["running"]:
        return JSONResponse(
            {"error": "Ya hay un scrape en curso, esperá a que termine."}, status_code=409
        )

    url = req.url.strip()
    if not url:
        return JSONResponse({"error": "No se recibió ningún link."}, status_code=400)

    import time
    scrape_job.update({
        "running": True,
        "total": 1,
        "done": 0,
        "results": [],
        "phase": "Iniciando...",
        "started_at": time.time(),
    })
    asyncio.create_task(_run_scrape(url, req.category_id))
    return {"started": True, "total": 1}


@app.get("/scrape/status")
async def scrape_status():
    import time
    job = dict(scrape_job)
    if job.get("started_at"):
        job["elapsed"] = round(time.time() - job["started_at"], 1)
    else:
        job["elapsed"] = 0
    return job


async def _run_scrape(url: str, category_id: int | None):
    try:
        scraper = await get_scraper()
        scrape_job["phase"] = "Abriendo navegador / Cloudflare..."
        await scraper.ensure_session()
        scrape_job["phase"] = "Obteniendo datos del producto..."
        try:
            product = await scraper.scrape_url(url)
        except Exception as exc:
            scrape_job["results"].append({"url": url, "ok": False, "error": str(exc)})
        else:
            scrape_job["phase"] = "Guardando en la base de datos..."
            try:
                upsert_product(product, category_id=category_id)
                scrape_job["results"].append(
                    {
                        "url": url,
                        "ok": True,
                        "title": product["title"],
                        "variants": len(product.get("variants") or []),
                    }
                )
            except Exception as exc:
                scrape_job["results"].append(
                    {"url": url, "ok": False, "error": f"Error guardando en DB: {exc}"}
                )
        scrape_job["done"] = 1
        scrape_job["phase"] = "Listo"
    except Exception as exc:
        scrape_job["results"].append({"url": url, "ok": False, "error": str(exc)})
        scrape_job["done"] = 1
        scrape_job["phase"] = "Error"
    finally:
        scrape_job["running"] = False
