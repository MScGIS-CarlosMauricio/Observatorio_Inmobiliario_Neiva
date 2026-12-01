import csv
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urldefrag, urljoin
from urllib.request import Request, urlopen


URLS_BUSQUEDA = {
    "venta": "https://www.metrocuadrado.com/inmuebles/venta/neiva/",
    "arriendo": "https://www.metrocuadrado.com/inmuebles/arriendo/neiva/",
}
FUENTE = "Metrocuadrado"
COLUMNAS = [
    "codigo_oferta",
    "titulo",
    "tipo_oferta",
    "valor",
    "area_m2",
    "habitaciones",
    "banos",
    "direccion",
    "barrio",
    "latitud",
    "longitud",
    "fuente_scraping",
    "fecha_captura",
    "url_fuente",
]
MARCA_RESULTADOS = '"results":'
PATRON_RSC = re.compile(r"self\.__next_f\.push\(")


def solicitar_html(url):
    solicitud = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "es-CO,es;q=0.9",
        },
    )
    try:
        with urlopen(solicitud, timeout=45) as respuesta:
            if respuesta.status != 200:
                raise RuntimeError(f"El portal respondió HTTP {respuesta.status}.")
            return respuesta.read().decode("utf-8", errors="replace")
    except HTTPError as error:
        raise RuntimeError(f"El portal respondió HTTP {error.code}.") from error
    except URLError as error:
        raise RuntimeError(
            f"No fue posible conectarse con Metrocuadrado: {error.reason}"
        ) from error


def extraer_resultados(html):
    decodificador = json.JSONDecoder()
    anuncios = {}
    total_publicado = None

    for coincidencia in PATRON_RSC.finditer(html):
        try:
            carga, _ = decodificador.raw_decode(html, coincidencia.end())
        except json.JSONDecodeError:
            continue
        if not isinstance(carga, list):
            continue

        for segmento in carga:
            if not isinstance(segmento, str):
                continue
            if total_publicado is None:
                total = re.search(r'"totalHits":(\d+)', segmento)
                if total:
                    total_publicado = int(total.group(1))

            posicion = 0
            while True:
                inicio = segmento.find(MARCA_RESULTADOS, posicion)
                if inicio < 0:
                    break
                inicio_datos = inicio + len(MARCA_RESULTADOS)
                try:
                    registros, fin = decodificador.raw_decode(segmento, inicio_datos)
                except json.JSONDecodeError:
                    posicion = inicio_datos
                    continue
                if isinstance(registros, list):
                    for registro in registros:
                        if not isinstance(registro, dict):
                            continue
                        codigo = str(registro.get("midinmueble") or "").strip()
                        if codigo:
                            anuncios.setdefault(codigo, registro)
                posicion = fin

    if not anuncios:
        raise RuntimeError(
            "No se reconocieron anuncios en la respuesta de Metrocuadrado. "
            "El portal pudo cambiar su estructura o bloquear la consulta."
        )
    return list(anuncios.values()), total_publicado


def convertir_numero(valor):
    if valor is None or isinstance(valor, bool):
        return None
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        texto = re.sub(r"[^\d,.-]", "", str(valor)).strip()
        if not texto:
            return None
        if "," in texto and "." in texto:
            texto = texto.replace(".", "").replace(",", ".")
        else:
            texto = texto.replace(",", ".")
        try:
            numero = float(texto)
        except ValueError:
            return None
    if not math.isfinite(numero):
        return None
    return int(numero) if numero.is_integer() else numero


def normalizar_anuncio(anuncio, url_busqueda, fecha_captura):
    codigo = str(anuncio.get("midinmueble") or "").strip()
    titulo = " ".join(str(anuncio.get("title") or "").split())
    enlace = str(anuncio.get("link") or "").strip()
    if not codigo or not titulo or not enlace:
        return None

    negocio = str(anuncio.get("mtiponegocio") or "venta").strip().lower()
    valor = (
        anuncio.get("mvalorarriendo")
        if negocio == "arriendo"
        else anuncio.get("mvalorventa")
    )
    tipo = anuncio.get("mtipoinmueble") or {}
    nombre_tipo = tipo.get("nombre", "") if isinstance(tipo, dict) else ""
    zona = anuncio.get("mzona") or {}
    barrio = anuncio.get("mbarrio") or (
        zona.get("nombre", "") if isinstance(zona, dict) else ""
    )
    ubicacion = anuncio.get("localizacion") or {}
    latitud = (
        convertir_numero(ubicacion.get("lat"))
        if isinstance(ubicacion, dict)
        else None
    )
    longitud = (
        convertir_numero(ubicacion.get("lon"))
        if isinstance(ubicacion, dict)
        else None
    )
    if (
        latitud is None
        or longitud is None
        or not -90 <= latitud <= 90
        or not -180 <= longitud <= 180
    ):
        latitud = None
        longitud = None

    return {
        "codigo_oferta": codigo,
        "titulo": titulo,
        "tipo_oferta": " - ".join(
            parte for parte in (negocio.capitalize(), str(nombre_tipo).strip()) if parte
        ),
        "valor": convertir_numero(valor),
        "area_m2": convertir_numero(anuncio.get("marea")),
        "habitaciones": convertir_numero(anuncio.get("mnrocuartos")),
        "banos": convertir_numero(anuncio.get("mnrobanos")),
        "direccion": "",
        "barrio": " ".join(str(barrio).split()),
        "latitud": latitud,
        "longitud": longitud,
        "fuente_scraping": FUENTE,
        "fecha_captura": fecha_captura,
        "url_fuente": urldefrag(urljoin(url_busqueda, enlace))[0],
    }


