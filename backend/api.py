# api.py - Dynamic High-Performance FastAPI Backend for BiciTodo
from fastapi import FastAPI, Query, HTTPException, Response, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from supabase import create_client, Client
import sqlite3
import json
import os
import sys
import mimetypes
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone
from collections import defaultdict

# Asegurar imports locales tanto con `uvicorn api:app` como con `uvicorn backend.api:app` (Oracle Cloud)
_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

# Register WebP mime type for consistent serving headers across operating systems
mimetypes.add_type('image/webp', '.webp')

app = FastAPI(
    title="BiciTodo API",
    description="API dinámica y de alto rendimiento para el comparador de precios de ciclismo en Chile",
    version="1.0.0"
)

# Configure CORS Middleware
_default_origins = [
    "https://bicitodo.cl",
    "https://www.bicitodo.cl",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
]
_extra_origins = [
    o.strip()
    for o in os.environ.get("CORS_ORIGINS", "").split(",")
    if o.strip()
]
ALLOWED_ORIGINS = _default_origins + _extra_origins

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "database", "bicitodo.db")

# Configuración de Supabase
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip()
SUPABASE_KEY = (
    os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    or os.environ.get("SUPABASE_KEY")
    or ""
).strip()

# Cliente Supabase
supabase_client: Client = None
if SUPABASE_URL and SUPABASE_KEY:
    try:
        supabase_client = create_client(SUPABASE_URL, SUPABASE_KEY)
        print("[Supabase] Conectado exitosamente en la API.")
    except Exception as e:
        print(f"[Supabase] Error de conexión: {e}")

def get_db_connection():
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn

# Enable WAL mode once at startup for safer concurrent reads/writes
if os.path.exists(DB_PATH):
    try:
        _init_conn = sqlite3.connect(DB_PATH, timeout=15.0)
        _init_conn.execute("PRAGMA journal_mode = WAL")
        _init_conn.close()
    except Exception:
        pass

def build_product_summary(row, full_specs):
    parts = []
    product_type = row["type"]
    frame_type = row["frame_type"]
    wheel_size = row["wheel_size"]

    if product_type:
        parts.append(str(product_type).title())
    if frame_type:
        parts.append(str(frame_type))
    if wheel_size:
        wheel_label = str(wheel_size)
        parts.append(wheel_label if wheel_label.lower().startswith("aro") else f"Aro {wheel_label}")

    if not parts and full_specs:
        for key in ("Transmision", "Transmisión", "Cuadro", "Horquilla"):
            value = full_specs.get(key)
            if value:
                parts.append(str(value))
            if len(parts) >= 2:
                break

    if not parts:
        parts.append(f"{row['brand']} {row['model']}")

    return " • ".join(parts[:3])

def normalize_store_key(store_name):
    key = (
        (store_name or "")
        .lower()
        .replace(" ", "")
        .replace("_", "")
        .replace("-", "")
        .replace("(", "")
        .replace(")", "")
    )
    aliases = {
        "oxfordstore": "oxford",
        "trekchile": "trek",
        "specializedchile": "specialized",
        "totemchile": "totem",
        "fauconbikes": "faucon",
        "satirobikes": "satiro",
        "dsbikes": "dsbikes",
        "vidaurrebikes": "vidaurre",
        "mercadolibre": "mercadolibre",
        "aliexpress": "aliexpress",
        "bikeplus": "bikeplus",
        "bikeshop": "bikeshop",
        "fullbike": "fullbike",
        "savabikeschile": "savachile",
        "javabikeschile": "java",
        "bluebikesunpeedoficial": "bluebike",
        "bikenewsport": "bikenew",
        "copenhague": "copenhague",
        "p3cycles": "p3cycles",
        "canyonchile": "canyon",
    }
    return aliases.get(key, key)

def slugify(value):
    text = str(value or "")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return re.sub(r"^-+|-+$", "", text)[:90]

