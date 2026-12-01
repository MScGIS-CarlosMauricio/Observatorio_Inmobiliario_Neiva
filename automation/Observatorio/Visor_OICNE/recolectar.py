from __future__ import annotations

import argparse
import hashlib
import html.parser
import json
import logging
import re
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from datos import OUTPUT, PROJECT, ROOT, normalize, number, point, public_url

sys.path.insert(0, str(PROJECT.parent / "Scraper_Publico"))
sys.path.insert(0, str(PROJECT))
from scraper_oicne import (  # noqa: E402
    JsonLdParser, PublicCollector, ScrapeError, Source, to_listings,
)
from scraper_oicne_qgis import extraer_resultados, normalizar_anuncio  # noqa: E402

LOG = logging.getLogger("oicne")
CONFIG = ROOT / "fuentes.json"
LIMIT = 20
ADAPTERS = {"jsonld", "metrocuadrado", "santamaria", "conconcreto"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


def read_config(path: Path = CONFIG) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    sources = data.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("El catálogo debe contener una lista de fuentes.")
    ids = set()
    for source in sources:
        for key in ("enabled", "terms_reviewed", "public_access"):
            if not isinstance(source.get(key), bool):
                raise ValueError(f"{key} debe ser booleano.")
        if not source.get("id") or source["id"] in ids:
            raise ValueError("Cada fuente debe tener un id único.")
        ids.add(source["id"])
        if source.get("adapter") not in ADAPTERS:
            raise ValueError(f"Adaptador desconocido: {source.get('adapter')}.")
        domain = source.get("domain", "")
        urls = source.get("seed_urls")
        if not domain or "/" in domain or ":" in domain or not isinstance(urls, list) or not urls:
            raise ValueError("Dominio o páginas de consulta inválidos.")
        for url in urls:
            parsed = urlsplit(url)
            if not public_url(url) or parsed.hostname != domain:
                raise ValueError("Cada URL debe ser HTTPS y pertenecer al dominio declarado.")
    return sources


def collector_for(source: dict) -> PublicCollector:
    return PublicCollector(Source(
        name=source["name"], domain=source["domain"], enabled=source["enabled"],
        terms_reviewed=source["terms_reviewed"], public_access=source["public_access"],
        seed_urls=tuple(source["seed_urls"]), sitemap_urls=(),
    ))


class CardsParser(html.parser.HTMLParser):
    """Read the public property-link cards, not contact or free-description fields."""

    def __init__(self, url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.url = url
        self.link: str | None = None
        self.parts: list[str] = []
        self.cards: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            href = dict(attrs).get("href") or ""
            candidate = urljoin(self.url, href)
            parsed = urlsplit(candidate)
            if parsed.hostname == urlsplit(self.url).hostname and re.match(r"^/(venta|arriendo)/[^/]+", parsed.path):
                self.link = candidate
                self.parts = []

    def handle_data(self, data: str) -> None:
        if self.link:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.link:
            self.cards.append((self.link, " ".join(" ".join(self.parts).split())))
            self.link = None
            self.parts = []


class VisibleTextParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self.hidden += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def conconcreto_records(page: str, url: str, source: dict) -> list[dict]:
    parser = VisibleTextParser()
    parser.feed(page)
    content = " ".join(" ".join(parser.parts).split())
    match = re.search(
        r"Ciudad\s+Neiva[-\s]*Hu[íi]la\s*-?\s*Precio desde\s*\$\s*([\d.]+)"
        r"\s+Apartamentos\s+\d+\s+Pisos\s+\d+\s+[ÁA]rea desde\s+([\d.,]+)",
        content, re.IGNORECASE,
    )
    if not match:
        raise ScrapeError("No se reconocieron municipio Neiva, precio y área desde en la ficha del proyecto.")
    return [{
        "source_url": public_url(url), "source": source["name"], "municipality": "Neiva",
        "offer_type": "VENTA", "property_type": "APARTAMENTO",
        "price": number(match[1].replace(".", "")), "currency": "COP",
        "price_basis": "DESDE", "area_m2": number(match[2]),
        "bedrooms": None, "bathrooms": None, "neighborhood": None,
        "retrieved_at": now(), "geometry": None,
    }]


def santamaria_records(page: str, url: str, source: dict) -> list[dict]:
    parser = CardsParser(url)
    parser.feed(page)
    records = []
    for link, content in parser.cards:
        # Municipality must occur in the card's location, not merely the site header.
        location = re.search(
            r"(Casa|Apartamento|Apartaestudio|Local|Lote|Bodega|Oficina|Finca)"
            r"\s*[·|]\s*(.+?),\s*(Neiva|Rivera)\b", content, re.IGNORECASE,
        )
        price = re.search(r"\$\s*([\d.,]+)", content)
        if not location or normalize(location[3]) != "NEIVA" or not price:
            continue
        area = re.search(r"([\d.,]+)\s*m[²2]", content)
        beds = re.search(r"(\d+)\s*hab", content, re.IGNORECASE)
        baths = re.search(r"(\d+)\s*baños", content, re.IGNORECASE)
        records.append({
            "source_url": public_url(link), "source": source["name"],
            "offer_type": "ARRIENDO" if "/arriendo/" in link else "VENTA",
            "property_type": normalize(location[1]), "municipality": "Neiva",
            "price": number(price[1].replace(".", "").replace(",", ".")), "currency": "COP",
            "price_basis": "PUBLICADO",
            "area_m2": number(area[1]) if area else None,
            "bedrooms": number(beds[1]) if beds else None,
            "bathrooms": number(baths[1]) if baths else None,
            "neighborhood": location[2].strip(), "retrieved_at": now(), "geometry": None,
        })
    return records


def parse_page(page: str, url: str, source: dict) -> tuple[list[dict], str]:
    if source["adapter"] == "conconcreto":
        return conconcreto_records(page, url, source), "Proyecto de Neiva; precio y área desde, no precio de cada unidad. Sin coordenadas."
    if source["adapter"] == "santamaria":
        records = santamaria_records(page, url, source)
        if not records:
            raise ScrapeError("No se reconocieron tarjetas públicas de Neiva; revisar estructura.")
        return records, "Solo tarjetas de la página consultada; sin coordenadas."
    if source["adapter"] == "metrocuadrado":
        raw, total = extraer_resultados(page)
        records = []
        omitted = 0
        for item in raw:
            city = item.get("mciudad")
            city_name = city.get("nombre") if isinstance(city, dict) else city
            if normalize(city_name) != "NEIVA":
                omitted += 1
                continue
            row = normalizar_anuncio(item, url, now())
            if not row:
                omitted += 1
                continue
            operation, _, kind = row["tipo_oferta"].partition(" - ")
            coords = [row["longitud"], row["latitud"]]
            records.append({
                "source_url": public_url(row["url_fuente"]), "source": source["name"],
                "offer_type": normalize(operation), "property_type": normalize(kind) or "OTRO",
                "municipality": "Neiva", "price": row["valor"], "currency": "COP",
                "price_basis": "PUBLICADO",
                "area_m2": row["area_m2"], "bedrooms": row["habitaciones"],
                "bathrooms": row["banos"], "neighborhood": row["barrio"],
                "retrieved_at": row["fecha_captura"],
                "geometry": point({"type": "Point", "coordinates": coords}),
            })
        return records, f"Página limitada: {len(raw)} anuncios leídos; total reportado: {total}; {omitted} sin municipio Neiva o inválidos."
    parser = JsonLdParser()
    parser.feed(page)
    listings = to_listings(parser.documents, collector_for(source).source, url)
    locations = {}
    for document in parser.documents:
        if isinstance(document, str):
            try:
                document = json.loads(document)
            except json.JSONDecodeError:
                continue
        nodes = document.get("@graph", [document]) if isinstance(document, dict) else []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            geo = node.get("geo")
            if isinstance(geo, dict) and geo.get("@type") in {"GeoCoordinates", "Place"}:
                try:
                    coordinates = [float(geo["longitude"]), float(geo["latitude"])]
                except (KeyError, TypeError, ValueError):
                    continue
                geometry = point({
                    "type": "Point",
                    "coordinates": coordinates,
                })
                if geometry:
                    for key in ("@id", "url"):
                        identifier = str(node.get(key) or "").split("#", 1)[0]
                        if identifier:
                            locations[identifier] = geometry
    records = []
    omitted = 0
    for listing in listings:
        if normalize(listing.municipality) != "NEIVA":
            omitted += 1
            continue
        data = asdict(listing)
        geometry = locations.get(data.get("source_url"))
        data.update(source=source["name"], geometry=geometry)
        if source["id"] == "santalucia":
            data.update(offer_type="VENTA", price_basis="DESDE")
        else:
            data["price_basis"] = "PUBLICADO"
        records.append(data)
    return records, (
        f"JSON-LD: {len(records)} ofertas Neiva; {omitted} fuera de cobertura o sin municipio. "
        "Si no hay anuncios estructurados se necesita un adaptador específico, no se simulan datos."
    )


def collect_source(source: dict, limit: int) -> tuple[list[dict], list[str]]:
    if not source["enabled"] or not source["public_access"]:
        raise ScrapeError("Fuente desactivada o sin acceso público configurado.")
    collector = collector_for(source)
    records = []
    notes = []
    for url in source["seed_urls"][:limit]:
        page = collector.get_text(url)
        parsed, note = parse_page(page, url, source)
        for row in parsed:
            link = row.get("source_url")
            if not link or urlsplit(link).hostname != source["domain"]:
                raise ScrapeError("El anuncio no tiene una URL del dominio autorizado.")
        records.extend(parsed)
        notes.append(note)
    return records, notes


def persist(records: list[dict], output: Path) -> int:
    path = output / "capturas.geojson"
    existing = json.loads(path.read_text(encoding="utf-8"))["features"] if path.is_file() else []
    merged = {row["properties"]["source_url"]: row for row in existing}
    keys = (
        "source_url", "source", "offer_type", "property_type", "municipality",
        "price", "currency", "area_m2", "bedrooms", "bathrooms",
        "neighborhood", "retrieved_at", "price_basis",
    )
    for record in records:
        url = public_url(record["source_url"])
        if not url or normalize(record["municipality"]) != "NEIVA":
            raise ValueError("Se rechazó una captura sin URL o fuera de Neiva.")
        props = {key: record.get(key) for key in keys}
        props["source_url"] = url
        props["id"] = hashlib.sha256(url.encode()).hexdigest()
        merged[url] = {"type": "Feature", "properties": props, "geometry": point(record.get("geometry"))}
    write_json(path, {"type": "FeatureCollection", "features": list(merged.values())})
    return len(merged)


def run(mode: str, sources: list[dict], output: Path = OUTPUT, limit: int = 2) -> dict:
    if not 1 <= limit <= LIMIT:
        raise ValueError("El límite debe estar entre 1 y 20 páginas por fuente.")
    report_path = output / ("diagnostico.json" if mode == "diagnostico" else "ultima_actualizacion.json")
    previous = json.loads(report_path.read_text(encoding="utf-8")) if report_path.is_file() else {}
    statuses = {s["id"]: s for s in previous.get("sources", [])}
    report = {"mode": mode, "checked_at": now(), "sources": []}
    records = []
    for source in sources:
        status = {"id": source["id"], "name": source["name"], "count": 0, "checked_at": now()}
        try:
            if mode == "diagnostico":
                collector = collector_for(source)
                for url in source["seed_urls"][:limit]:
                    collector.check_robots(url)
                status.update(
                    state="robots_permite",
                    message="robots.txt permite estas rutas. No se descargaron anuncios; términos y formato pendientes.",
                )
            else:
                found, notes = collect_source(source, limit)
                records.extend(found)
                status.update(
                    state="capturado" if found else "sin_datos",
                    count=len({row["source_url"] for row in found}),
                    message=" ".join(notes),
                )
                status["reuse_reviewed"] = source["terms_reviewed"]
        except (ScrapeError, RuntimeError, OSError, ValueError) as exc:
            status.update(state="error", message=str(exc))
            LOG.error("%s: %s", source["name"], exc)
        statuses[source["id"]] = status
    report["sources"] = list(statuses.values())
    if records:
        report["stored_total"] = persist(records, output)
    write_json(report_path, report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="OICNE: diagnóstico público y captura limitada sin evadir restricciones.")
    parser.add_argument("--modo", choices=("diagnostico", "actualizar"), default="actualizar")
    parser.add_argument("--fuente", help="Id del catálogo; omitir para procesar todas.")
    parser.add_argument("--max-paginas", type=int, default=2)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        sources = read_config()
        if args.fuente:
            sources = [s for s in sources if s["id"] == args.fuente]
            if not sources:
                raise ValueError("No existe ese id de fuente.")
        report = run(args.modo, sources, limit=args.max_paginas)
        selected_ids = {source["id"] for source in sources}
        current = [s for s in report["sources"] if s["id"] in selected_ids]
        for status in current:
            print(f"{status['name']}: {status['state']} - {status['message']}")
        states = {s["state"] for s in current}
        return 1 if states.intersection({"error", "sin_datos", "pendiente"}) else 0
    except (OSError, ValueError) as exc:
        LOG.error("%s", exc)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
