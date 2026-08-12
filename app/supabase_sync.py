"""Sync products from local PostgreSQL to Supabase (ecommerce encargos)."""

import json
import os
from datetime import datetime, timezone

import httpx
from dotenv import load_dotenv

from app.db import list_products, list_products_by_ids, list_categories

load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")

TABLE = "encargos_products"


def _headers():
    return {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates",
    }


def _build_row(product: dict) -> dict:
    """Map a scraper product to the Supabase encargos_products schema."""
    variants = []
    for v in product.get("variants", []):
        variants.append({
            "sku_id": v.get("sku_id"),
            "name": v.get("name", ""),
            "price_cny": float(v["price_cny"]) if v.get("price_cny") is not None else None,
            "sizes": v.get("sizes", []),
            "image_url": v.get("image_url"),
        })

    return {
        "scraper_id": product["id"],
        "source_type": product.get("source_type", ""),
        "item_id": product.get("item_id", ""),
        "title": product.get("title") or product.get("title_cn") or "",
        "title_cn": product.get("title_cn"),
        "price_cny": float(product["price_cny"]) if product.get("price_cny") is not None else None,
        "image_urls": product.get("image_urls", []),
        "desc_images": product.get("desc_images", []),
        "product_url": product.get("product_url"),
        "detail_url": product.get("detail_url"),
        "category": product.get("category_name"),
        "variants": json.dumps(variants),
        "activo": True,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }


def sync_to_supabase(product_ids: list[int] | None = None) -> dict:
    """Push selected (or all) products from PostgreSQL to Supabase.

    Args:
        product_ids: List of product IDs to sync. If None, syncs ALL products.
    """
    if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
        return {"ok": False, "error": "SUPABASE_URL o SUPABASE_SERVICE_KEY no configurados en .env"}

    if product_ids:
        products = list_products_by_ids(product_ids)
    else:
        products = list_products()

    if not products:
        return {"ok": True, "synced": 0, "message": "No hay productos para sincronizar"}

    rows = [_build_row(p) for p in products]

    url = f"{SUPABASE_URL}/rest/v1/{TABLE}"

    # Supabase REST API has a batch limit; send in chunks of 100
    synced = 0
    errors = []
    chunk_size = 100

    with httpx.Client(timeout=30) as client:
        for i in range(0, len(rows), chunk_size):
            chunk = rows[i : i + chunk_size]
            resp = client.post(url, headers=_headers(), json=chunk)
            if resp.status_code in (200, 201):
                synced += len(chunk)
            else:
                errors.append(f"Chunk {i//chunk_size + 1}: HTTP {resp.status_code} - {resp.text[:200]}")

    result = {
        "ok": len(errors) == 0,
        "synced": synced,
        "total": len(rows),
    }
    if errors:
        result["errors"] = errors
    return result

