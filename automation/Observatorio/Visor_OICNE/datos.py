from __future__ import annotations

import hashlib
import json
import math
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
GIS = PROJECT / "01_Capas_GIS"
OUTPUT = ROOT / "salida"
LAYERS = {
    "historicas": "Ofertas históricas",
    "interes": "Puntos de interés inmobiliario",
    "capturas": "Web Scraping (Capturas web)",
}
PUBLIC_FIELDS = (
    "id", "layer", "origin", "offer_type", "property_type", "price", "currency",
    "area_m2", "bedrooms", "bathrooms", "neighborhood", "municipality",
    "source", "source_url", "retrieved_at", "location_status", "price_basis",
)


def normalize(value: object) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(c for c in text if not unicodedata.combining(c)).upper().strip()


def text(value: object) -> str | None:
    cleaned = " ".join(str(value or "").split())
    return None if normalize(cleaned) in {"", "X", "NULL", "NONE"} else cleaned


def number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(str(value).replace(",", "."))
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def public_url(value: object) -> str | None:
    try:
        parsed = urlsplit(str(value or ""))
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return None
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    except ValueError:
        return None


def point(geometry: dict | None) -> dict | None:
    if not geometry or geometry.get("type") != "Point":
        return None
    coords = geometry.get("coordinates")
    if not isinstance(coords, list) or len(coords) < 2:
        return None
    lon, lat = coords[:2]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
           for v in (lon, lat)):
        return None
    if not (-180 <= lon <= 180 and -90 <= lat <= 90) or (lon == 0 and lat == 0):
        return None
    return {"type": "Point", "coordinates": [lon, lat]}


def feature(properties: dict, geometry: dict | None) -> dict:
    clean = {key: properties.get(key) for key in PUBLIC_FIELDS}
    geom = point(geometry)
    clean["location_status"] = properties.get("location_status") or (
        "Ubicación de la fuente; precisión no certificada" if geom else "Sin coordenadas verificadas"
    )
    return {"type": "Feature", "geometry": geom, "properties": clean}