def carpeta_salida():
    from qgis.core import QgsProject

    ruta_proyecto = QgsProject.instance().fileName()
    base = Path(ruta_proyecto).parent if ruta_proyecto else Path.home() / "OICNE"
    salida = base / "A_Publicar" / "Geojson" / "Scraping"
    salida.mkdir(parents=True, exist_ok=True)
    return salida


def guardar_csv(registros, ruta):
    with ruta.open("w", newline="", encoding="utf-8-sig") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=COLUMNAS, extrasaction="ignore")
        escritor.writeheader()
        escritor.writerows(registros)


def guardar_geojson(registros, ruta):
    elementos = []
    for registro in registros:
        latitud = registro["latitud"]
        longitud = registro["longitud"]
        if latitud is None or longitud is None:
            continue
        propiedades = {columna: registro[columna] for columna in COLUMNAS}
        elementos.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [longitud, latitud],
                },
                "properties": propiedades,
            }
        )
    coleccion = {"type": "FeatureCollection", "features": elementos}
    with ruta.open("w", encoding="utf-8") as archivo:
        json.dump(coleccion, archivo, ensure_ascii=False, indent=2, allow_nan=False)
    return len(elementos)


def crear_capa_qgis(registros, nombre_capa):
    from qgis.PyQt.QtCore import QVariant
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsPointXY, QgsProject, QgsVectorLayer

    capa = QgsVectorLayer("Point?crs=EPSG:4326", nombre_capa, "memory")
    proveedor = capa.dataProvider()
    proveedor.addAttributes(
        [
            QgsField("codigo_oferta", QVariant.String),
            QgsField("titulo", QVariant.String),
            QgsField("tipo_oferta", QVariant.String),
            QgsField("valor", QVariant.Double),
            QgsField("area_m2", QVariant.Double),
            QgsField("habitaciones", QVariant.Int),
            QgsField("banos", QVariant.Int),
            QgsField("barrio", QVariant.String),
            QgsField("fuente_scraping", QVariant.String),
            QgsField("fecha_captura", QVariant.String),
            QgsField("url_fuente", QVariant.String),
        ]
    )
    capa.updateFields()

    entidades = []
    for registro in registros:
        latitud = registro["latitud"]
        longitud = registro["longitud"]
        if latitud is None or longitud is None:
            continue
        entidad = QgsFeature(capa.fields())
        entidad.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(longitud, latitud)))
        entidad.setAttributes(
            [
                registro["codigo_oferta"],
                registro["titulo"],
                registro["tipo_oferta"],
                registro["valor"],
                registro["area_m2"],
                registro["habitaciones"],
                registro["banos"],
                registro["barrio"],
                registro["fuente_scraping"],
                registro["fecha_captura"],
                registro["url_fuente"],
            ]
        )
        entidades.append(entidad)

    proveedor.addFeatures(entidades)
    capa.updateExtents()
    QgsProject.instance().addMapLayer(capa)
    return capa, len(entidades)


def ejecutar_scraper():
    fecha_captura = datetime.now(timezone.utc).isoformat(timespec="seconds")
    registros_por_codigo = {}
    totales = {}

    for operacion, url in URLS_BUSQUEDA.items():
        try:
            html = solicitar_html(url)
            anuncios, total_publicado = extraer_resultados(html)
            totales[operacion] = total_publicado
            for anuncio in anuncios:
                registro = normalizar_anuncio(anuncio, url, fecha_captura)
                if registro:
                    registros_por_codigo.setdefault(registro["codigo_oferta"], registro)
            print(
                f"{operacion.capitalize()}: {len(anuncios)} anuncios leídos"
                + (
                    f" de {total_publicado} reportados por el portal."
                    if total_publicado is not None
                    else "."
                )
            )
        except Exception as error:
            print(f"No se pudo consultar {operacion}: {error}")

    registros = list(registros_por_codigo.values())
    if not registros:
        raise RuntimeError(
            "No se obtuvo ninguna oferta. Revisa la conexión o los cambios del portal."
        )

    salida = carpeta_salida()
    marca_tiempo = datetime.now().strftime("%Y%m%d_%H%M%S")
    ruta_csv = salida / f"ofertas_metrocuadrado_neiva_{marca_tiempo}.csv"
    ruta_geojson = salida / f"ofertas_metrocuadrado_neiva_{marca_tiempo}.geojson"
    guardar_csv(registros, ruta_csv)
    cantidad_mapeada = guardar_geojson(registros, ruta_geojson)
    capa, cantidad_capa = crear_capa_qgis(
        registros, f"Ofertas_Metrocuadrado_{marca_tiempo}"
    )

    print(f"Ofertas únicas guardadas en CSV: {len(registros)}")
    print(f"Ofertas con coordenadas guardadas en GeoJSON: {cantidad_mapeada}")
    print(f"Entidades añadidas a QGIS: {cantidad_capa}")
    print(f"CSV: {ruta_csv}")
    print(f"GeoJSON EPSG:4326: {ruta_geojson}")
    print(f"Capa añadida al proyecto: {capa.name()}")
    for operacion, total in totales.items():
        capturadas = sum(
            registro["tipo_oferta"].lower().startswith(operacion)
            for registro in registros
        )
        if total is not None and capturadas < total:
            print(
                f"AVISO: {operacion} quedó parcial; el portal reporta {total} "
                f"resultados y el listado leído contiene {capturadas}."
            )


if __name__ in {"__main__", "__console__"}:
    try:
        ejecutar_scraper()
    except Exception as error:
        print(f"ERROR DEL SCRAPER: {error}", file=sys.stderr)