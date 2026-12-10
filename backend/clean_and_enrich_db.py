"""
clean_and_enrich_db.py
Limpieza factual, enriquecimiento de specs desde atributos existentes y
consolidación conservadora de productos duplicados entre tiendas para BiciTodo.
"""
import json
import os
import re
import sqlite3
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "database", "bicitodo.db")
sys.path.insert(0, BASE_DIR)

from services.matcher import ProductMatcher


DRIVETRAIN_PATTERNS = [
    (r"\bdura[\s\-]?ace\b", "Shimano Dura-Ace"),
    (r"\bultegra\b", "Shimano Ultegra"),
    (r"\b105\s*di2\b|\br7170\b", "Shimano 105 Di2"),
    (r"\bshimano\s*105\b|\b105\b", "Shimano 105"),
    (r"\btiagra\b", "Shimano Tiagra"),
    (r"\bsora\b", "Shimano Sora"),
    (r"\bclaris\b", "Shimano Claris"),
    (r"\bgrx\b", "Shimano GRX"),
    (r"\bxtr\b", "Shimano XTR"),
    (r"\bdeore\s*xt\b|\bshimano\s*xt\b", "Shimano Deore XT"),
    (r"\bslx\b", "Shimano SLX"),
    (r"\bdeore\b", "Shimano Deore"),
    (r"\bcues\b", "Shimano CUES"),
    (r"\balivio\b", "Shimano Alivio"),
    (r"\bacera\b", "Shimano Acera"),
    (r"\baltus\b", "Shimano Altus"),
    (r"\btourney\b", "Shimano Tourney"),
    (r"\bsram\s*red\b", "SRAM Red"),
    (r"\bsram\s*force\b", "SRAM Force"),
    (r"\bsram\s*rival\b", "SRAM Rival"),
    (r"\bsram\s*apex\b", "SRAM Apex"),
    (r"\bxx1\b|\bxx\s*sl\b", "SRAM XX1 Eagle"),
    (r"\bx01\b|\bx0\s*eagle\b", "SRAM X01 Eagle"),
    (r"\bgx\s*eagle\b|\bsram\s*gx\b|\bgx\s*axs\b", "SRAM GX Eagle"),
    (r"\bnx\s*eagle\b|\bsram\s*nx\b", "SRAM NX Eagle"),
    (r"\bsx\s*eagle\b|\bsram\s*sx\b", "SRAM SX Eagle"),
    (r"\bmicroshift\s*sword\b", "MicroSHIFT Sword"),
    (r"\bmicroshift\s*advent\b", "MicroSHIFT Advent"),
    (r"\bmicroshift\s*acolyte\b", "MicroSHIFT Acolyte"),
    (r"\bmicroshift\b", "MicroSHIFT"),
    (r"\bl[\-\s]?twoo\b", "L-TWOO"),
    (r"\bsensah\b", "Sensah"),
    (r"\bcampagnolo\b", "Campagnolo"),
]


