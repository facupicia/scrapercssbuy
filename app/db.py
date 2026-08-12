import json
import os

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv

load_dotenv()

DB_CONFIG = {
    "host": os.getenv("DB_HOST", "localhost"),
    "port": int(os.getenv("DB_PORT", "5432")),
    "user": os.getenv("DB_USER", "postgres"),
    "password": os.getenv("DB_PASSWORD", ""),
}
DB_NAME = os.getenv("DB_NAME", "cssbuy_products")

CREATE_PRODUCTS_SQL = """
CREATE TABLE IF NOT EXISTS products (
    id          SERIAL PRIMARY KEY,
    source_type TEXT NOT NULL,
    item_id     TEXT NOT NULL,
    title       TEXT,
    title_cn    TEXT,
    price_cny   NUMERIC(12, 2),
    image_urls  JSONB DEFAULT '[]'::jsonb,
    desc_images JSONB DEFAULT '[]'::jsonb,
    product_url TEXT,
    detail_url  TEXT,
    category_id INTEGER,
    created_at  TIMESTAMPTZ DEFAULT now(),
    updated_at  TIMESTAMPTZ DEFAULT now(),
    UNIQUE (source_type, item_id)
);
"""

CREATE_CATEGORIES_SQL = """
CREATE TABLE IF NOT EXISTS categories (
    id         SERIAL PRIMARY KEY,
    name       TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ DEFAULT now()
);
"""

CREATE_VARIANTS_SQL = """
CREATE TABLE IF NOT EXISTS product_variants (
    id         SERIAL PRIMARY KEY,
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    sku_id     TEXT,
    name       TEXT,
    price_cny  NUMERIC(12, 2),
    sizes      JSONB DEFAULT '[]'::jsonb,
    image_url  TEXT,
    UNIQUE (product_id, name)
);
"""

MIGRATIONS_SQL = (
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS desc_images JSONB DEFAULT '[]'::jsonb",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS title_cn TEXT",
    "ALTER TABLE products ADD COLUMN IF NOT EXISTS category_id INTEGER",
    "ALTER TABLE products DROP COLUMN IF EXISTS variant_images",
    "ALTER TABLE product_variants ADD COLUMN IF NOT EXISTS sizes JSONB DEFAULT '[]'::jsonb",
    "ALTER TABLE product_variants DROP COLUMN IF EXISTS stock",
    """
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'products_category_id_fkey') THEN
            ALTER TABLE products ADD CONSTRAINT products_category_id_fkey
            FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE SET NULL;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'product_variants_product_id_sku_id_key') THEN
            ALTER TABLE product_variants DROP CONSTRAINT product_variants_product_id_sku_id_key;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'product_variants_product_id_name_key') THEN
            ALTER TABLE product_variants ADD CONSTRAINT product_variants_product_id_name_key
            UNIQUE (product_id, name);
        END IF;
    END $$;
    """,
)

DEFAULT_CATEGORIES = ("remera", "buzo", "campera", "pantalon", "short", "gorra", "accesorios")

UPSERT_PRODUCT_SQL = """
INSERT INTO products (source_type, item_id, title, title_cn, price_cny, image_urls, desc_images,
                      product_url, detail_url, category_id)
VALUES (%(source_type)s, %(item_id)s, %(title)s, %(title_cn)s, %(price_cny)s, %(image_urls)s,
        %(desc_images)s, %(product_url)s, %(detail_url)s, %(category_id)s)
ON CONFLICT (source_type, item_id) DO UPDATE SET
    title       = EXCLUDED.title,
    title_cn    = EXCLUDED.title_cn,
    price_cny   = EXCLUDED.price_cny,
    image_urls  = EXCLUDED.image_urls,
    desc_images = EXCLUDED.desc_images,
    product_url = EXCLUDED.product_url,
    detail_url  = EXCLUDED.detail_url,
    category_id = COALESCE(EXCLUDED.category_id, products.category_id),
    updated_at  = now()
RETURNING id;
"""

INSERT_VARIANT_SQL = """
INSERT INTO product_variants (product_id, sku_id, name, price_cny, sizes, image_url)
VALUES (%(product_id)s, %(sku_id)s, %(name)s, %(price_cny)s, %(sizes)s, %(image_url)s)
ON CONFLICT (product_id, name) DO NOTHING
"""


def _connect(dbname: str = "postgres"):
    return psycopg.connect(dbname=dbname, autocommit=True, **DB_CONFIG)


def init_db():
    """Create the database (if missing), tables and run migrations."""
    with _connect("postgres") as conn:
        exists = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,)
        ).fetchone()
        if not exists:
            conn.execute(f'CREATE DATABASE "{DB_NAME}"')

    with _connect(DB_NAME) as conn:
        conn.execute(CREATE_PRODUCTS_SQL)
        conn.execute(CREATE_CATEGORIES_SQL)
        conn.execute(CREATE_VARIANTS_SQL)
        for stmt in MIGRATIONS_SQL:
            conn.execute(stmt)
        for name in DEFAULT_CATEGORIES:
            conn.execute("INSERT INTO categories (name) VALUES (%s) ON CONFLICT (name) DO NOTHING", (name,))


