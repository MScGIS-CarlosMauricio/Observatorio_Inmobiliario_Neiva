from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import recolectar
from datos import feature, normalize, number, point, public_url

LOG = logging.getLogger("oicne.automatico")
URL = "https://bndaiqiozjvaqbjrypfi.supabase.co"
PUBLIC_KEY = "sb_publishable_mhO1xuZgUBS7JrRqWZDf2A_OegNjb7m"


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
    }
    for key in ("source", "currency", "price_basis", "neighborhood"):
        properties[key] = record.get(key)
    operation = normalize(record.get("offer_type"))
    properties["offer_type"] = operation if operation in {"VENTA", "ARRIENDO"} else "SIN_CLASIFICAR"
    properties["property_type"] = normalize(record.get("property_type")) or "OTRO"
    for key in ("price", "area_m2", "bedrooms", "bathrooms"):
        properties[key] = number(record.get(key))
    return feature(properties, point(record.get("geometry")))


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
        captures = [public_capture(dict(row["properties"], geometry=row["geometry"]), now) for row in records]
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