def extract_factual_specs(row):
    """Extrae únicamente especificaciones explícitas presentes en el registro."""
    specs = {}
    model = row["model"] or ""
    model_l = model.lower()
    category = row["category"] or ""
    ptype = row["type"] or ""
    wheel = row["wheel_size"] or ""
    frame = row["frame_type"] or ""

    if ptype:
        specs["Disciplina"] = ptype.upper() if ptype == "mtb" else ptype.capitalize()

    if wheel and category == "bicicletas":
        specs["Aro"] = wheel if str(wheel).lower().startswith("aro") else f"Aro {wheel}"

    # Material de cuadro factual
    if re.search(r"\b(carbono?|cf\b|slr\b|lab71)\b", model_l):
        specs["Cuadro"] = "Fibra de Carbono"
    elif re.search(r"\b(chromoly|cromoly|4130|crmo)\b", model_l):
        specs["Cuadro"] = "Acero Chromoly"
    elif re.search(r"\b(acero|hi[\-\s]?ten)\b", model_l):
        specs["Cuadro"] = "Acero"
    elif frame:
        specs["Cuadro"] = frame

    # Transmisión / grupo
    drivetrain = None
    for pat, label in DRIVETRAIN_PATTERNS:
        if re.search(pat, model_l):
            drivetrain = label
            break

    speed_match = re.search(r"\b([123]x\d{1,2})\s*v?\b|\b(\d{1,2})\s*(?:v\b|vel\b|velocidades|s\b)", model_l)
    speeds = None
    if speed_match:
        speeds = speed_match.group(1) or f"{speed_match.group(2)}V"

    if drivetrain and speeds:
        specs["Transmisión"] = f"{drivetrain} ({speeds.upper()})"
    elif drivetrain:
        specs["Transmisión"] = drivetrain
    elif speeds and category == "bicicletas":
        specs["Transmisión"] = speeds.upper()

    # Electrónico
    if re.search(r"\b(di2|axs|etap)\b", model_l):
        specs["Cambio"] = "Electrónico"

    # Frenos explícitos
    if re.search(r"hidr[aá]ulic|hydraulic|\bmt200\b", model_l):
        specs["Frenos"] = "Disco Hidráulico"
    elif re.search(r"disco\s*mec[aá]nic", model_l):
        specs["Frenos"] = "Disco Mecánico"
    elif re.search(r"\bv[\-\s]?brake\b", model_l):
        specs["Frenos"] = "V-Brake"
    elif re.search(r"\bdisc\b|\bdisco\b", model_l):
        specs["Frenos"] = "Freno de Disco"

    # Suspensión explícita
    if re.search(r"doble\s*suspensi[oó]n|suspensi[oó]n\s*total|full\s*suspension", model_l):
        specs["Suspensión"] = "Doble Suspensión"
    elif re.search(r"\brockshox\b|\bfox\b|\bsuntour\b|\bmanitou\b", model_l):
        m = re.search(r"\b(rockshox|fox|suntour|manitou)\b", model_l)
        specs["Horquilla"] = m.group(1).title()

    return specs