def xml_escape(value):
    return (
        str(value or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )

STORE_FILTER_ALIASES = {
    "oxford": ["oxfordstore"],
    "trek": ["trekchile"],
    "specialized": ["specializedchile"],
    "totem": ["totemchile"],
    "faucon": ["fauconbikes"],
    "satiro": ["satirobikes"],
    "dsbikes": ["dsbikes"],
    "vidaurre": ["vidaurrebikes"],
    "fullbike": ["fullbike"],
    "p3cycles": ["p3cycles"],
    "canyon": ["canyonchile"],
    "bluebike": ["bluebikesunpeedoficial"],
    "java": ["javabikeschile"],
    "savachile": ["savabikeschile"],
    "bikenew": ["bikenewsport"],
}

def expand_store_filter_keys(store_keys):
    expanded = []
    for key in store_keys:
        if key and key not in expanded:
            expanded.append(key)
        for alias in STORE_FILTER_ALIASES.get(key, []):
            if alias not in expanded:
                expanded.append(alias)
    return expanded

@app.get("/api/stats")
def get_stats():
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        counts = {}
        for category in ("bicicletas", "accesorios", "repuestos"):
            cursor.execute("SELECT COUNT(*) as total FROM products WHERE category = ?", (category,))
            counts[category] = cursor.fetchone()["total"]
        cursor.execute("SELECT COUNT(*) as total FROM stores")
        counts["tiendas"] = cursor.fetchone()["total"]
        return counts
    finally:
        conn.close()

@app.get("/robots.txt")
async def robots_txt():
    content = "User-agent: *\nAllow: /\nSitemap: https://bicitodo.cl/sitemap.xml\n"
    return Response(content=content, media_type="text/plain")

@app.get("/ads.txt")
async def ads_txt():
    content = "google.com, pub-1456280662997557, DIRECT, f08c47fec0942fa0\n"
    return Response(content=content, media_type="text/plain")

@app.get("/sitemap.xml")
def sitemap_xml():
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        rows = cursor.execute(
            """
            SELECT p.id, p.brand, p.model, p.category
            FROM products p
            WHERE COALESCE(p.is_international, 0) = 0
            ORDER BY
                CASE p.category
                    WHEN 'bicicletas' THEN 0
                    WHEN 'accesorios' THEN 1
                    WHEN 'repuestos' THEN 2
                    ELSE 3
                END,
                p.id DESC
            LIMIT 10000
            """
        ).fetchall()

        today_str = datetime.now().strftime("%Y-%m-%d")
        static_pages = [
            ("https://bicitodo.cl/", "daily", "1.0"),
            ("https://bicitodo.cl/bikefit.html", "weekly", "0.9"),
            ("https://bicitodo.cl/blog/", "daily", "0.9"),
            ("https://bicitodo.cl/blog/guia-bicicleta-gravel-chile.html", "monthly", "0.85"),
            ("https://bicitodo.cl/blog/shimano-gamas-transmisiones-ruta-mtb.html", "monthly", "0.85"),
            ("https://bicitodo.cl/blog/como-elegir-talla-bicicleta-bikefit.html", "monthly", "0.85"),
            ("https://bicitodo.cl/blog/guia-primera-bicicleta-mtb-chile.html", "monthly", "0.85"),
            ("https://bicitodo.cl/blog/frenos-hidraulicos-vs-mecanicos-bicicleta.html", "monthly", "0.85"),
            ("https://bicitodo.cl/blog/mantencion-basica-bicicleta-en-casa.html", "monthly", "0.85"),
            ("https://bicitodo.cl/blog/como-elegir-casco-luces-seguridad-ciclismo-chile.html", "monthly", "0.85"),
            ("https://bicitodo.cl/blog/bicicleta-ruta-vs-gravel-vs-hibrida-cual-elegir.html", "monthly", "0.85"),
            ("https://bicitodo.cl/sobre-nosotros.html", "monthly", "0.8"),
            ("https://bicitodo.cl/contacto.html", "monthly", "0.7"),
            ("https://bicitodo.cl/politica-privacidad.html", "monthly", "0.6"),
            ("https://bicitodo.cl/terminos-condiciones.html", "monthly", "0.6"),
        ]
        urls = [
            f"""  <url>
    <loc>{loc}</loc>
    <lastmod>{today_str}</lastmod>
    <changefreq>{freq}</changefreq>
    <priority>{prio}</priority>
  </url>"""
            for loc, freq, prio in static_pages
        ]
        for row in rows:
            slug = slugify(f"{row['brand']} {row['model']}")
            loc = f"https://bicitodo.cl/?producto={row['id']}-{slug}" if slug else f"https://bicitodo.cl/?producto={row['id']}"
            priority = "0.9" if row["category"] == "bicicletas" else "0.7"
            urls.append(f"""
  <url>
    <loc>{xml_escape(loc)}</loc>
    <changefreq>weekly</changefreq>
    <priority>{priority}</priority>
  </url>""".strip())

        xml = "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
        xml += "<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">\n"
        xml += "\n".join(urls)
        xml += "\n</urlset>\n"
        return Response(content=xml, media_type="application/xml")
    finally:
        conn.close()

@app.get("/api/productos")
def get_productos(
    page: int = Query(1, ge=1, description="Número de página"),
    limit: int = Query(20, ge=1, le=100, description="Productos por página"),
    tienda: str = Query(None, description="Filtrar por tienda o lista de tiendas (separadas por coma)"),
    categoria: str = Query(None, description="Filtrar por categoría (bicicletas, accesorios, repuestos)"),
    search: str = Query(None, description="Término de búsqueda"),
    price_min: int = Query(None, description="Precio mínimo"),
    price_max: int = Query(None, description="Precio máximo"),
    brand: str = Query(None, description="Filtrar por marca o lista de marcas (separadas por coma)"),
    tipo: str = Query(None, description="Filtrar por tipo/subcategoria o lista de tipos (separados por coma)"),
    aro: str = Query(None, description="Filtrar por tamano de aro o lista de aros (separados por coma)"),
    sort_by: str = Query("relevant", description="Ordenamiento: relevant, price-asc, price-desc, discount, stores"),
    discount_min: int = Query(None, description="Descuento mínimo en porcentaje"),
    internacional: bool = Query(None, description="Filtrar por internacional (AliExpress)"),
    quick_filter: str = Query(None, description="Filtro rápido de AliExpress: bestseller, toprated, trends, value"),
    producto_id: int = Query(None, description="Cargar un producto exacto por ID para enlaces compartibles"),
    spec: str = Query(None, description="Filtrar por nivel de componente o especificación"),
    seed: int = Query(None, description="Semilla de rotación para variar las bicicletas mostradas en el inicio")
):
    """
    Endpoint de búsqueda y paginación dinámico de alto rendimiento.
    - Soporta múltiples filtros dinámicos (tienda, marca, precio, búsqueda por texto).
    - Implementa mezcla equitativa (Fair Mix) de tiendas en el Home mediante ROW_NUMBER() si no hay filtros activos.
    - Soporta ordenamiento por relevancia, precio y mayor descuento.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    
    try:
        # Construcción dinámica de filtros WHERE
        where_clauses = []
        where_params = []
        # Sanity protection: exclude test items, 1 peso or invalid low prices
        where_clauses.append("pco.price_normal >= 500")
        where_clauses.append("NOT (p.category = 'bicicletas' AND pco.price_normal < 20000)")

        if producto_id is not None:
            where_clauses.append("p.id = ?")
            where_params.append(producto_id)
        
        # Filtro de categoría
        if categoria:
            where_clauses.append("p.category = ?")
            where_params.append(categoria)
            
        # Filtro de tiendas (soporta múltiples separadas por coma)
        if tienda:
            stores_list = [
                t.strip().lower().replace(" ", "").replace("_", "").replace("-", "").replace("(", "").replace(")", "")
                for t in tienda.split(",")
            ]
            stores_list = expand_store_filter_keys(stores_list)
            placeholders = ",".join("?" for _ in stores_list)
            # En la base de datos limpiamos el nombre para comparar con storeKey
            where_clauses.append(
                f"LOWER(REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(s.name, ' ', ''), '_', ''), '-', ''), '(', ''), ')', '')) IN ({placeholders})"
            )
            where_params.extend(stores_list)
            
        # Filtro de marcas (soporta múltiples separadas por coma)
        if brand:
            brands_list = [b.strip().lower() for b in brand.split(",")]
            placeholders = ",".join("?" for _ in brands_list)
            where_clauses.append(f"LOWER(p.brand) IN ({placeholders})")
            where_params.extend(brands_list)

        # Filtro de tipo/subcategoria
        if tipo:
            types_list = [t.strip().lower() for t in tipo.split(",") if t.strip()]
            if types_list:
                placeholders = ",".join("?" for _ in types_list)
                where_clauses.append(f"LOWER(p.type) IN ({placeholders})")
                where_params.extend(types_list)

        # Filtro de aro para bicicletas
        if aro:
            wheel_list = [w.strip().lower() for w in aro.split(",") if w.strip()]
            if wheel_list:
                placeholders = ",".join("?" for _ in wheel_list)
                where_clauses.append(f"LOWER(COALESCE(p.wheel_size, '')) IN ({placeholders})")
                where_params.extend(wheel_list)
            
        # Filtro de rango de precio
        if price_min is not None:
            where_clauses.append("pco.price_normal >= ?")
            where_params.append(price_min)
        if price_max is not None:
            where_clauses.append("pco.price_normal <= ?")
            where_params.append(price_max)
            
        # Filtro de búsqueda por texto (búsqueda multi-token inteligente)
        if search:
            raw_tokens = [tok.strip().lower() for tok in search.split() if tok.strip()]
            stop_words = {"de", "la", "el", "los", "las", "en", "con", "para", "por", "una", "un"}
            category_synonyms = {
                "bicicleta": "bicicletas", "bicicletas": "bicicletas", "bici": "bicicletas", "bicis": "bicicletas", "bike": "bicicletas", "bikes": "bicicletas",
                "accesorio": "accesorios", "accesorios": "accesorios",
                "repuesto": "repuestos", "repuestos": "repuestos", "componente": "repuestos", "componentes": "repuestos"
            }
            filtered_tokens = [t for t in raw_tokens if t not in stop_words]
            if not filtered_tokens:
                filtered_tokens = raw_tokens

            non_cat_tokens = [t for t in filtered_tokens if t not in category_synonyms]
            cat_tokens = [t for t in filtered_tokens if t in category_synonyms]

            if cat_tokens and not categoria:
                inferred_cat = category_synonyms[cat_tokens[0]]
                where_clauses.append("LOWER(p.category) = ?")
                where_params.append(inferred_cat)

            active_tokens = non_cat_tokens if non_cat_tokens else filtered_tokens
            for tok in active_tokens:
                tok_query = f"%{tok}%"
                where_clauses.append(
                    "(LOWER(p.brand) LIKE ? OR LOWER(p.model) LIKE ? OR LOWER(COALESCE(p.category, '')) LIKE ? OR LOWER(COALESCE(p.type, '')) LIKE ? OR LOWER(COALESCE(p.specs, '')) LIKE ? OR LOWER(COALESCE(p.frame_type, '')) LIKE ? OR LOWER(COALESCE(s.name, '')) LIKE ?)"
                )
                where_params.extend([tok_query, tok_query, tok_query, tok_query, tok_query, tok_query, tok_query])

        # Filtro por nivel de componente / especificación técnica
        if spec:
            spec_key = spec.strip().lower()
            spec_patterns = {
                "deore": ["%deore%"],
                "cues": ["%cues%"],
                "xt": ["% xt%", "%-xt%", "%slx%", "%xtr%"],
                "105": ["%105%", "%ultegra%", "%dura-ace%", "%dura ace%"],
                "tourney": ["%tourney%", "%altus%", "%acera%", "%alivio%"],
                "sram": ["%sram%", "%eagle%", "% gx%", "% axs%", "% nx%", "% sx%"],
                "hidraulico": ["%hidraul%", "%hidrául%", "%hydraulic%", "%mt200%"],
                "carbon": ["%carbon%", "%fibra de carbono%", "%cf %", "%slr%"]
            }.get(spec_key, [f"%{spec_key}%"])
            or_parts = []
            for pat in spec_patterns:
                or_parts.append("(LOWER(p.model) LIKE ? OR LOWER(COALESCE(p.specs, '')) LIKE ? OR LOWER(COALESCE(p.frame_type, '')) LIKE ?)")
                where_params.extend([pat, pat, pat])
            where_clauses.append("(" + " OR ".join(or_parts) + ")")

        # Filtro de descuento mínimo
        if discount_min is not None:
            where_clauses.append("pco.price_card IS NOT NULL AND pco.price_card > 0 AND ((CAST(pco.price_card AS REAL) - pco.price_normal) / pco.price_card) * 100 >= ?")
            where_params.append(discount_min)

        # Filtro de internacionalidad (AliExpress vs Tiendas Locales)
        if producto_id is not None:
            pass
        elif internacional is True:
            where_clauses.append("p.is_international = 1")
        else:
            where_clauses.append("p.is_international = 0")

        # Filtro rápido para AliExpress
        if quick_filter:
            if quick_filter == "bestseller":
                where_clauses.append("p.sales_count >= 100")
            elif quick_filter == "toprated":
                where_clauses.append("p.rating >= 4.5")
            elif quick_filter == "trends":
                where_clauses.append("p.discount_percent >= 10")
            elif quick_filter == "value":
                where_clauses.append("p.rating >= 4.5 AND pco.price_normal <= 50000")

        # Determinar si hay filtros activos
        has_filters = 1 if (producto_id is not None or categoria or tienda or brand or tipo or aro or price_min is not None or price_max is not None or search or spec or discount_min is not None or internacional is True or quick_filter) else 0

        # Cláusula WHERE final
        where_sql = ""
        if where_clauses:
            where_sql = "WHERE " + " AND ".join(where_clauses)

        # Semilla de rotación automática (cambia cada 15 min o según seed del cliente)
        use_rotation = (sort_by == "relevant" and not search and producto_id is None)
        rot_seed = ((seed if seed is not None else int(time.time() // 900)) & 0x7FFFFFFF) if use_rotation else 0

        # Ordenamiento dinámico (priorizando stock, bicicletas y rotación equitativa entre tiendas)
        order_sql = (
            "ORDER BY stock DESC, CASE WHEN category = 'bicicletas' THEN 0 WHEN category = 'accesorios' THEN 1 ELSE 2 END, brand_match_rank ASC, rn ASC, store_rot_rank ASC"
            if use_rotation
            else "ORDER BY stock DESC, CASE WHEN category = 'bicicletas' THEN 0 WHEN category = 'accesorios' THEN 1 ELSE 2 END, brand_match_rank ASC, rn ASC, store_id ASC"
        )
        if sort_by == "price-asc":
            order_sql = "ORDER BY stock DESC, price_normal ASC"
        elif sort_by == "price-desc":
            order_sql = "ORDER BY stock DESC, price_normal DESC"
        elif sort_by == "discount":
            order_sql = "ORDER BY stock DESC, CASE WHEN price_card IS NOT NULL AND price_card > price_normal THEN (CAST(price_card AS REAL) - price_normal) / price_card ELSE 0 END DESC, price_normal ASC"
        elif sort_by == "stores":
            order_sql = "ORDER BY stock DESC, offer_count DESC, price_normal ASC"
        elif sort_by == "sales":
            order_sql = "ORDER BY sales_count DESC"
        elif sort_by == "rating":
            order_sql = "ORDER BY rating DESC"

        # 1. Query para contar total de resultados
        count_query = f"""
        WITH ProductCheapestOffer AS (
            SELECT 
                sp.product_id,
                sp.store_id,
                sp.price_normal,
                sp.price_card,
                sp.stock,
                ROW_NUMBER() OVER (PARTITION BY sp.product_id ORDER BY COALESCE(sp.stock, 1) DESC, sp.price_normal ASC) as price_rn
            FROM store_products sp
            WHERE sp.price_normal >= 500
        ),
        RankedProducts AS (
            SELECT 
                p.id,
                pco.store_id,
                ROW_NUMBER() OVER (PARTITION BY pco.store_id ORDER BY p.id DESC) as rn
            FROM products p
            JOIN ProductCheapestOffer pco ON p.id = pco.product_id AND pco.price_rn = 1
            JOIN stores s ON pco.store_id = s.id
            {where_sql}
        )
        SELECT COUNT(*) as total FROM RankedProducts
        WHERE ({has_filters} = 1 OR rn <= 5);
        """
        cursor.execute(count_query, where_params)
        total_products = cursor.fetchone()["total"]
        
        total_pages = max(1, (total_products + limit - 1) // limit)
        if page > total_pages:
            page = total_pages
            
        offset = (page - 1) * limit

        # 2. Query principal para obtener productos paginados
        main_query = f"""
        WITH ProductCheapestOffer AS (
            SELECT 
                sp.product_id,
                sp.store_id,
                sp.price_normal,
                sp.price_card,
                sp.stock,
                ROW_NUMBER() OVER (PARTITION BY sp.product_id ORDER BY COALESCE(sp.stock, 1) DESC, sp.price_normal ASC) as price_rn
            FROM store_products sp
            WHERE sp.price_normal >= 500
        ),
        RankedProducts AS (
            SELECT 
                p.id,
                p.brand,
                p.model,
                p.category,
                p.type,
                p.wheel_size,
                p.frame_type,
                p.specs,
                p.canonical_image,
                p.rating,
                p.sales_count,
                p.review_count,
                p.discount_percent,
                p.is_international,
                pco.store_id,
                pco.price_normal,
                pco.price_card,
                COALESCE(pco.stock, 1) as stock,
                CASE
                    WHEN ? != '' AND LOWER(p.brand) LIKE ? THEN 0
                    WHEN ? != '' AND LOWER(p.model) LIKE ? THEN 1
                    ELSE 2
                END as brand_match_rank,
                (SELECT COUNT(*) FROM store_products spc WHERE spc.product_id = p.id) as offer_count,
                ((pco.store_id * 2654435761 + ? * 1013904223) & 2147483647) as store_rot_rank,
                ROW_NUMBER() OVER (
                    PARTITION BY pco.store_id
                    ORDER BY COALESCE(pco.stock, 1) DESC,
                             CASE WHEN ? = 1 THEN ((p.id * 2654435761 + ? * 1013904223) & 2147483647) ELSE -p.id END ASC
                ) as rn
            FROM products p
            JOIN ProductCheapestOffer pco ON p.id = pco.product_id AND pco.price_rn = 1
            JOIN stores s ON pco.store_id = s.id
            {where_sql}
        )
        SELECT id, brand, model, category, type, wheel_size, frame_type, specs, canonical_image, rating, sales_count, review_count, discount_percent, is_international
        FROM RankedProducts
        WHERE ({has_filters} = 1 OR rn <= 5)
        {order_sql}
        LIMIT ? OFFSET ?;
        """
        # Añadir parámetros de ranking de marca/modelo, rotación, filtros, limit y offset
        primary_tok = ""
        if search:
            raw_t = [t.strip().lower() for t in search.split() if t.strip() and t.strip().lower() not in {"bicicleta", "bicicletas", "bici", "bicis", "bike", "bikes", "de", "la", "el"}]
            primary_tok = raw_t[0] if raw_t else search.strip().lower()
        primary_like = f"%{primary_tok}%" if primary_tok else ""
        main_params = [
            primary_tok,
            primary_like,
            primary_tok,
            primary_like,
            rot_seed,
            1 if use_rotation else 0,
            rot_seed,
        ] + list(where_params)
        main_params.extend([limit, offset])
        
        cursor.execute(main_query, main_params)
        products_rows = cursor.fetchall()
        
        if not products_rows:
            return {"productos": [], "total_pages": total_pages, "current_page": page, "total_count": 0}

        # 3. Obtener las ofertas de todas las tiendas para los productos seleccionados en la página
        product_ids = [row["id"] for row in products_rows]
        placeholders = ",".join("?" for _ in product_ids)
        
        offers_query = f"""
        SELECT 
            sp.product_id,
            sp.price_normal,
            sp.price_card,
            sp.url,
            sp.image_url,
            sp.stock,
            sp.last_updated,
            s.name as store_name,
            s.id as store_id
        FROM store_products sp
        JOIN stores s ON sp.store_id = s.id
        WHERE sp.product_id IN ({placeholders}) 
          AND sp.price_normal >= 500
          AND NOT (EXISTS (SELECT 1 FROM products p_sub WHERE p_sub.id = sp.product_id AND p_sub.category = 'bicicletas') AND sp.price_normal < 20000)
        ORDER BY COALESCE(sp.stock, 1) DESC, sp.price_normal ASC;
        """
        cursor.execute(offers_query, product_ids)
        offers_rows = cursor.fetchall()
        
        offers_by_product = defaultdict(list)
        for o in offers_rows:
            store_key = normalize_store_key(o["store_name"])
            offers_by_product[o["product_id"]].append({
                "store": o["store_name"],
                "storeKey": store_key,
                "price": o["price_normal"],
                "oldPrice": o["price_card"],
                "url": o["url"],
                "imageUrl": o["image_url"],
                "stock": 1 if o["stock"] is None else int(o["stock"]),
                "lastUpdated": o["last_updated"],
                "history": []
            })

        # 4. Obtener los historiales de precios para los productos de la página
        history_query = f"""
        SELECT 
            sp.product_id,
            sp.id AS offer_id,
            s.name AS store_name,
            ph.price,
            ph.timestamp
        FROM price_history ph
        JOIN store_products sp ON ph.store_product_id = sp.id
        JOIN stores s ON sp.store_id = s.id
        WHERE sp.product_id IN ({placeholders}) AND COALESCE(sp.stock, 1) = 1
        ORDER BY sp.product_id, sp.id, ph.timestamp ASC;
        """
        cursor.execute(history_query, product_ids)
        history_rows = cursor.fetchall()
        
        history_by_product = defaultdict(list)
        history_by_product_store = defaultdict(lambda: defaultdict(list))
        for h in history_rows:
            history_by_product[h["product_id"]].append(h["price"])
            history_by_product_store[h["product_id"]][h["store_name"]].append({
                "price": h["price"],
                "timestamp": h["timestamp"]
            })

        # 5. Construir la lista final de productos en el formato del frontend
        productos_list = []
        for row in products_rows:
            pid = row["id"]
            p_offers = offers_by_product[pid]
            p_history = history_by_product[pid]

            for offer in p_offers:
                store_history = history_by_product_store[pid].get(offer["store"], [])
                if not store_history and offer["price"]:
                    store_history = [{"price": offer["price"], "timestamp": offer.get("lastUpdated")}]
                offer["history"] = store_history[-8:]
            
            # Solo historial real observado (sin precios inventados)
            if not p_history and p_offers:
                p_history = [p_offers[0]["price"]]
                
            p_history = p_history[-6:]
            
            try:
                full_specs = json.loads(row["specs"]) if row["specs"] else {}
            except Exception:
                full_specs = {}

            product_obj = {
                "id": pid,
                "brand": row["brand"],
                "model": row["model"],
                "category": row["category"],
                "type": row["type"],
                "wheelSize": row["wheel_size"] or "",
                "frameType": row["frame_type"] or "",
                "specs": build_product_summary(row, full_specs),
                "image": row["canonical_image"],
                "history": p_history,
                "fullSpecs": full_specs,
                "offers": p_offers,
                "has_stock": any(o.get("stock", 1) == 1 for o in p_offers),
                "hasStock": any(o.get("stock", 1) == 1 for o in p_offers),
                "isInternational": bool(row["is_international"]),
                "rating": row["rating"] if row["rating"] is not None else 0,
                "sales_count": row["sales_count"] or 0,
                "review_count": row["review_count"] or 0,
                "discount_percent": row["discount_percent"] or 0
            }
            productos_list.append(product_obj)

        # Get brand counts for the active category (only counting products with active in-stock offers)
        brand_counts = {}
        is_intl_val = 1 if internacional is True else 0
        if categoria:
            cursor.execute('''
                SELECT p.brand, COUNT(DISTINCT p.id) as cnt
                FROM products p
                JOIN store_products sp ON sp.product_id = p.id AND COALESCE(sp.stock, 1) = 1
                WHERE p.category = ? AND COALESCE(p.is_international, 0) = ?
                GROUP BY p.brand
            ''', (categoria, is_intl_val))
            for r in cursor.fetchall():
                if r["brand"]:
                    brand_counts[r["brand"]] = r["cnt"]

        # Get subcategory/type counts (only counting products with active in-stock offers)
        type_counts = {}
        if categoria:
            cursor.execute('''
                SELECT p.type, COUNT(DISTINCT p.id) as cnt
                FROM products p
                JOIN store_products sp ON sp.product_id = p.id AND COALESCE(sp.stock, 1) = 1
                WHERE p.category = ? AND COALESCE(p.is_international, 0) = ?
                GROUP BY p.type
            ''', (categoria, is_intl_val))
            for r in cursor.fetchall():
                if r["type"]:
                    type_counts[r["type"]] = r["cnt"]

        return {
            "productos": productos_list,
            "total_pages": total_pages,
            "current_page": page,
            "total_count": total_products,
            "brands": brand_counts,
            "types": type_counts
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error interno del servidor: {str(e)}")
    finally:
        conn.close()

_news_update_lock = threading.Lock()
_news_update_running = False

def _run_news_update_background():
    global _news_update_running
    try:
        from update_news import update_news
        update_news()
    except Exception as e:
        print(f"[News] Background update failed: {e}")
    finally:
        with _news_update_lock:
            _news_update_running = False

def check_and_update_news():
    global _news_update_running
    with _news_update_lock:
        if _news_update_running:
            return
    conn = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='news'")
        table_exists = cursor.fetchone()
        
        should_update = False
        if not table_exists:
            should_update = True
        else:
            cursor.execute("SELECT COUNT(*) FROM news")
            count = cursor.fetchone()[0]
            if count == 0:
                should_update = True
            else:
                cursor.execute("SELECT MAX(last_updated) FROM news")
                last_updated_str = cursor.fetchone()[0]
                if last_updated_str:
                    try:
                        last_updated = datetime.strptime(last_updated_str.split(".")[0], "%Y-%m-%d %H:%M:%S")
                        now = datetime.now(timezone.utc).replace(tzinfo=None)
                        delta = now - last_updated
                        if delta.total_seconds() > 12 * 3600:
                            should_update = True
                    except Exception:
                        should_update = True
                else:
                    should_update = True
        
        if should_update:
            with _news_update_lock:
                if _news_update_running:
                    return
                _news_update_running = True
            print("[News] Triggering automatic background news update...")
            threading.Thread(target=_run_news_update_background, daemon=True).start()
    except Exception as e:
        print(f"[News] Error checking/updating news in background: {e}")
    finally:
        if conn is not None:
            conn.close()

FALLBACK_NEWS = [
    {
        "id": "fallback-ridechile-puro-ultra",
        "title": "RidechileTV con Puro Ultra",
        "category": "Entrevistas",
        "summary": "Conversacion con Puro Ultra sobre comunidad, eventos y cultura outdoor para quienes viven el deporte sobre dos ruedas.",
        "url": "https://www.ridechile.cl/2026/06/ridechiletv-con-puro-ultra/",
        "published_date": "Thu, 04 Jun 2026 13:18:49 +0000",
        "image_url": None
    },
    {
        "id": "fallback-dia-bicicleta",
        "title": "Día Mundial de la Bicicleta",
        "category": "Artículos",
        "summary": "Beneficios de la bicicleta en salud, transporte y medioambiente, junto con antecedentes sobre su historia y rol urbano.",
        "url": "https://www.ridechile.cl/2026/06/dia-mundial-de-la-bicicleta-2/",
        "published_date": "Wed, 03 Jun 2026 16:27:40 +0000",
        "image_url": None
    },
    {
        "id": "fallback-paola-munoz",
        "title": "Chilena Paola Muñoz terminó 4ª en la Armed Forces Cycling Classic 2026",
        "category": "Noticias",
        "summary": "La ciclista chilena logró un destacado resultado internacional compitiendo con Fearless Femmes en Estados Unidos.",
        "url": "https://www.ridechile.cl/2026/06/la-chilena-paola-munoz-fue-4a-a-nivel-general-en-la-armed-forces-cycling-classic-2026/",
        "published_date": "Tue, 02 Jun 2026 19:36:54 +0000",
        "image_url": None
    },
    {
        "id": "fallback-mtb-araxa",
        "title": "Chile dijo presente en la Copa Internacional de MTB de Araxá",
        "category": "MTB",
        "summary": "Resumen de la participación chilena en una nueva fecha internacional de mountain bike realizada en Brasil.",
        "url": "https://www.ridechile.cl/2026/06/chile-dijo-presente-en-la-copa-internacional-de-mtb-de-araxa/",
        "published_date": "Tue, 02 Jun 2026 19:16:41 +0000",
        "image_url": None
    },
    {
        "id": "fallback-cata-vidaurre",
        "title": "Chilena Cata Vidaurre fue 2ª en la Copa de Francia de MTB - XCO 2026",
        "category": "MTB",
        "summary": "Catalina Vidaurre subió al segundo lugar elite femenina en Francia y sumó puntos importantes de cara a sus próximos desafíos.",
        "url": "https://www.ridechile.cl/2026/06/chilena-cata-vidaurre-fue-2a-en-la-copa-de-francia-de-mtb-xco-2026/",
        "published_date": "Tue, 02 Jun 2026 17:44:38 +0000",
        "image_url": None
    },
    {
        "id": "fallback-factor-aluto",
        "title": "Diseñada para rendir al máximo: Conoce la nueva Factor ALUTO",
        "category": "Noticias",
        "summary": "Presentación de la nueva propuesta de Factor para carreras y aventuras largas con foco en rendimiento.",
        "url": "https://www.ridechile.cl/2026/06/disenada-para-rendir-al-maximo-conoce-la-nueva-factor-aluto/",
        "published_date": "Mon, 01 Jun 2026 21:24:25 +0000",
        "image_url": None
    }
]

@app.get("/api/novedades")
def get_novedades():
    # Trigger background check/update
    check_and_update_news()
    
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        # Ensure table exists
        cursor.execute("""
        CREATE TABLE IF NOT EXISTS news (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            category TEXT,
            summary TEXT,
            url TEXT UNIQUE,
            published_date TEXT,
            image_url TEXT,
            last_updated DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        """)
        conn.commit()
        
        cursor.execute("""
            SELECT id, title, category, summary, url, published_date, image_url
            FROM news
            WHERE url IS NOT NULL
              AND url != ''
              AND url NOT LIKE 'https://bicitodo.cl/novedades/%'
            ORDER BY last_updated DESC, id DESC
            LIMIT 30
        """)
        rows = cursor.fetchall()
        news_list = []
        for r in rows:
            news_list.append({
                "id": r["id"],
                "title": r["title"],
                "category": r["category"],
                "summary": r["summary"],
                "url": r["url"],
                "published_date": r["published_date"],
                "image_url": r["image_url"]
            })

        def news_timestamp(article):
            value = article.get("published_date") or ""
            try:
                from email.utils import parsedate_to_datetime
                return parsedate_to_datetime(value).timestamp()
            except Exception:
                try:
                    from datetime import datetime
                    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
                except Exception:
                    return 0

        news_list.sort(key=news_timestamp, reverse=True)
        return news_list or FALLBACK_NEWS
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al obtener novedades: {str(e)}")
    finally:
        conn.close()

class AlertaSchema(BaseModel):
    email_usuario: str
    id_producto: int
    precio_actual: int

def get_product_alert_snapshot(product_id: int):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """
            SELECT
                p.brand,
                p.model,
                p.category,
                p.canonical_image,
                sp.price_normal,
                sp.url,
                sp.image_url,
                s.name AS store_name
            FROM products p
            JOIN store_products sp ON sp.product_id = p.id
            JOIN stores s ON s.id = sp.store_id
            WHERE p.id = ?
            ORDER BY sp.price_normal ASC
            LIMIT 1
            """,
            (product_id,),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return {
            "producto_nombre": f"{row['brand']} {row['model']}".strip(),
            "marca": row["brand"],
            "categoria": row["category"],
            "precio_actual": row["price_normal"],
            "tienda_mejor_precio": row["store_name"],
            "url_producto": row["url"],
            "image_url": row["image_url"] or row["canonical_image"],
        }
    finally:
        conn.close()

_alert_rate_lock = threading.Lock()
_alert_rate_hits = defaultdict(list)
ALERT_RATE_LIMIT = 10
ALERT_RATE_WINDOW_SEC = 600

def _check_alert_rate_limit(client_ip: str):
    now = time.time()
    cutoff = now - ALERT_RATE_WINDOW_SEC
    with _alert_rate_lock:
        recent = [ts for ts in _alert_rate_hits[client_ip] if ts > cutoff]
        if len(recent) >= ALERT_RATE_LIMIT:
            _alert_rate_hits[client_ip] = recent
            raise HTTPException(
                status_code=429,
                detail="Demasiadas solicitudes de alerta. Intenta nuevamente en unos minutos."
            )
        recent.append(now)
        _alert_rate_hits[client_ip] = recent

@app.post("/api/crear-alerta")
def crear_alerta(alerta: AlertaSchema, request: Request):
    client_ip = (request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "unknown"))
    _check_alert_rate_limit(client_ip)
    if not supabase_client:
        raise HTTPException(
            status_code=503, 
            detail="El servicio de alertas en la nube (Supabase) no está configurado."
        )
    email = (alerta.email_usuario or "").strip().lower()
    if "@" not in email or "." not in email:
        raise HTTPException(status_code=400, detail="Correo de usuario invalido.")
    if alerta.id_producto <= 0:
        raise HTTPException(status_code=400, detail="Producto invalido.")
    if alerta.precio_actual <= 0:
        raise HTTPException(status_code=400, detail="Ingresa un precio objetivo valido.")

    try:
        product = get_product_alert_snapshot(alerta.id_producto)
        if not product:
            raise HTTPException(status_code=404, detail="Producto no encontrado.")

        data = {
            "email_usuario": email,
            "id_producto": alerta.id_producto,
            "precio_objetivo": alerta.precio_actual,
            "precio_actual": product["precio_actual"],
            "producto_nombre": product["producto_nombre"],
            "marca": product["marca"],
            "categoria": product["categoria"],
            "tienda_mejor_precio": product["tienda_mejor_precio"],
            "url_producto": product["url_producto"],
            "image_url": product["image_url"],
            "activa": True,
            "notificado": False,
        }
        existing = (
            supabase_client
            .table("alertas")
            .select("id")
            .eq("email_usuario", email)
            .eq("id_producto", alerta.id_producto)
            .limit(1)
            .execute()
        )
        if existing.data:
            response = (
                supabase_client
                .table("alertas")
                .update(data)
                .eq("id", existing.data[0]["id"])
                .execute()
            )
            message = "Alerta actualizada correctamente"
        else:
            response = supabase_client.table("alertas").insert(data).execute()
            message = "Alerta registrada correctamente"
        return {"status": "success", "message": message, "data": response.data}
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=f"Error al registrar alerta en Supabase: {str(e)}")

# Montar los archivos estáticos del servidor (Imágenes locales)
_product_refresh_lock = threading.Lock()
_product_refresh_ts = {}
PRODUCT_REFRESH_COOLDOWN_SEC = 300

@app.get("/api/precios/status")
def get_live_price_status():
    from live_price_rotator import load_status
    conn = get_db_connection()
    try:
        stores = [
            dict(r)
            for r in conn.execute(
                """
                SELECT s.name,
                       COUNT(sp.id) AS total_offers,
                       SUM(CASE WHEN COALESCE(sp.stock, 1) = 1 THEN 1 ELSE 0 END) AS in_stock,
                       MAX(sp.last_updated) AS last_updated
                FROM stores s
                LEFT JOIN store_products sp ON sp.store_id = s.id
                GROUP BY s.id
                ORDER BY total_offers DESC
                """
            ).fetchall()
        ]
        return {
            "rotator_enabled": os.environ.get("ENABLE_LIVE_PRICE_ROTATOR", "1") != "0",
            "last_rotation": load_status(),
            "stores": stores,
        }
    finally:
        conn.close()

@app.post("/api/producto/{product_id}/refresh-price")
def refresh_product_price_live(product_id: int):
    if product_id <= 0:
        raise HTTPException(status_code=400, detail="Producto inválido.")

    now = time.time()
    cached = False
    with _product_refresh_lock:
        last_ts = _product_refresh_ts.get(product_id, 0)
        if now - last_ts < PRODUCT_REFRESH_COOLDOWN_SEC:
            cached = True
        else:
            _product_refresh_ts[product_id] = now

    stats = None
    if not cached:
        try:
            from live_price_rotator import refresh_product_live
            stats = refresh_product_live(product_id)
            if stats is None:
                raise HTTPException(status_code=404, detail="Producto sin ofertas registradas.")
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Error al verificar precio en vivo: {str(e)}")

    conn = get_db_connection()
    try:
        rows = conn.execute(
            """
            SELECT sp.price_normal, sp.price_card, sp.url, sp.image_url, sp.stock, sp.last_updated, s.name AS store_name
            FROM store_products sp
            JOIN stores s ON s.id = sp.store_id
            WHERE sp.product_id = ? AND sp.price_normal >= 500
            ORDER BY COALESCE(sp.stock, 1) DESC, sp.price_normal ASC
            """,
            (product_id,),
        ).fetchall()
        offers = [
            {
                "store": o["store_name"],
                "storeKey": normalize_store_key(o["store_name"]),
                "price": o["price_normal"],
                "oldPrice": o["price_card"],
                "url": o["url"],
                "imageUrl": o["image_url"],
                "stock": 1 if o["stock"] is None else int(o["stock"]),
                "lastUpdated": o["last_updated"],
            }
            for o in rows
        ]
        return {"status": "ok", "cached": cached, "stats": stats, "offers": offers}
    finally:
        conn.close()

_bg_rotator_started = False
_bg_rotator_lock = threading.Lock()

def _background_price_rotator_loop():
    interval = int(os.environ.get("LIVE_PRICE_ROTATION_INTERVAL_SEC", "900"))
    html_batch = int(os.environ.get("LIVE_PRICE_HTML_BATCH", "25"))
    shopify_every = int(os.environ.get("LIVE_PRICE_SHOPIFY_EVERY_CYCLES", "4"))
    cycle = 0
    # Esperar 30s tras el arranque para no retrasar el inicio del servidor
    time.sleep(30)
    while True:
        cycle += 1
        do_shopify = (cycle == 1) or (cycle % max(1, shopify_every) == 0)
        try:
            from live_price_rotator import run_rotation_cycle
            run_rotation_cycle(include_shopify=do_shopify, html_batch_size=html_batch, workers=4)
        except Exception as exc:
            print(f"[LivePriceRotator] Error en ciclo #{cycle}: {exc}")
        time.sleep(max(120, interval))

@app.on_event("startup")
def start_background_price_rotator():
    global _bg_rotator_started
    if os.environ.get("ENABLE_LIVE_PRICE_ROTATOR", "1") == "0":
        return
    with _bg_rotator_lock:
        if _bg_rotator_started:
            return
        _bg_rotator_started = True
    threading.Thread(target=_background_price_rotator_loop, daemon=True, name="LivePriceRotator").start()

static_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
os.makedirs(os.path.join(static_dir, "images"), exist_ok=True)
app.mount("/static", StaticFiles(directory=static_dir), name="static")

# Montar los archivos estáticos del Frontend
frontend_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fronted")
if os.path.exists(frontend_dir):
    app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")

if __name__ == "__main__":
    import uvicorn
    # Iniciar servidor local de prueba en el puerto 8000
    uvicorn.run("api:app", host="127.0.0.1", port=8000, reload=True)
