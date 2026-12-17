"""
live_price_rotator.py
Motor de precios y stock EN VIVO con rotación continua para BiciTodo.

- Sincroniza catálogos Shopify completos (precio normal, precio tachado y stock real por variante).
- Rota ofertas de tiendas HTML/JSON-LD ordenadas desde las más antiguas (last_updated ASC).
- Marca stock = 0 automáticamente cuando un producto desaparece (HTTP 404/410) o figura agotado.
- Registra cambios reales en price_history y recalcula products.discount_percent.
- Expone refresh_product_live(product_id) para actualización bajo demanda desde api.py.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime, timezone

import cloudscraper
from bs4 import BeautifulSoup

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "database", "bicitodo.db")
STATUS_PATH = os.path.join(BASE_DIR, "database", "live_price_status.json")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "es-CL,es;q=0.9,en-US;q=0.8",
}

# Tiendas con endpoint público Shopify /products.json (verificadas HTTP 200)
SHOPIFY_STORES = {
    "crossmountain": "https://crossmountain.cl",
    "faucon bikes": "https://fauconbikes.cl",
    "ds bikes": "https://www.dsbikes.cl",
    "satiro bikes": "https://satirobikes.cl",
    "bike new sport": "https://bikenewsport.cl",
    "p3 cycles": "https://p3cycles.cl",
    "trip helmets": "https://triphelmets.com",
}

SKIP_STORES = {"aliexpress"}

@contextmanager
def managed_scraper():
    """Crea una sesión cloudscraper y SIEMPRE cierra sus sockets al terminar (evita Errno 24 Too many open files)."""
    scraper = cloudscraper.create_scraper(
        browser={"browser": "chrome", "platform": "windows", "mobile": False}
    )
    try:
        yield scraper
    finally:
        try:
            scraper.close()
        except Exception:
            pass


def get_db_conn():
    conn = sqlite3.connect(DB_PATH, timeout=20.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 20000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def canonical_store_name(store_name):
    return " ".join(str(store_name or "").lower().split())


def normalize_url(url):
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if not parsed.netloc:
        return ""
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = re.sub(r"/+$", "", parsed.path.lower())
    return f"{netloc}{path}"


def clean_price(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value) if value >= 500 else None

    text = str(value).strip().replace("\xa0", " ")
    if not text:
        return None
    if re.search(r"\b(?:minuto|hora|dia|reading|time|segundo)\b", text, re.IGNORECASE):
        return None

    numeric = text.replace(" ", "")
    if re.fullmatch(r"\d+(?:\.\d{1,2})?", numeric):
        p = int(float(numeric))
        return p if p >= 500 else None

    if "," in text and re.search(r",\d{1,2}\b", text):
        text = text.rsplit(",", 1)[0]

    nums = re.sub(r"[^\d]", "", text)
    if not nums:
        return None
    price = int(nums)
    return price if price >= 500 else None


def walk_json(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_json(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_json(child)


def extract_json_ld_info(soup):
    """Retorna (price, stock_bool_or_none) desde bloques application/ld+json."""
    prices = []
    availabilities = []
    for script in soup.select('script[type="application/ld+json"]'):
        raw = script.string or script.get_text()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue
        for node in walk_json(data):
            node_type = str(node.get("@type", "")).lower()
            if "offer" not in node_type and not ({"price", "lowPrice", "highPrice"} & set(node.keys())):
                continue
            for key in ("price", "lowPrice", "highPrice"):
                p = clean_price(node.get(key))
                if p:
                    prices.append(p)
            avail = str(node.get("availability", "")).lower()
            if avail:
                if any(k in avail for k in ("instock", "limitedavailability", "preorder", "onlineonly")):
                    availabilities.append(True)
                elif any(k in avail for k in ("outofstock", "soldout", "discontinued")):
                    availabilities.append(False)
    price = min(prices) if prices else None
    stock = (True if any(availabilities) else False) if availabilities else None
    return price, stock


def price_from_meta(soup):
    for selector in (
        'meta[property="product:price:amount"]',
        'meta[property="og:price:amount"]',
        'meta[itemprop="price"]',
    ):
        tag = soup.select_one(selector)
        price = clean_price(tag.get("content") if tag else None)
        if price:
            return price
    return None


def old_price_from_html(soup, current_price):
    candidates = []
    for selector in (
        ".price-old",
        ".old-price",
        ".price--old",
        ".compare-at-price",
        ".was-price",
        ".product-price-old",
        "del",
        "s",
    ):
        for tag in soup.select(selector):
            price = clean_price(tag.get_text(" ", strip=True))
            if price and price > current_price:
                candidates.append(price)
    return max(candidates) if candidates else None


def price_from_visible_html(soup):
    for selector in (
        "[data-price]",
        "[data-product-price]",
        ".price_amount",
        ".price-amount",
        ".current-price",
        ".product-price",
        ".product__price",
        ".product-block__price",
        ".price-wrapper .price",
        ".price .money",
        ".money",
        "span.price",
    ):
        candidates = []
        for tag in soup.select(selector)[:12]:
            raw = tag.get("data-price") or tag.get("data-product-price") or tag.get_text(" ", strip=True)
            price = clean_price(raw)
            if price and price >= 500:
                candidates.append(price)
        if candidates:
            return min(candidates)
    return None


def extract_specialized_pricing(soup):
    """Extrae precio actual y precio tachado desde [data-testid='pdp-pricing'] en Specialized Chile."""
    box = soup.select_one('[data-testid="pdp-pricing"]')
    if not box:
        return None, None
    found = []
    for match in re.findall(r'\$\s*\d{1,3}(?:\.\d{3}){1,3}', box.get_text(" ", strip=True)):
        p = clean_price(match)
        if p:
            found.append(p)
    if not found:
        return None, None
    current = min(found)
    old_price = max(found) if max(found) > current else None
    return current, old_price


def detect_html_out_of_stock(soup):
    """Detecta indicadores explícitos de agotado/sin stock en botones o badges del producto."""
    for sel in (
        ".out-of-stock",
        ".sold-out",
        ".agotado",
        ".stock.out-of-stock",
        "button[name='add'][disabled]",
        "button.single_add_to_cart_button[disabled]",
    ):
        if soup.select_one(sel):
            return True
    meta_avail = soup.select_one('meta[property="product:availability"]')
    if meta_avail and "out" in str(meta_avail.get("content", "")).lower():
        return True
    return False


def fetch_shopify_catalog(domain, max_pages=25):
    """
    Descarga el catálogo completo Shopify /products.json con pacing por dominio (2.2s)
    y manejo de HTTP 429. Retorna (catalog_dict, catalog_complete_bool).
    """
    catalog = {}
    catalog_complete = False

    with managed_scraper() as scraper:
        for page in range(1, max_pages + 1):
            url = f"{domain.rstrip('/')}/products.json?limit=250&page={page}"
            resp = None
            for attempt in range(3):
                try:
                    resp = scraper.get(url, headers=HEADERS, timeout=20)
                except Exception as exc:
                    print(f"[Rotator][WARN] Shopify fetch error {url}: {exc}", flush=True)
                    time.sleep(2.5 * (attempt + 1))
                    continue

                if resp.status_code == 429:
                    retry_after = resp.headers.get("Retry-After")
                    try:
                        wait_s = max(3.0, min(10.0, float(retry_after)))
                    except Exception:
                        wait_s = 3.5 * (attempt + 1)
                    time.sleep(wait_s)
                    continue
                break

            if not resp or resp.status_code != 200:
                break

            try:
                products = resp.json().get("products", [])
            except Exception:
                break

            if not products:
                catalog_complete = True
                break

            for product in products:
                handle = product.get("handle")
                if not handle:
                    continue
                variants = product.get("variants") or []
                avail_prices = []
                all_prices = []
                compares = []
                any_available = False

                for v in variants:
                    p = clean_price(v.get("price"))
                    c = clean_price(v.get("compare_at_price"))
                    is_avail = bool(v.get("available", True))
                    if p:
                        all_prices.append(p)
                        if is_avail:
                            any_available = True
                            avail_prices.append(p)
                        if c and c > p:
                            compares.append(c)

                if not all_prices:
                    continue

                current = min(avail_prices) if avail_prices else min(all_prices)
                old_price = max(compares) if compares and max(compares) > current else None
                stock = 1 if any_available else 0
                product_url = f"{domain.rstrip('/')}/products/{handle}"
                catalog[normalize_url(product_url)] = (current, old_price, stock)

            if len(products) < 250:
                catalog_complete = True
                break
            time.sleep(2.2)

    return catalog, catalog_complete


def fetch_single_offer_live(offer):
    """Consulta en vivo una URL individual (Shopify .json si aplica o HTML/JSON-LD)."""
    url = str(offer.get("url") or "").strip()
    if not url or url == "#":
        return {**offer, "status": "skipped", "error": "invalid url"}

    store_key = canonical_store_name(offer.get("store_name"))
    if store_key in SKIP_STORES:
        return {**offer, "status": "skipped", "error": "store skipped"}

    with managed_scraper() as scraper:
        # Fast-path Shopify product JSON (/products/<handle>.json)
        if store_key in SHOPIFY_STORES and "/products/" in url:
            clean_u = url.split("?")[0].rstrip("/")
            json_url = f"{clean_u}.json"
            try:
                r = scraper.get(json_url, headers=HEADERS, timeout=14)
                if r.status_code in (404, 410):
                    return {**offer, "status": "gone", "price": None, "old_price": None, "stock": 0}
                if r.status_code == 200:
                    prod = r.json().get("product") or {}
                    variants = prod.get("variants") or []
                    avail_prices, all_prices, compares = [], [], []
                    any_avail = False
                    for v in variants:
                        p = clean_price(v.get("price"))
                        c = clean_price(v.get("compare_at_price"))
                        is_avail = bool(v.get("available", True))
                        if p:
                            all_prices.append(p)
                            if is_avail:
                                any_avail = True
                                avail_prices.append(p)
                            if c and c > p:
                                compares.append(c)
                    if all_prices:
                        cur = min(avail_prices) if avail_prices else min(all_prices)
                        old = max(compares) if compares and max(compares) > cur else None
                        return {**offer, "status": "ok", "price": cur, "old_price": old, "stock": 1 if any_avail else 0}
            except Exception:
                pass

        # HTML / JSON-LD path with gentle retry
        resp = None
        last_error = None
        for attempt in range(2):
            try:
                resp = scraper.get(url, headers=HEADERS, timeout=16, allow_redirects=True)
            except Exception as exc:
                last_error = str(exc)
                time.sleep(1.2 * (attempt + 1))
                continue
            if resp.status_code in (429, 503):
                last_error = f"HTTP {resp.status_code}"
                time.sleep(2.0 * (attempt + 1))
                continue
            break
        else:
            return {**offer, "status": "failed", "error": last_error or "request failed"}

        if resp.status_code in (404, 410):
            return {**offer, "status": "gone", "price": None, "old_price": None, "stock": 0}
        if resp.status_code >= 400:
            return {**offer, "status": "failed", "error": f"HTTP {resp.status_code}"}

        html_text = resp.text

    soup = BeautifulSoup(html_text, "lxml")
    spec_price, spec_old = extract_specialized_pricing(soup) if "specialized" in store_key else (None, None)
    ld_price, ld_stock = extract_json_ld_info(soup)
    price = spec_price or ld_price or price_from_meta(soup) or price_from_visible_html(soup)
    if not price:
        return {**offer, "status": "failed", "error": "price not found"}

    is_canyon = "canyon" in store_key or "canyon.com" in url.lower()
    is_bike = str(offer.get("category") or "").lower() == "bicicletas"

    if is_canyon and price < 20000:
        price = int(price * 950)

    old_price = spec_old or old_price_from_html(soup, price)
    if is_canyon and old_price and old_price < 20000:
        old_price = int(old_price * 950)

    if is_bike and price < 20000:
        return {**offer, "status": "failed", "error": f"suspicious bike price: {price}"}
    if price < 500:
        return {**offer, "status": "failed", "error": f"price too low: {price}"}

    if ld_stock is not None:
        stock = 1 if ld_stock else 0
    else:
        stock = 0 if detect_html_out_of_stock(soup) else 1

    return {**offer, "status": "ok", "price": price, "old_price": old_price, "stock": stock}


def apply_live_results(results):
    """Persiste resultados en SQLite, registra price_history y actualiza discount_percent."""
    conn = get_db_conn()
    cur = conn.cursor()
    stats = {"ok": 0, "price_changed": 0, "stock_changed": 0, "gone": 0, "failed": 0, "skipped": 0}
    touched_product_ids = set()
    touched_store_ids = set()

    for res in results:
        status = res.get("status")
        if status == "skipped":
            stats["skipped"] += 1
            continue
        if status == "gone":
            stats["gone"] += 1
            cur.execute(
                "UPDATE store_products SET stock = 0, last_updated = datetime('now') WHERE id = ?",
                (res["id"],),
            )
            if res.get("stock") != 0:
                stats["stock_changed"] += 1
            touched_product_ids.add(res["product_id"])
            if res.get("store_id"):
                touched_store_ids.add(res["store_id"])
            continue
        if status != "ok":
            stats["failed"] += 1
            continue

        new_price = int(res["price"])
        new_old = res.get("old_price")
        # Descartar precios tachados absurdos (> 3x el precio actual o > 75% de descuento)
        if not new_old or new_old <= new_price or new_old > new_price * 3:
            new_old = None
        new_stock = int(res.get("stock", 1))

        price_changed = new_price != res.get("price_normal")
        stock_changed = new_stock != (1 if res.get("stock_prev") is None else int(res.get("stock_prev")))

        cur.execute(
            """
            UPDATE store_products
            SET price_normal = ?, price_card = ?, stock = ?, last_updated = datetime('now')
            WHERE id = ?
            """,
            (new_price, new_old, new_stock, res["id"]),
        )
        if price_changed:
            stats["price_changed"] += 1
            cur.execute(
                "INSERT INTO price_history (store_product_id, price) VALUES (?, ?)",
                (res["id"], new_price),
            )
        if stock_changed:
            stats["stock_changed"] += 1

        stats["ok"] += 1
        touched_product_ids.add(res["product_id"])
        if res.get("store_id"):
            touched_store_ids.add(res["store_id"])

    # Recalcular discount_percent de productos afectados
    for pid in touched_product_ids:
        row = cur.execute(
            """
            SELECT price_normal, price_card
            FROM store_products
            WHERE product_id = ? AND price_normal >= 500
            ORDER BY COALESCE(stock, 1) DESC, price_normal ASC
            LIMIT 1
            """,
            (pid,),
        ).fetchone()
        if row and row["price_card"] and row["price_card"] > row["price_normal"]:
            disc = int(round(((row["price_card"] - row["price_normal"]) / row["price_card"]) * 100))
        else:
            disc = 0
        cur.execute("UPDATE products SET discount_percent = ? WHERE id = ?", (disc, pid))

    for sid in touched_store_ids:
        cur.execute("UPDATE stores SET last_scrape = datetime('now') WHERE id = ?", (sid,))

    conn.commit()
    conn.close()
    return stats


def refresh_shopify_stores(store_names=None):
    """Sincroniza en vivo todas (o algunas) tiendas Shopify en paralelo (1 hilo por dominio)."""
    conn = get_db_conn()
    targets = SHOPIFY_STORES
    if store_names:
        wanted = {canonical_store_name(s) for s in store_names}
        targets = {k: v for k, v in SHOPIFY_STORES.items() if k in wanted}

    offers_by_store = {}
    for store_key in targets:
        rows = conn.execute(
            """
            SELECT sp.id, sp.product_id, sp.store_id, sp.url, sp.price_normal,
                   sp.price_card, sp.stock AS stock_prev, s.name AS store_name, p.category
            FROM store_products sp
            JOIN stores s ON s.id = sp.store_id
            JOIN products p ON p.id = sp.product_id
            WHERE LOWER(TRIM(s.name)) = ?
            """,
            (store_key,),
        ).fetchall()
        if rows:
            offers_by_store[store_key] = [dict(r) for r in rows]
    conn.close()

    all_results = []
    per_store = {}

    def _fetch_one(item):
        sk, dom = item
        cat, comp = fetch_shopify_catalog(dom)
        return sk, cat, comp

    with ThreadPoolExecutor(max_workers=min(7, max(1, len(offers_by_store)))) as executor:
        futures = [executor.submit(_fetch_one, (sk, targets[sk])) for sk in offers_by_store]
        for fut in as_completed(futures):
            store_key, catalog, catalog_complete = fut.result()
            offers = offers_by_store[store_key]
            if not catalog:
                per_store[store_key] = {"total": len(offers), "matched": 0, "gone": 0, "complete": False, "error": "catalog_empty"}
                continue

            matched = 0
            gone = 0
            unmatched_skipped = 0
            for o in offers:
                live = catalog.get(normalize_url(o["url"]))
                if live:
                    price, old_price, stock = live
                    all_results.append({**o, "status": "ok", "price": price, "old_price": old_price, "stock": stock})
                    matched += 1
                elif catalog_complete:
                    all_results.append({**o, "status": "gone", "price": None, "old_price": None, "stock": 0})
                    gone += 1
                else:
                    unmatched_skipped += 1

            per_store[store_key] = {
                "total": len(offers),
                "catalog_size": len(catalog),
                "complete": catalog_complete,
                "matched": matched,
                "gone": gone,
                "unmatched_skipped": unmatched_skipped,
            }

    stats = apply_live_results(all_results) if all_results else {"ok": 0, "price_changed": 0, "stock_changed": 0, "gone": 0, "failed": 0, "skipped": 0}
    return {"stats": stats, "stores": per_store}


def rotate_html_batch(batch_size=30, workers=4, store_names=None):
    """
    Rota en round-robin equitativo entre TODAS las tiendas NO-Shopify (o solo store_names),
    priorizando las ofertas con last_updated más antiguo en cada tienda.
    """
    conn = get_db_conn()
    shopify_placeholders = ",".join("?" for _ in SHOPIFY_STORES)
    skip_placeholders = ",".join("?" for _ in SKIP_STORES)

    if store_names:
        wanted = [canonical_store_name(s) for s in store_names]
        wanted_ph = ",".join("?" for _ in wanted)
        where_extra = f"LOWER(TRIM(s.name)) IN ({wanted_ph})"
        params = wanted + [int(batch_size)]
    else:
        where_extra = (
            f"LOWER(TRIM(s.name)) NOT IN ({shopify_placeholders}) "
            f"AND LOWER(TRIM(s.name)) NOT IN ({skip_placeholders})"
        )
        params = list(SHOPIFY_STORES.keys()) + list(SKIP_STORES) + [int(batch_size)]

    rows = conn.execute(
        f"""
        WITH Ranked AS (
            SELECT sp.id, sp.product_id, sp.store_id, sp.url, sp.price_normal,
                   sp.price_card, sp.stock AS stock_prev, sp.last_updated,
                   s.name AS store_name, p.category,
                   ROW_NUMBER() OVER (
                       PARTITION BY sp.store_id
                       ORDER BY COALESCE(sp.last_updated, '1970-01-01') ASC, sp.id ASC
                   ) AS rn
            FROM store_products sp
            JOIN stores s ON s.id = sp.store_id
            JOIN products p ON p.id = sp.product_id
            WHERE {where_extra}
              AND sp.url IS NOT NULL AND sp.url != '' AND sp.url != '#'
        )
        SELECT id, product_id, store_id, url, price_normal, price_card, stock_prev, last_updated, store_name, category
        FROM Ranked
        ORDER BY rn ASC, COALESCE(last_updated, '1970-01-01') ASC, id ASC
        LIMIT ?
        """,
        params,
    ).fetchall()
    conn.close()

    offers = [dict(r) for r in rows]
    if not offers:
        return {"stats": {"ok": 0, "price_changed": 0, "stock_changed": 0, "gone": 0, "failed": 0, "skipped": 0}, "checked": 0}

    results = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {executor.submit(fetch_single_offer_live, o): o for o in offers}
        for fut in as_completed(futures):
            results.append(fut.result())

    stats = apply_live_results(results)
    by_store = {}
    for r in results:
        st = r["store_name"]
        by_store.setdefault(st, {"ok": 0, "gone": 0, "failed": 0})
        k = r["status"] if r["status"] in ("ok", "gone", "failed") else "failed"
        by_store[st][k] += 1
    return {"stats": stats, "checked": len(offers), "by_store": by_store}


def refresh_product_live(product_id: int):
    """Actualiza en vivo todas las ofertas de un producto puntual (usado por API bajo demanda)."""
    conn = get_db_conn()
    rows = conn.execute(
        """
        SELECT sp.id, sp.product_id, sp.store_id, sp.url, sp.price_normal,
               sp.price_card, sp.stock AS stock_prev, sp.last_updated,
               s.name AS store_name, p.category
        FROM store_products sp
        JOIN stores s ON s.id = sp.store_id
        JOIN products p ON p.id = sp.product_id
        WHERE sp.product_id = ?
        """,
        (product_id,),
    ).fetchall()
    conn.close()

    offers = [dict(r) for r in rows]
    if not offers:
        return None

    results = []
    with ThreadPoolExecutor(max_workers=min(4, len(offers))) as executor:
        futures = {executor.submit(fetch_single_offer_live, o): o for o in offers}
        for fut in as_completed(futures):
            results.append(fut.result())

    stats = apply_live_results(results)
    return stats


def save_status(payload):
    try:
        os.makedirs(os.path.dirname(STATUS_PATH), exist_ok=True)
        with open(STATUS_PATH, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def load_status():
    if not os.path.exists(STATUS_PATH):
        return None
    try:
        with open(STATUS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def run_rotation_cycle(include_shopify=True, html_batch_size=30, workers=4):
    started = time.time()
    shopify_report = refresh_shopify_stores() if include_shopify else None
    html_report = rotate_html_batch(batch_size=html_batch_size, workers=workers) if html_batch_size > 0 else None

    payload = {
        "last_run_utc": datetime.now(timezone.utc).isoformat(),
        "duration_seconds": round(time.time() - started, 2),
        "shopify": shopify_report,
        "html_batch": html_report,
    }
    save_status(payload)
    return payload


def main():
    parser = argparse.ArgumentParser(description="Rotador de precios y stock en vivo de BiciTodo.")
    parser.add_argument("--once", action="store_true", help="Ejecuta un ciclo de rotación y termina.")
    parser.add_argument("--loop", action="store_true", help="Ejecuta rotación continua en bucle.")
    parser.add_argument("--shopify-only", action="store_true", help="Solo sincronizar tiendas Shopify.")
    parser.add_argument("--html-batch", type=int, default=30, help="Ofertas HTML a rotar por ciclo.")
    parser.add_argument("--workers", type=int, default=4, help="Hilos concurrentes para páginas HTML.")
    parser.add_argument("--stores", nargs="*", help="Restringir a tiendas exactas (ej. --stores \"Specialized Chile\").")
    parser.add_argument("--interval-seconds", type=int, default=900, help="Pausa entre ciclos en modo --loop (default 15 min).")
    parser.add_argument("--shopify-every-cycles", type=int, default=4, help="Cada cuántos ciclos re-sincronizar Shopify completo.")
    args = parser.parse_args()

    if args.stores:
        shopify_targets = [s for s in args.stores if canonical_store_name(s) in SHOPIFY_STORES]
        html_targets = [s for s in args.stores if canonical_store_name(s) not in SHOPIFY_STORES]
        out = {}
        if shopify_targets:
            out["shopify"] = refresh_shopify_stores(store_names=shopify_targets)
        if html_targets:
            out["html"] = rotate_html_batch(batch_size=args.html_batch, workers=args.workers, store_names=html_targets)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    if args.loop:
        cycle = 0
        print(f"[Rotator] Iniciando rotación continua cada {args.interval_seconds}s (HTML batch={args.html_batch})...")
        while True:
            cycle += 1
            do_shopify = (cycle == 1) or (cycle % max(1, args.shopify_every_cycles) == 0)
            try:
                report = run_rotation_cycle(
                    include_shopify=do_shopify,
                    html_batch_size=0 if args.shopify_only else args.html_batch,
                    workers=args.workers,
                )
                print(f"[Rotator] Ciclo #{cycle} completado en {report['duration_seconds']}s: {json.dumps(report, ensure_ascii=False)}")
            except Exception as exc:
                print(f"[Rotator][ERROR] Ciclo #{cycle}: {exc}")
            time.sleep(args.interval_seconds)
    else:
        report = run_rotation_cycle(
            include_shopify=True,
            html_batch_size=0 if args.shopify_only else args.html_batch,
            workers=args.workers,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
