from __future__ import annotations

import argparse
import csv
import hashlib
import html.parser
import ipaddress
import json
import logging
import re
import socket
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.robotparser
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
USER_AGENT = "OICNE-PublicDataCollector/1.0"
MAX_RESPONSE_BYTES = 2_000_000
MAX_PAGES_PER_SOURCE = 20
MIN_DELAY_SECONDS = 3.0
LOG = logging.getLogger("oicne_scraper")

PUBLIC_COLUMNS = (
    "listing_id",
    "source_domain",
    "source_url",
    "offer_type",
    "property_type",
    "price",
    "currency",
    "area_m2",
    "bedrooms",
    "bathrooms",
    "municipality",
    "department",
    "retrieved_at",
)


class ScrapeError(RuntimeError):
    pass


@dataclass(frozen=True)
class Source:
    name: str
    domain: str
    terms_reviewed: bool
    public_access: bool
    seed_urls: tuple[str, ...]
    sitemap_urls: tuple[str, ...]
    enabled: bool = False


@dataclass(frozen=True)
class Listing:
    listing_id: str
    source_domain: str
    source_url: str
    offer_type: str
    property_type: str
    price: float | None
    currency: str | None
    area_m2: float | None
    bedrooms: int | None
    bathrooms: float | None
    municipality: str | None
    department: str | None
    retrieved_at: str


class JsonLdParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._capture = False
        self._script_type = ""
        self._parts: list[str] = []
        self.documents: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "script":
            return
        values = dict(attrs)
        self._capture = (
            values.get("type", "").split(";", 1)[0].strip().lower()
            == "application/ld+json"
        )
        self._script_type = values.get("type", "")
        self._parts = []

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._capture:
            content = "".join(self._parts).strip()
            if content:
                self.documents.append(content)
        self._capture = False
        self._script_type = ""
        self._parts = []


class SameHostRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_domain: str) -> None:
        super().__init__()
        self.allowed_domain = allowed_domain

    def redirect_request(self, request, fp, code, msg, headers, new_url):
        parsed = urllib.parse.urlsplit(new_url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not host_allowed(host, self.allowed_domain):
            raise ScrapeError("El portal redirigió fuera del dominio HTTPS autorizado.")
        return super().redirect_request(request, fp, code, msg, headers, new_url)


def host_allowed(host: str, domain: str) -> bool:
    host = host.lower().rstrip(".")
    domain = domain.lower().rstrip(".")
    return host == domain


def validate_public_https_url(url: str, domain: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        raise ScrapeError("Solo se permiten URLs HTTPS públicas, sin credenciales.")
    if not host_allowed(host, domain):
        raise ScrapeError("La URL no pertenece al dominio autorizado en sources.json.")
    try:
        addresses = {
            ipaddress.ip_address(item[4][0])
            for item in socket.getaddrinfo(host, parsed.port or 443, type=socket.SOCK_STREAM)
        }
    except OSError as exc:
        raise ScrapeError(f"No se pudo resolver el dominio {host}.") from exc
    if not addresses or any(not address.is_global for address in addresses):
        raise ScrapeError("El dominio resuelve a una dirección no pública; se bloqueó.")
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, "")
    )