def main():
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    # 1. Eliminar productos huérfanos sin ofertas
    c.execute(
        "DELETE FROM products WHERE NOT EXISTS (SELECT 1 FROM store_products sp WHERE sp.product_id = products.id)"
    )
    orphans_deleted = c.rowcount

    # 2. Corregir categorizaciones evidentes
    # 2a. Bicicletas completas mal puestas en 'accesorios'
    c.execute(
        """
        UPDATE products
        SET category = 'bicicletas'
        WHERE category = 'accesorios'
          AND UPPER(model) LIKE 'BICICLETA %'
          AND EXISTS (
              SELECT 1 FROM store_products sp
              WHERE sp.product_id = products.id AND sp.price_normal >= 150000
          )
        """
    )
    fixed_bike_cat = c.rowcount

    # 2b. Gravel clasificada como ruta
    c.execute(
        """
        UPDATE products
        SET type = 'gravel'
        WHERE category = 'bicicletas'
          AND (type IS NULL OR type = 'ruta' OR type = 'mtb')
          AND (LOWER(model) LIKE '%gravel%' OR LOWER(model) LIKE '%grvl%')
        """
    )
    fixed_gravel = c.rowcount

    # 2c. Plegables clasificadas como mtb
    c.execute(
        """
        UPDATE products
        SET type = 'urbana'
        WHERE category = 'bicicletas'
          AND type = 'mtb'
          AND (LOWER(model) LIKE '%plegable%' OR LOWER(model) LIKE '%fold %')
        """
    )
    fixed_folding = c.rowcount

    # 3. Enriquecer specs vacías con extracción 100% factual
    rows = c.execute(
        "SELECT id, brand, model, category, type, wheel_size, frame_type, specs FROM products"
    ).fetchall()
    specs_updated = 0
    frame_fixed = 0
    for r in rows:
        existing = {}
        if r["specs"]:
            try:
                existing = json.loads(r["specs"]) or {}
            except Exception:
                existing = {}

        extracted = extract_factual_specs(r)
        # Actualizar frame_type si detectamos Carbono en el modelo pero decía Aluminio
        if extracted.get("Cuadro") == "Fibra de Carbono" and (r["frame_type"] or "").lower() != "carbono":
            c.execute("UPDATE products SET frame_type = 'Carbono' WHERE id = ?", (r["id"],))
            frame_fixed += 1

        if not existing and extracted:
            c.execute(
                "UPDATE products SET specs = ? WHERE id = ?",
                (json.dumps(extracted, ensure_ascii=False), r["id"]),
            )
            specs_updated += 1

    # 4. Consolidación conservadora de bicicletas duplicadas entre distintas tiendas
    matcher = ProductMatcher()
    bike_rows = c.execute(
        """
        SELECT p.id, p.brand, p.model, p.wheel_size, p.canonical_image,
               MIN(sp.price_normal) AS min_price,
               GROUP_CONCAT(DISTINCT sp.store_id) AS store_ids
        FROM products p
        JOIN store_products sp ON sp.product_id = p.id
        WHERE p.category = 'bicicletas'
          AND COALESCE(p.is_international, 0) = 0
        GROUP BY p.id
        ORDER BY p.id ASC
        """
    ).fetchall()

    groups = {}
    for r in bike_rows:
        brand = (r["brand"] or "").strip().lower()
        if not brand or brand in ("unknown", "generico", "genérico"):
            continue
        canon = matcher.get_canonical_name(r["brand"], r["model"])
        # Remover prefijo duplicado de marca si aparece 2 veces
        tokens = canon.split()
        dedup_tokens = []
        for t in tokens:
            if not dedup_tokens or dedup_tokens[-1] != t:
                dedup_tokens.append(t)
        canon_key = (" ".join(dedup_tokens), (r["wheel_size"] or "").lower())
        if len(canon_key[0]) < 6:
            continue
        groups.setdefault(canon_key, []).append(dict(r))

    merged_products = 0
    for key, items in groups.items():
        if len(items) < 2:
            continue
        # Verificar que haya tiendas distintas y relación de precios razonable (<= 2.5x)
        prices = [i["min_price"] for i in items if i["min_price"]]
        if not prices or max(prices) / min(prices) > 2.5:
            continue

        # Mantener el primer producto (preferiblemente con imagen /static/) como maestro
        items.sort(key=lambda x: (0 if (x["canonical_image"] or "").startswith("/static/") else 1, x["id"]))
        master = items[0]
        master_stores = set(str(master["store_ids"]).split(","))

        for dup in items[1:]:
            dup_stores = set(str(dup["store_ids"]).split(","))
            # Solo fusionar si no comparten exactamente la misma tienda con SKU conflictivo
            if dup_stores.issubset(master_stores):
                continue
            # Mover store_products del duplicado al maestro
            c.execute(
                "UPDATE OR IGNORE store_products SET product_id = ? WHERE product_id = ?",
                (master["id"], dup["id"]),
            )
            # Eliminar producto duplicado si ya no le quedan ofertas
            rem = c.execute(
                "SELECT COUNT(*) FROM store_products WHERE product_id = ?", (dup["id"],)
            ).fetchone()[0]
            if rem == 0:
                c.execute("DELETE FROM products WHERE id = ?", (dup["id"],))
                merged_products += 1
                master_stores.update(dup_stores)

    conn.commit()
    conn.execute("VACUUM")
    conn.close()

    print(f"Orphan products deleted: {orphans_deleted}")
    print(f"Miscategorized bikes fixed (accesorios->bicicletas): {fixed_bike_cat}")
    print(f"Gravel type fixed: {fixed_gravel}")
    print(f"Folding bike type fixed: {fixed_folding}")
    print(f"Carbon frame_type fixed: {frame_fixed}")
    print(f"Products enriched with factual specs: {specs_updated}")
    print(f"Duplicate multi-store bikes merged: {merged_products}")


if __name__ == "__main__":
    main()
