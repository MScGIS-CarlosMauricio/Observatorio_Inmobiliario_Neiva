from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

import recolectar
from datos import feature, normalize, number, point, public_url

LOG = logging.getLogger("oicne.automatico")
URL = "https://bndaiqiozjvaqbjrypfi.supabase.co"
PUBLIC_KEY = "sb_publishable_mhO1xuZgUBS7JrRqWZDf2A_OegNjb7m"
LOCATION_CACHE = Path(__file__).with_name("ubicaciones_referencia.json")


def validate_write_key(key: str) -> None:
    if key.startswith("sb_publishable_") or not key:
        raise ValueError("La clave debe ser Secret key o JWT service_role, no publishable.")
    if not key.startswith("eyJ"):
        if not key.startswith("sb_secret_"):
            raise ValueError("Formato de clave Supabase no reconocido.")
        return
    try:
        payload = key.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
    except (IndexError, UnicodeDecodeError, ValueError) as error:
        raise ValueError("La clave JWT de Supabase no es válida.") from error
    role = claims.get("role")
    reference = claims.get("ref")
    if role != "service_role":
        raise ValueError(f"La clave JWT tiene rol {role!r}; se requiere service_role.")
    if reference and reference != "bndaiqiozjvaqbjrypfi":
        raise ValueError("La clave JWT pertenece a otro proyecto Supabase.")


def public_capture(record: dict, checked_at: datetime) -> dict:
    url = public_url(record.get("source_url"))
    if not url or normalize(record.get("municipality")) != "NEIVA":
        raise ValueError("Captura sin URL pública o fuera de Neiva.")
    date = datetime.fromisoformat(record["retrieved_at"])
    if date.tzinfo is None or date > checked_at + timedelta(minutes=5):
        raise ValueError("Fecha de captura inválida.")
    properties = {
        "id": hashlib.sha256(url.encode()).hexdigest(), "layer": "capturas",
        "origin": "Web Scraping (Capturas web)", "municipality": "Neiva",
        "source_url": url, "retrieved_at": date.astimezone(timezone.utc).isoformat(),
        "location_status": record.get("location_status"),
    }
    for key in ("source", "currency", "price_basis", "neighborhood"):
        properties[key] = record.get(key)
    operation = normalize(record.get("offer_type"))
    properties["offer_type"] = operation if operation in {"VENTA", "ARRIENDO"} else "SIN_CLASIFICAR"
    properties["property_type"] = normalize(record.get("property_type")) or "OTRO"
    for key in ("price", "area_m2", "bedrooms", "bathrooms"):
        properties[key] = number(record.get(key))
    return feature(properties, point(record.get("geometry")))