def canonical_listing_url(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def number_value(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        result = float(value)
        return result if result >= 0 else None
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("\u00a0", "").replace(" ", "")
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        left, right = text.rsplit(",", 1)
        text = left.replace(",", "") + ("." + right if len(right) <= 2 else right)
    try:
        result = float("".join(char for char in text if char.isdigit() or char in ".-"))
    except ValueError:
        return None
    return result if result >= 0 else None


def object_types(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value.rsplit("/", 1)[-1].rsplit("#", 1)[-1].lower()}
    if isinstance(value, list):
        return set().union(*(object_types(item) for item in value))
    return set()


def as_dicts(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    return []


def all_jsonld_nodes(value: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if isinstance(value, list):
        for item in value:
            result.extend(all_jsonld_nodes(item))
    elif isinstance(value, dict):
        result.append(value)
        for key in ("@graph", "mainEntity", "mainEntityOfPage", "itemListElement",
                    "item", "itemOffered", "makesOffer"):
            if key in value:
                result.extend(all_jsonld_nodes(value[key]))
    return result


def get_offer(item: dict[str, Any], nodes: list[dict[str, Any]]) -> dict[str, Any]:
    offers = item.get("offers")
    if isinstance(offers, list):
        offers = next((entry for entry in offers if isinstance(entry, dict)), None)
    if isinstance(offers, dict):
        return offers
    if "offer" in object_types(item.get("@type")):
        return item
    for node in nodes:
        if "offer" in object_types(node.get("@type")) and (
            (item.get("@id") and node.get("itemOffered") == item["@id"])
            or node.get("itemOffered") is item
            or (
                isinstance(node.get("itemOffered"), dict)
                and item.get("@id")
                and node["itemOffered"].get("@id") == item["@id"]
            )
        ):
            return node
    return {}


def offer_type(item: dict[str, Any], offer: dict[str, Any], url: str) -> str:
    business = " ".join(
        str(offer.get(key, ""))
        for key in ("businessFunction", "category", "availability")
    ).lower()
    path = urllib.parse.urlsplit(url).path.lower()
    if any(token in business or token in path for token in ("leaseout", "rent", "arrend")):
        return "ARRIENDO"
    if any(token in business or token in path for token in ("sell", "sale", "venta")):
        return "VENTA"
    return "SIN_CLASIFICAR"


def property_type(item: dict[str, Any]) -> str:
    types = object_types(item.get("@type"))
    mapping = {
        "apartment": "APARTAMENTO",
        "house": "CASA",
        "singlefamilyresidence": "CASA",
        "residence": "CASA",
        "localbusiness": "LOCAL",
        "store": "LOCAL",
        "warehouse": "BODEGA",
        "parkingfacility": "PARQUEADERO",
        "parkinglot": "PARQUEADERO",
        "landparcel": "LOTE",
    }
    return next((mapping[kind] for kind in sorted(types) if kind in mapping), "OTRO")


def safe_locality(address: Any, key: str) -> str | None:
    candidates = as_dicts(address)
    if not candidates:
        return None
    value = candidates[0].get(key)
    if isinstance(value, dict):
        value = value.get("name")
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned or len(cleaned) > 100 or any(char.isdigit() for char in cleaned):
        return None
    return cleaned if re.fullmatch(r"[\wÀ-ÿ .'-]+", cleaned) else None


def to_listings(documents: list[str], source: Source, url: str) -> list[Listing]:
    nodes: list[dict[str, Any]] = []
    for document in documents:
        try:
            parsed = json.loads(document)
        except json.JSONDecodeError:
            LOG.warning("JSON-LD inválido en %s; se omitió ese bloque.", source.domain)
            continue
        nodes.extend(all_jsonld_nodes(parsed))

    results = []
    page_url = canonical_listing_url(url)
    for item in nodes:
        types = object_types(item.get("@type"))
        if not types.intersection({
            "apartment", "house", "singlefamilyresidence", "residence",
            "landparcel", "product", "accommodation", "realestatelisting",
            "localbusiness", "store", "warehouse", "parkingfacility", "parkinglot",
        }):
            continue
        offer = get_offer(item, nodes)
        if not offer:
            continue
        area = item.get("floorSize") or item.get("size")
        if isinstance(area, dict):
            raw_area = area.get("value")
            unit = str(area.get("unitCode") or area.get("unitText") or "").lower()
            area_m2 = number_value(raw_area)
            if area_m2 is not None and unit in {"ft2", "sqft", "squarefoot", "square feet"}:
                area_m2 *= 0.092903
            elif area_m2 is not None and unit and unit not in {
                "m2", "sqm", "mtk", "squaremeter", "square meters", "square metre"
            }:
                area_m2 = None
        else:
            area_m2 = number_value(area)

        candidate = item.get("url") or offer.get("url") or page_url
        if not isinstance(candidate, str):
            continue
        parsed_url = urllib.parse.urlsplit(urllib.parse.urljoin(url, candidate))
        if (
            parsed_url.scheme != "https"
            or parsed_url.hostname != source.domain
            or parsed_url.username or parsed_url.password
        ):
            LOG.warning("Se omitió un anuncio con URL fuera del dominio %s.", source.domain)
            continue
        canonical = canonical_listing_url(parsed_url.geturl())
        identifier = hashlib.sha256(f"{source.domain}\n{canonical}".encode()).hexdigest()
        price_spec = offer.get("priceSpecification")
        if isinstance(price_spec, list):
            price_spec = next((v for v in price_spec if isinstance(v, dict)), {})
        if not isinstance(price_spec, dict):
            price_spec = {}
        price = number_value(offer.get("price"))
        if price is None:
            price = number_value(price_spec.get("price"))

        results.append(Listing(
            listing_id=identifier,
            source_domain=source.domain,
            source_url=canonical,
            offer_type=offer_type(item, offer, url),
            property_type=property_type(item),
            price=price,
            currency=offer.get("priceCurrency") or price_spec.get("priceCurrency"),
            area_m2=area_m2,
            bedrooms=(
                int(number_value(item.get("numberOfBedrooms")))
                if number_value(item.get("numberOfBedrooms")) is not None else None
            ),
            bathrooms=number_value(
                item.get("numberOfBathroomsTotal") or item.get("numberOfBathrooms")
            ),
            municipality=safe_locality(item.get("address"), "addressLocality"),
            department=safe_locality(item.get("address"), "addressRegion"),
            retrieved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        ))
    return results


class PublicCollector:
    def __init__(self, source: Source, delay: float = MIN_DELAY_SECONDS) -> None:
        self.source = source
        self.delay = max(float(delay), MIN_DELAY_SECONDS)
        self._last_request = 0.0
        self._robots: urllib.robotparser.RobotFileParser | None = None
        self._robots_missing = False
        self._opener = urllib.request.build_opener(SameHostRedirectHandler(source.domain))

    def get_text(self, url: str, *, robots_request: bool = False) -> str:
        url = validate_public_https_url(url, self.source.domain)
        if not robots_request:
            self.check_robots(url)
        wait = self.delay - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html, application/ld+json, application/xml, text/xml;q=0.9",
            },
        )
        self._last_request = time.monotonic()
        try:
            with self._opener.open(request, timeout=15) as response:
                data = response.read(MAX_RESPONSE_BYTES + 1)
                if len(data) > MAX_RESPONSE_BYTES:
                    raise ScrapeError("La respuesta supera el límite de 2 MB; se omitió.")
                charset = response.headers.get_content_charset() or "utf-8"
                return data.decode(charset, errors="replace")
        except urllib.error.HTTPError as exc:
            if robots_request and exc.code == 404:
                self._robots_missing = True
                return ""
            raise ScrapeError(
                f"HTTP {exc.code} desde {urllib.parse.urlsplit(url).hostname}; "
                "se detuvo esta fuente sin intentar evadir el bloqueo."
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ScrapeError(
                f"No se pudo consultar {urllib.parse.urlsplit(url).hostname}."
            ) from exc

    def check_robots(self, url: str) -> None:
        if self._robots is None:
            parsed = urllib.parse.urlsplit(url)
            robots_url = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, "/robots.txt", "", "")
            )
            text = self.get_text(robots_url, robots_request=True)
            if not text and not self._robots_missing:
                # An empty or unavailable robots policy is treated conservatively.
                raise ScrapeError(
                    f"No fue posible verificar robots.txt de {self.source.domain}; "
                    "no se consultará el portal."
                )
            parser = urllib.robotparser.RobotFileParser(robots_url)
            parser.parse(text.splitlines())
            self._robots = parser
        if not self._robots.can_fetch(USER_AGENT, url):
            raise ScrapeError(
                f"robots.txt no autoriza consultar una página de {self.source.domain}."
            )
        crawl_delay = self._robots.crawl_delay(USER_AGENT)
        if crawl_delay:
            self.delay = max(self.delay, float(crawl_delay))

    def sitemap_urls(self, sitemap_url: str, remaining: int) -> list[str]:
        xml = self.get_text(sitemap_url)
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as exc:
            raise ScrapeError(f"El sitemap de {self.source.domain} no es XML válido.") from exc
        urls = []
        for element in root.iter():
            if element.tag.rsplit("}", 1)[-1] != "loc" or not element.text:
                continue
            candidate = element.text.strip()
            try:
                urls.append(validate_public_https_url(candidate, self.source.domain))
            except ScrapeError:
                continue
            if len(urls) >= remaining:
                break
        return urls

    def collect(self, max_pages: int) -> list[Listing]:
        if not self.source.enabled:
            raise ScrapeError(
                f"{self.source.domain} está desactivado; habilítelo solo después "
                "de revisar permisos, robots.txt y páginas de anuncios."
            )
        if not self.source.terms_reviewed or not self.source.public_access:
            raise ScrapeError(
                f"{self.source.domain} no está activado: marque revisión de términos "
                "y acceso público solo después de verificarlos."
            )
        if not self.source.seed_urls and not self.source.sitemap_urls:
            raise ScrapeError(f"No hay URLs configuradas para {self.source.domain}.")
        urls = list(self.source.seed_urls)
        for sitemap in self.source.sitemap_urls:
            if len(urls) >= max_pages:
                break
            urls.extend(self.sitemap_urls(sitemap, max_pages - len(urls)))

        unique_urls: list[str] = []
        seen: set[str] = set()
        for url in urls:
            normalized = validate_public_https_url(url, self.source.domain)
            if normalized not in seen:
                seen.add(normalized)
                unique_urls.append(normalized)
            if len(unique_urls) >= max_pages:
                break

        records: dict[str, Listing] = {}
        for url in unique_urls:
            page = self.get_text(url)
            parser = JsonLdParser()
            parser.feed(page)
            for listing in to_listings(parser.documents, self.source, url):
                records[listing.listing_id] = listing
        return list(records.values())


def read_sources(path: Path) -> list[Source]:
    config = json.loads(path.read_text(encoding="utf-8"))
    result = []
    for item in config.get("sources", []):
        domain = str(item.get("domain", "")).lower().strip().rstrip(".")
        if not domain or "/" in domain or ":" in domain:
            raise ScrapeError("Cada fuente debe declarar un dominio, sin esquema ni ruta.")
        result.append(Source(
            name=str(item.get("name") or domain),
            domain=domain,
            terms_reviewed=bool(item.get("terms_reviewed", False)),
            public_access=bool(item.get("public_access", False)),
            seed_urls=tuple(item.get("seed_urls", [])),
            sitemap_urls=tuple(item.get("sitemap_urls", [])),
            enabled=bool(item.get("enabled", False)),
        ))
    return result


def save_records(records: list[Listing], output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    database = output / "ofertas_observatorio.sqlite3"
    csv_path = output / "ofertas_publicas.csv"
    connection = sqlite3.connect(database)
    try:
        with connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS listings (
                    listing_id TEXT PRIMARY KEY,
                    source_domain TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    offer_type TEXT NOT NULL,
                    property_type TEXT NOT NULL,
                    price REAL,
                    currency TEXT,
                    area_m2 REAL,
                    bedrooms INTEGER,
                    bathrooms REAL,
                    municipality TEXT,
                    department TEXT,
                    retrieved_at TEXT NOT NULL
                )
            """)
            connection.executemany(
                """
                INSERT INTO listings VALUES (
                    :listing_id, :source_domain, :source_url, :offer_type,
                    :property_type, :price, :currency, :area_m2, :bedrooms,
                    :bathrooms, :municipality, :department, :retrieved_at
                )
                ON CONFLICT(listing_id) DO UPDATE SET
                    offer_type=excluded.offer_type,
                    property_type=excluded.property_type,
                    price=excluded.price,
                    currency=excluded.currency,
                    area_m2=excluded.area_m2,
                    bedrooms=excluded.bedrooms,
                    bathrooms=excluded.bathrooms,
                    municipality=excluded.municipality,
                    department=excluded.department,
                    retrieved_at=excluded.retrieved_at
                """,
                [asdict(record) for record in records],
            )
        rows = connection.execute(
            f"SELECT {','.join(PUBLIC_COLUMNS)} FROM listings ORDER BY source_domain, listing_id"
        ).fetchall()
    finally:
        connection.close()
    with csv_path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(PUBLIC_COLUMNS)
        writer.writerows(rows)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Recolector limitado de anuncios públicos con datos estructurados."
    )
    parser.add_argument("--config", type=Path, default=ROOT / "sources.json")
    parser.add_argument("--output", type=Path, default=ROOT / "salida")
    parser.add_argument("--max-pages-per-source", type=int, default=10)
    parser.add_argument("--delay-seconds", type=float, default=MIN_DELAY_SECONDS)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    if not 1 <= args.max_pages_per_source <= MAX_PAGES_PER_SOURCE:
        raise ScrapeError(
            f"--max-pages-per-source debe estar entre 1 y {MAX_PAGES_PER_SOURCE}."
        )
    if args.delay_seconds < MIN_DELAY_SECONDS:
        raise ScrapeError(f"La pausa mínima es de {MIN_DELAY_SECONDS:g} segundos.")
    if not args.config.is_file():
        raise ScrapeError(
            f"No existe {args.config}. Copie sources.example.json como sources.json "
            "y configure solo fuentes autorizadas."
        )
    sources = read_sources(args.config)
    if not sources:
        print("No hay fuentes configuradas. No se hicieron conexiones a Internet.")
        return 0

    active_sources = [source for source in sources if source.enabled]
    if not active_sources:
        print(
            f"Hay {len(sources)} fuentes registradas y todas están desactivadas. "
            "No se hicieron conexiones a Internet."
        )
        return 0

    all_records: dict[str, Listing] = {}
    source_failed = False
    for source in active_sources:
        try:
            collector = PublicCollector(source, args.delay_seconds)
            records = collector.collect(args.max_pages_per_source)
            LOG.info("%s: %s fichas estructuradas leídas.", source.domain, len(records))
            all_records.update({record.listing_id: record for record in records})
        except ScrapeError as exc:
            source_failed = True
            LOG.error("%s: %s", source.domain, exc)

    if not all_records:
        if source_failed:
            raise ScrapeError("No se obtuvo ningún registro; revise los errores de las fuentes.")
        print("No se encontraron anuncios con datos estructurados en las páginas permitidas.")
        return 1
    save_records(list(all_records.values()), args.output)
    print(
        f"Listo: {len(all_records)} registros agregados. "
        f"Salida local: {args.output.resolve()}"
    )
    return 1 if source_failed else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ScrapeError, OSError, json.JSONDecodeError) as error:
        LOG.error("%s", error)
        raise SystemExit(2) from error
