"""
import_price_feed.py
Importador oficial de feeds de precios y stock para BiciTodo.

Soporta formatos estándar entregados por tiendas partners y redes de afiliados
(Google Shopping XML/RSS/Atom, Awin/Soicos/WooCommerce/Shopify CSV y JSON),
tanto desde archivo local (--file) como desde URL remota (--url).

Ejemplos de uso:
  python backend/import_price_feed.py --store "iBikes" --url https://ibikes.cl/feed-google-shopping.xml
  python backend/import_price_feed.py --store "Decathlon" --file imports/decathlon_awin.csv
  python backend/import_price_feed.py --store "Decathlon" --file imports/decathlon.csv --dry-run
"""
import argparse
import csv
import io
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

from live_price_rotator import (
    HEADERS,
    apply_live_results,
    canonical_store_name,
    clean_price,
    get_db_conn,
    normalize_url,
)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass


def parse_stock_flag(raw_value):
    if raw_value is None or str(raw_value).strip() == "":
        return 1
    val = str(raw_value).strip().lower()
    if val in {"0", "false", "no", "out of stock", "out_of_stock", "outofstock", "sold out", "sold_out", "agotado", "sin stock", "discontinued"}:
        return 0
    if val in {"1", "true", "yes", "si", "sí", "in stock", "in_stock", "instock", "available", "disponible", "preorder", "backorder"}:
        return 1
    if val.isdigit():
        return 1 if int(val) > 0 else 0
    return 1


def _local_tag(tag):
    return tag.split("}", 1)[-1].lower() if "}" in tag else tag.lower()


def parse_xml_feed(content_text):
    """Parsea feeds Google Shopping XML (RSS <item> o Atom <entry>)."""
    root = ET.fromstring(content_text.strip())
    entries = []
    for elem in root.iter():
        t = _local_tag(elem.tag)
        if t not in ("item", "entry"):
            continue
        fields = {}
        for child in elem:
            ct = _local_tag(child.tag)
            text = (child.text or "").strip()
            if ct == "link" and not text and child.attrib.get("href"):
                text = child.attrib["href"].strip()
            if text and ct not in fields:
                fields[ct] = text

        url = fields.get("link") or fields.get("url") or fields.get("mobile_link") or ""
        sku = fields.get("id") or fields.get("mpn") or fields.get("sku") or ""
        reg_price = clean_price(fields.get("price"))
        sale_price = clean_price(fields.get("sale_price"))
        price = sale_price or reg_price
        old_price = reg_price if (sale_price and reg_price and reg_price > sale_price) else None
        stock = parse_stock_flag(fields.get("availability") or fields.get("stock"))

        if (url or sku) and price:
            entries.append({"url": url, "sku": sku, "price": price, "old_price": old_price, "stock": stock})
    return entries


def _first_col(row_lower, candidates):
    for key in candidates:
        val = row_lower.get(key)
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return ""


def parse_csv_feed(content_text):
    """Parsea CSV de afiliados (Awin, Soicos, WooCommerce, Shopify o personalizado)."""
    sample = content_text[:4096]
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(content_text), delimiter=delimiter)
    entries = []

    for row in reader:
        low = {str(k or "").strip().lower(): v for k, v in row.items()}
        url = _first_col(low, ["url", "link", "product_url", "merchant_deep_link", "aw_deep_link", "product_link"])
        sku = _first_col(low, ["sku", "id", "merchant_product_id", "mpn", "codigo", "product_id"])
        sale_p = clean_price(_first_col(low, ["sale_price", "precio_oferta", "precio_normal", "search_price", "price", "precio"]))
        reg_p = clean_price(_first_col(low, ["regular_price", "compare_at_price", "rrp_price", "old_price", "precio_anterior", "precio_lista", "price"]))

        price = sale_p or reg_p
        old_price = reg_p if (reg_p and price and reg_p > price) else None
        stock = parse_stock_flag(_first_col(low, ["availability", "in_stock", "stock", "stock_status", "disponible"]))

        if (url or sku) and price:
            entries.append({"url": url, "sku": sku, "price": price, "old_price": old_price, "stock": stock})
    return entries