# ---------- Categorías ----------

def list_categories():
    with _connect(DB_NAME) as conn, conn.cursor(row_factory=dict_row) as cur:
        return cur.execute("SELECT id, name FROM categories ORDER BY name").fetchall()


def create_category(name: str):
    name = name.strip().lower()
    if not name:
        raise ValueError("El nombre de la categoría no puede estar vacío")
    with _connect(DB_NAME) as conn:
        row = conn.execute(
            "INSERT INTO categories (name) VALUES (%s) ON CONFLICT (name) DO NOTHING RETURNING id, name",
            (name,),
        ).fetchone()
        if row is None:  # ya existía
            row = conn.execute(
                "SELECT id, name FROM categories WHERE name = %s", (name,)
            ).fetchone()
        return {"id": row[0], "name": row[1]}


def set_product_category(product_id: int, category_id):
    with _connect(DB_NAME) as conn:
        conn.execute(
            "UPDATE products SET category_id = %s, updated_at = now() WHERE id = %s",
            (category_id, product_id),
        )


# ---------- Productos y variantes ----------

def upsert_product(product: dict, category_id=None) -> int:
    """Insert or update a product and replace its variants. Returns the row id."""
    data = dict(product)
    data["image_urls"] = json.dumps(data.get("image_urls", []))
    data["desc_images"] = json.dumps(data.get("desc_images", []))
    data["category_id"] = category_id
    variants = data.pop("variants", [])

    with _connect(DB_NAME) as conn:
        with conn.transaction():
            product_pk = conn.execute(UPSERT_PRODUCT_SQL, data).fetchone()[0]
            conn.execute("DELETE FROM product_variants WHERE product_id = %s", (product_pk,))
            for v in variants:
                v["product_id"] = product_pk
                v["sizes"] = json.dumps(v.get("sizes", []))
                conn.execute(INSERT_VARIANT_SQL, v)
    return product_pk


def list_products(category_id=None, limit: int = 500):
    where = "WHERE p.category_id = %s" if category_id else ""
    params = [category_id] if category_id else []
    params.append(limit)
    with _connect(DB_NAME) as conn, conn.cursor(row_factory=dict_row) as cur:
        products = cur.execute(
            f"""
            SELECT p.id, p.source_type, p.item_id, p.title, p.title_cn, p.price_cny,
                   p.image_urls, p.desc_images, p.product_url, p.detail_url,
                   p.category_id, c.name AS category_name, p.created_at
            FROM products p
            LEFT JOIN categories c ON c.id = p.category_id
            {where}
            ORDER BY p.updated_at DESC
            LIMIT %s
            """,
            params,
        ).fetchall()

        if products:
            ids = [p["id"] for p in products]
            variants = cur.execute(
                """
                SELECT product_id, sku_id, name, price_cny, sizes, image_url
                FROM product_variants
                WHERE product_id = ANY(%s)
                ORDER BY id
                """,
                (ids,),
            ).fetchall()
            by_product = {}
            for v in variants:
                by_product.setdefault(v.pop("product_id"), []).append(v)
            for p in products:
                p["variants"] = by_product.get(p["id"], [])
    return products


def count_products() -> int:
    with _connect(DB_NAME) as conn:
        return conn.execute("SELECT count(*) FROM products").fetchone()[0]


def list_products_by_ids(product_ids: list[int]):
    """Fetch specific products by their IDs (with variants)."""
    if not product_ids:
        return []
    with _connect(DB_NAME) as conn, conn.cursor(row_factory=dict_row) as cur:
        products = cur.execute(
            """
            SELECT p.id, p.source_type, p.item_id, p.title, p.title_cn, p.price_cny,
                   p.image_urls, p.desc_images, p.product_url, p.detail_url,
                   p.category_id, c.name AS category_name, p.created_at
            FROM products p
            LEFT JOIN categories c ON c.id = p.category_id
            WHERE p.id = ANY(%s)
            ORDER BY p.updated_at DESC
            """,
            (product_ids,),
        ).fetchall()

        if products:
            ids = [p["id"] for p in products]
            variants = cur.execute(
                """
                SELECT product_id, sku_id, name, price_cny, sizes, image_url
                FROM product_variants
                WHERE product_id = ANY(%s)
                ORDER BY id
                """,
                (ids,),
            ).fetchall()
            by_product = {}
            for v in variants:
                by_product.setdefault(v.pop("product_id"), []).append(v)
            for p in products:
                p["variants"] = by_product.get(p["id"], [])
    return products