def read_features(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
        raise ValueError(f"{path.name} no es una colección GeoJSON válida.")
    return data["features"]


def business(value: object) -> tuple[str, str]:
    normalized = normalize(value)
    operation = "ARRIENDO" if "ARRIENDO" in normalized else (
        "VENTA" if "VENTA" in normalized else "SIN_CLASIFICAR"
    )
    kind = normalized.split(" - ", 1)[-1] if " - " in normalized else "OTRO"
    return operation, kind


def load_offers(project: Path = PROJECT, output: Path = OUTPUT) -> tuple[dict, list[str]]:
    features: list[dict] = []
    warnings = [
        "Los registros QGIS son históricos, no ofertas activas verificadas.",
        "La capa anterior Ofertas_WebScraping (14 puntos) no se incluye: carece de URL y fecha de captura.",
        "No se asignan comunas, corregimientos ni coordenadas por suposición. Rivera está fuera del municipio de Neiva.",
    ]
    for layer, filename in (
        ("historicas", "Ofertas_Inmobiliarias.geojson"),
        ("interes", "Puntos_de_Interes_Inmobiliario.geojson"),
    ):
        path = project / "01_Capas_GIS" / filename
        for index, row in enumerate(read_features(path)):
            p = row["properties"]
            operation = normalize(p.get("tipo_ofert"))
            if layer == "historicas" and operation not in {"VENTA", "ARRIENDO"}:
                continue
            features.append(feature({
                "id": f"{layer}-{p.get('fid', index)}", "layer": layer,
                "origin": "Histórico QGIS, sin fecha de captura",
                "offer_type": operation if operation in {"VENTA", "ARRIENDO"} else "SIN_CLASIFICAR",
                "property_type": normalize(p.get("tipo_inmue") or p.get("tipo_inm_1")) or "OTRO",
                "price": None, "currency": None,
                "area_m2": number(p.get("area") or p.get("area_1")),
                "bedrooms": number(p.get("habitacion") or p.get("n_habitaci")),
                "bathrooms": number(p.get("banos") or p.get("n_banos")),
                "neighborhood": text(p.get("barrio")), "municipality": "Neiva",
                "source": "QGIS - " + LAYERS[layer],
            }, row.get("geometry")))

    # Keep the latest capture per portal URL, never sum repeated snapshots.
    captures: dict[str, dict] = {}
    folder = project / "04 Proyecto_SIG" / "A_Publicar" / "Geojson" / "Scraping"
    paths = sorted(folder.glob("ofertas_metrocuadrado_neiva_*.geojson"))
    if (output / "capturas.geojson").is_file():
        paths.append(output / "capturas.geojson")
    for path in paths:
        for row in read_features(path):
            p = row["properties"]
            url = public_url(p.get("source_url") or p.get("url_fuente"))
            date = text(p.get("retrieved_at") or p.get("fecha_captura"))
            if not url or not date:
                raise ValueError(f"Captura sin URL o fecha en {path.name}.")
            if p.get("municipality") and normalize(p["municipality"]) != "NEIVA":
                continue
            operation, kind = business(p.get("tipo_oferta"))
            identifier = hashlib.sha256(url.encode()).hexdigest()
            item = feature({
                "id": identifier, "layer": "capturas",
                "origin": "Captura web histórica" if path.parent == folder else "Captura web",
                "offer_type": p.get("offer_type") or operation,
                "property_type": p.get("property_type") or kind,
                "price": number(p.get("price", p.get("valor"))),
                "currency": p.get("currency") or ("COP" if path.parent == folder else None),
                "price_basis": p.get("price_basis") or "PUBLICADO",
                "area_m2": number(p.get("area_m2")),
                "bedrooms": number(p.get("bedrooms", p.get("habitaciones"))),
                "bathrooms": number(p.get("bathrooms", p.get("banos"))),
                "neighborhood": text(p.get("neighborhood") or p.get("barrio")),
                "municipality": "Neiva",
                "source": text(p.get("source") or p.get("fuente_scraping")) or urlsplit(url).hostname,
                "source_url": url, "retrieved_at": date,
            }, row.get("geometry"))
            previous = captures.get(url)
            if previous is None or date >= previous["properties"]["retrieved_at"]:
                captures[url] = item
    features.extend(captures.values())
    return {"type": "FeatureCollection", "features": features}, warnings


def filter_features(features: list[dict], params: dict[str, str]) -> list[dict]:
    allowed = {"q", "layer", "offer_type", "property_type", "source", "min_price", "max_price", "location"}
    if set(params) - allowed:
        raise ValueError("Filtro desconocido.")
    bounds = {}
    for key in ("min_price", "max_price"):
        if params.get(key):
            value = number(params[key])
            if value is None:
                raise ValueError("El precio debe ser un número finito no negativo.")
            bounds[key] = value
    if bounds.get("min_price", 0) > bounds.get("max_price", math.inf):
        raise ValueError("El precio mínimo no puede superar el máximo.")
    if params.get("location", "") not in {"", "mapped", "unmapped"}:
        raise ValueError("Filtro de ubicación inválido.")
    query = normalize(params.get("q"))
    result = []
    for row in features:
        p = row["properties"]
        if any(params.get(key) and params[key] != p[key]
               for key in ("layer", "offer_type", "property_type", "source")):
            continue
        if query and query not in normalize(" ".join(str(p.get(k) or "") for k in
                                                    ("id", "neighborhood", "property_type", "source"))):
            continue
        if params.get("location") == "mapped" and row["geometry"] is None:
            continue
        if params.get("location") == "unmapped" and row["geometry"] is not None:
            continue
        price = p["price"] if p["currency"] == "COP" else None
        if bounds and (price is None or price < bounds.get("min_price", 0)
                       or price > bounds.get("max_price", math.inf)):
            continue
        result.append(row)
    return result


def summaries(features: list[dict]) -> dict:
    prices = sorted(p["price"] for row in features if (p := row["properties"])["currency"] == "COP"
                    and p["price"] is not None and p["price"] > 0)
    median = None
    if prices:
        middle = len(prices) // 2
        median = prices[middle] if len(prices) % 2 else (prices[middle - 1] + prices[middle]) / 2
    return {
        "total": len(features), "mapped": sum(row["geometry"] is not None for row in features),
        "priced_cop": len(prices), "median_cop": median,
        "median_note": "No comparar venta con arriendo: seleccione una operación.",
    }