def location_references() -> dict:
    if not LOCATION_CACHE.is_file():
        return {}
    data = json.loads(LOCATION_CACHE.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("La caché de ubicaciones no es válida.")
    return data


def geocode(record: dict) -> tuple[dict | None, str | None]:
    neighborhood = str(record.get("neighborhood") or "").strip()
    if neighborhood.upper() not in {"", "NA", "NN", "NEIVA"}:
        query = f"{neighborhood}, Neiva, Huila, Colombia"
    else:
        path = re.sub(r"[-_/]+", " ", urlsplit(record.get("source_url", "")).path).strip()
        query = f"{path}, Neiva, Huila, Colombia"
    request = Request(
        "https://geocode.arcgis.com/arcgis/rest/services/World/GeocodeServer/"
        "findAddressCandidates?" + urlencode({
            "SingleLine": query, "f": "json",
            "outFields": "Match_addr,Addr_type,score", "maxLocations": "3",
        }),
        headers={"User-Agent": "OICNE-Neiva/1.0"},
    )
    try:
        with urlopen(request, timeout=30) as response:
            candidates = json.load(response).get("candidates", [])
    except (HTTPError, URLError, TimeoutError):
        return None, None
    valid = []
    for candidate in candidates:
        location = candidate.get("location") or {}
        if candidate.get("score", 0) < 80 or "x" not in location or "y" not in location:
            continue
        lon, lat = location["x"], location["y"]
        if 1.5 <= lat <= 3.5 and -76.5 <= lon <= -74:
            valid.append(candidate)
    if not valid:
        return None, None
    result = valid[0]
    address = result.get("address") or result.get("attributes", {}).get("Match_addr") or query
    return (
        {"type": "Point", "coordinates": [result["location"]["x"], result["location"]["y"]]},
        f"Aproximación geocodificada: {address}; verificar en la fuente",
    )


def enrich_locations(records: list[dict]) -> list[dict]:
    references = location_references()
    current = rpc("oicne_dataset", {"dataset": "ofertas"}, PUBLIC_KEY)
    published = [row for row in current["features"] if row["properties"]["layer"] == "capturas"]
    url_geometries = {
        row["properties"]["source_url"]: row.get("geometry")
        for row in published if row.get("geometry")
    }
    neighborhood_geometries: dict[str, list[dict]] = {}
    for row in published:
        neighborhood = normalize(row["properties"].get("neighborhood"))
        if neighborhood and row.get("geometry"):
            neighborhood_geometries.setdefault(neighborhood, []).append(row["geometry"])
    result = []
    for record in records:
        url = public_url(record.get("source_url"))
        reference = references.get(url, {})
        geometry = point(record.get("geometry")) or url_geometries.get(url) or point(reference.get("geometry"))
        status = record.get("location_status")
        if geometry:
            status = status or reference.get("status") or (
                "Ubicación conservada de una captura anterior; verificar vigencia en la fuente"
            )
        neighborhood = normalize(record.get("neighborhood"))
        if not geometry and neighborhood in neighborhood_geometries:
            geometry = point(neighborhood_geometries[neighborhood][0])
            status = "Aproximación por barrio de una captura anterior; verificar en la fuente"
        if not geometry:
            geometry, status = geocode(record)
            time.sleep(0.25)
        result.append(dict(record, geometry=geometry, location_status=status))
    return result


def rpc(name: str, payload: dict, key: str) -> dict:
    headers = {"apikey": key, "Content-Type": "application/json"}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    request = Request(
        f"{URL}/rest/v1/rpc/{name}",
        data=json.dumps(payload, allow_nan=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=90) as response:
            return json.load(response)
    except HTTPError as exc:
        # Do not log request headers, credentials, or full captured payloads.
        raise RuntimeError(f"Supabase rechazó {name}: HTTP {exc.code}.") from None
    except URLError:
        raise RuntimeError(f"No se pudo conectar con Supabase para {name}.") from None


def main() -> int:
    key = os.environ.get("OICNE_SUPABASE_WRITE_KEY", "")
    if not key:
        raise ValueError("Falta el secreto OICNE_SUPABASE_WRITE_KEY en GitHub Actions.")
    if os.environ.get("OICNE_AUTOMATION_APPROVED") != "true":
        raise ValueError("La autorización de consulta automática no está confirmada.")
    validate_write_key(key)
    sources = recolectar.read_config()
    if len(sources) != 16:
        raise ValueError("Se requiere el catálogo de 16 fuentes.")
    with tempfile.TemporaryDirectory() as folder:
        report = recolectar.run("actualizar", sources, Path(folder), limit=2)
        path = Path(folder) / "capturas.geojson"
        records = json.loads(path.read_text(encoding="utf-8"))["features"] if path.is_file() else []
        now = datetime.now(timezone.utc)
        located = enrich_locations([
            dict(row["properties"], geometry=row["geometry"]) for row in records
        ])
        captures = [public_capture(row, now) for row in located]
    states = [{
        key: status[key] for key in ("id", "name", "state", "count", "checked_at", "message")
    } for status in report["sources"]]
    result = rpc("oicne_actualizar_web", {"capturas": captures, "estados": states}, key)
    if not isinstance(result.get("web_publicadas"), int):
        raise ValueError("Respuesta de actualización Supabase inválida.")
    LOG.info("Web publicadas: %s. Históricos, puntos de interés y manzanas no modificados.",
             result["web_publicadas"])
    current = rpc("oicne_dataset", {"dataset": "ofertas"}, PUBLIC_KEY)
    actual = [row for row in current["features"] if row["properties"]["layer"] == "capturas"]
    if len(actual) != result["web_publicadas"]:
        raise ValueError("El conteo publicado no coincide con la verificación.")
    failures = sum(state["state"] != "capturado" for state in states)
    if failures:
        LOG.warning("%s fuentes sin captura exitosa. Estados publicados; caducidad aplicada solo a Web Scraping.", failures)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError) as error:
        LOG.error("%s", error)
        raise SystemExit(2)