def parse_json_feed(content_text):
    """Parsea feeds JSON (lista de productos o dict con clave products/items/data)."""
    raw = json.loads(content_text)
    if isinstance(raw, dict):
        items = raw.get("products") or raw.get("items") or raw.get("data") or []
    elif isinstance(raw, list):
        items = raw
    else:
        items = []

    entries = []
    for item in items:
        if not isinstance(item, dict):
            continue
        low = {str(k).lower(): v for k, v in item.items()}
        url = str(low.get("url") or low.get("link") or low.get("product_url") or "").strip()
        sku = str(low.get("sku") or low.get("id") or "").strip()
        sale_p = clean_price(low.get("sale_price") or low.get("price") or low.get("price_normal"))
        reg_p = clean_price(low.get("regular_price") or low.get("compare_at_price") or low.get("old_price") or low.get("price_card"))
        price = sale_p or reg_p
        old_price = reg_p if (reg_p and price and reg_p > price) else None
        stock = parse_stock_flag(low.get("availability") if "availability" in low else low.get("stock", low.get("in_stock", 1)))
        if (url or sku) and price:
            entries.append({"url": url, "sku": sku, "price": price, "old_price": old_price, "stock": stock})
    return entries


def load_feed_content(file_path=None, url=None):
    if file_path:
        with open(file_path, "r", encoding="utf-8-sig") as f:
            return f.read(), file_path
    resp = requests.get(url, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    return resp.text, url


def detect_and_parse(content_text, source_hint=""):
    stripped = content_text.lstrip()
    hint = source_hint.lower()
    if stripped.startswith("<") or hint.endswith(".xml"):
        return "xml", parse_xml_feed(content_text)
    if stripped.startswith("{") or stripped.startswith("[") or hint.endswith(".json"):
        return "json", parse_json_feed(content_text)
    return "csv", parse_csv_feed(content_text)


def sync_feed_to_db(entries, store_name=None, dry_run=False):
    conn = get_db_conn()
    params = []
    where = ["1=1"]
    if store_name:
        where.append("LOWER(TRIM(s.name)) = ?")
        params.append(canonical_store_name(store_name))

    rows = conn.execute(
        f"""
        SELECT sp.id, sp.product_id, sp.store_id, sp.sku, sp.url,
               sp.price_normal, sp.price_card, sp.stock AS stock_prev,
               s.name AS store_name, p.category
        FROM store_products sp
        JOIN stores s ON s.id = sp.store_id
        JOIN products p ON p.id = sp.product_id
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchall()
    conn.close()

    by_url = {}
    by_sku = {}
    for r in rows:
        d = dict(r)
        nu = normalize_url(d["url"])
        if nu:
            by_url[nu] = d
        if d["sku"]:
            by_sku[str(d["sku"]).strip().lower()] = d

    matched_results = []
    seen_offer_ids = set()
    skipped_invalid = 0

    for item in entries:
        offer = None
        if item["url"]:
            offer = by_url.get(normalize_url(item["url"]))
        if not offer and item["sku"]:
            offer = by_sku.get(str(item["sku"]).strip().lower())
        if not offer or offer["id"] in seen_offer_ids:
            continue

        is_bike = str(offer.get("category") or "").lower() == "bicicletas"
        if is_bike and item["price"] < 20000:
            skipped_invalid += 1
            continue
        if item["price"] < 500:
            skipped_invalid += 1
            continue

        seen_offer_ids.add(offer["id"])
        matched_results.append({
            **offer,
            "status": "ok",
            "price": item["price"],
            "old_price": item["old_price"],
            "stock": item["stock"],
        })

    if dry_run:
        price_changes = sum(1 for r in matched_results if r["price"] != r["price_normal"])
        stock_changes = sum(1 for r in matched_results if r["stock"] != (1 if r["stock_prev"] is None else int(r["stock_prev"])))
        stats = {
            "ok": len(matched_results),
            "price_changed": price_changes,
            "stock_changed": stock_changes,
            "gone": 0,
            "failed": 0,
            "skipped": skipped_invalid,
        }
    else:
        stats = apply_live_results(matched_results) if matched_results else {
            "ok": 0, "price_changed": 0, "stock_changed": 0, "gone": 0, "failed": 0, "skipped": skipped_invalid
        }

    return {
        "mode": "dry-run" if dry_run else "apply",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "store_filter": store_name,
        "feed_entries": len(entries),
        "db_offers_considered": len(rows),
        "matched": len(matched_results),
        "stats": stats,
    }


def main():
    parser = argparse.ArgumentParser(description="Importador oficial de feeds XML/CSV/JSON para BiciTodo.")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--file", help="Ruta a archivo local (.xml, .csv o .json)")
    src.add_argument("--url", help="URL remota del feed oficial de la tienda o red de afiliados")
    parser.add_argument("--store", help="Nombre exacto de la tienda en BiciTodo (ej. 'iBikes', 'Decathlon')")
    parser.add_argument("--dry-run", action="store_true", help="Simula la actualización sin modificar la base de datos")
    args = parser.parse_args()

    content, hint = load_feed_content(file_path=args.file, url=args.url)
    fmt, entries = detect_and_parse(content, hint)
    report = sync_feed_to_db(entries, store_name=args.store, dry_run=args.dry_run)
    report["format"] = fmt
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
