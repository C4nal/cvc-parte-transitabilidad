#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CVC - Robot de actualizacion del parte de transitabilidad + titulares i24
============================================================================
Corre en GitHub Actions. No necesita nada local.

BLINDADO: rutas y titulares se actualizan por separado. Si falla el parte de
Vialidad, los titulares i24 se actualizan igual (y viceversa); lo que falle
mantiene el ultimo dato bueno. Siempre deja un resumen legible + diagnostico
tecnico en resumen.md (visible en Actions).
"""

import re
import io
import os
import sys
import json
import time
import unicodedata
from datetime import datetime, timezone, timedelta

import requests
from bs4 import BeautifulSoup

try:
    import pdfplumber
except Exception:
    pdfplumber = None


# ============================================================
# CONFIG  --  editar aca sin tocar el resto del codigo
# ============================================================
AGVP_VISOR_BASE = "https://transitabilidad.agvp.gob.ar/visor-parte.php"
AGVP_API_URL = "https://transitabilidad.agvp.gob.ar/api.php"
FUENTES = {
    "Nacional":   AGVP_VISOR_BASE + "?tipo=nacional",
    "Provincial": AGVP_VISOR_BASE + "?tipo=provincial",
}

I24_URL = "https://i24.com.ar/"
# Ademas de la portada se leen estas secciones (mas chances de notas nuevas):
I24_SECCIONES = ["categoria/2/actualidad", "categoria/5/politica",
                 "categoria/8/policiales", "categoria/21/nacionales"]
# Respaldo si i24 bloquea al robot (p. ej. Cloudflare): notas via Google News.
I24_GNEWS = ("https://news.google.com/rss/search?q=site:i24.com.ar"
             "&hl=es-419&gl=AR&ceid=AR:es-419")
# Texto institucional para el ticker mientras no haya acceso directo a i24.
PUBLICIDAD_I24 = ["i24 Noticias las 24 horas · www.i24.com.ar · Actualidad al instante"]
# Respaldo Google News APAGADO provisoriamente: si i24 no responde, sale la
# publicidad. Cuando este la llave I24_TOKEN funcionando, poner True para
# recuperar tambien el respaldo.
USAR_GOOGLE_NEWS = False

# Llave para que el Cloudflare del propio i24 deje pasar al robot.
# Se carga como secret I24_TOKEN en GitHub + una regla WAF en Cloudflare
# que saltea las protecciones cuando llega el header X-CVC-Robot con esta llave.
I24_TOKEN = os.environ.get("I24_TOKEN", "").strip()

# Rutas priorizadas por cercania a Caleta Olivia: se muestra 1 tramo de cada
# una (en este orden), despues el 2do de cada una, y asi. Editable.
PRIORIDAD_RUTAS = ["3", "12", "14", "43", "81", "281", "17", "40", "288"]
MAX_TRAMOS_POR_RUTA = 8      # variedad: como maximo N tramos por ruta
OCULTAR_SIN_DATOS = True     # ocultar tramos "Sin datos. Consultar..."
ESTADOS_SIEMPRE = {"CORTADO", "RESTRINGIDO"}
MAX_FILAS = 18
CANT_AVISOS = 10
# Titulares i24: se toman los mas NUEVOS (por id de nota en la URL).
AVISOS_VENTANA = 16          # ventana de las N notas mas nuevas de donde elegir
PORTADA_PRIMERAS = 8         # respetar el ORDEN de la portada para las primeras N notas
#   (lo que el editor puso arriba va primero en el ticker; el resto, por id)
PRIORIZAR_LOCALES = False    # False = estrictamente las mas nuevas (sin sesgo local)
#   (poner True = dentro de lo reciente, poner primero las locales de Santa Cruz)
LOCALES = ["santa cruz", "caleta", "caleta olivia", "rio gallegos", "río gallegos",
           "el calafate", "calafate", "las heras", "pico truncado", "perito moreno",
           "puerto deseado", "puerto san julian", "san julian", "gallegos",
           "provincial", "grasso", "vidal", "gobernador", "canadon seco", "cañadón seco",
           "28 de noviembre", "rio turbio", "río turbio", "los antiguos", "chalten", "chaltén"]

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml,application/pdf,application/json,*/*",
    "Accept-Language": "es-AR,es;q=0.9,en;q=0.6",
    "Referer": "https://transitabilidad.agvp.gob.ar/",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}
TZ_AR = timezone(timedelta(hours=-3))

MESES = {m: i + 1 for i, m in enumerate(
    ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
     "agosto", "septiembre", "setiembre", "octubre", "noviembre", "diciembre"])}
MESES["setiembre"] = 9

OBS_TRIGGERS = ["Calzada", "Banquina", "Banquinas", "Presencia", "Animales", "Solo",
                "Sin datos", "Acumulaci", "Visibilidad", "Equipos", "Equipo", "Camioneta",
                "Desv", "Distribuci", "Portaci", "Guardaganado", "Despeje", "Restricci",
                "Restringida", "Reserva", "Vientos", "Baches", "Nieve"]
ESTADO_WORDS = ("HABILITADA", "RESTRINGIDA", "CORTE TOTAL")

DIAG_I24 = []   # diagnostico de los titulares (se muestra en el Summary)
AVISOS_INFO = {"max_id": 0}  # id mas nuevo visto en la ultima recoleccion
_CACHE_API_AGVP = None
PALABRAS_CIRCULACION = (
    "habilitada",
    "restringida",
    "corte total",
    "cortada",
    "transitable",
    "intransitable",
)

# ============================================================
# Utilidades
# ============================================================
def _es_circulacion(texto):
    n = norm(texto)
    return any(p in n for p in PALABRAS_CIRCULACION)


def _normalizar_calzada(raw):
    s = limpiar(raw).strip(" ,;.-")
    if not s or _es_circulacion(s):
        return ""
    s = re.sub(r"\s*-\s*", "-", s)
    partes = [p.capitalize() for p in s.split("-") if p]
    return "-".join(partes)


def _extraer_calzada(obs_txt):
    """Extrae el estado de la calzada (ej. 'Bueno-Regular') desde observaciones,
    sin tomar palabras de circulacion."""
    txt = limpiar(obs_txt)
    if not txt:
        return "-"

    for m in re.finditer(r"\bcalzada\b\s*[:\-]?\s*([^·.\n;]+)", txt, flags=re.I):
        candidato = limpiar(m.group(1)).strip(" ,;-")
        if not candidato:
            continue
        if _es_circulacion(candidato):
            m_sub = re.search(
                r"\b(muy\s+buen[oa]|buen[oa](?:\s*[-–]\s*regular)?|regular(?:\s*[-–]\s*(?:buen[oa]|mal[oa]))?|mal[oa](?:\s*[-–]\s*regular)?)\b",
                candidato,
                flags=re.I,
            )
            if m_sub:
                norm_c = _normalizar_calzada(m_sub.group(1))
                if norm_c:
                    return norm_c
            continue

        corto = re.split(
            r"\s*,\s*|\s+y\s+(?=[a-zA-ZÁ-ú]+\s+[a-zA-ZÁ-ú]+)",
            candidato,
            maxsplit=1,
        )[0]
        if len(corto.split()) <= 4:
            norm_c = _normalizar_calzada(corto)
            if norm_c:
                return norm_c

    m_escala = re.search(
        r"\b(muy\s+buen[oa]|buen[oa](?:\s*[-–]\s*regular)?|regular(?:\s*[-–]\s*(?:buen[oa]|mal[oa]))?|mal[oa](?:\s*[-–]\s*regular)?)\b",
        txt,
        flags=re.I,
    )
    if m_escala:
        norm_c = _normalizar_calzada(m_escala.group(1))
        if norm_c:
            return norm_c

    return "-"
    
def norm(s):
    s = (s or "").strip()
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s).lower()


def limpiar(s):
    return re.sub(r"\s+", " ", (s or "").replace("\xa0", " ")).strip()


def http_get(url, binary=False, extra_params=None, extra_headers=None):
    params = {"_": int(datetime.now().timestamp())}
    if extra_params:
        params.update(extra_params)
    headers = dict(HEADERS)
    if extra_headers:
        headers.update(extra_headers)
    if I24_TOKEN and "i24.com.ar" in url:
        headers["X-CVC-Robot"] = I24_TOKEN
    ultimo = None
    for _ in range(2):                       # 2 intentos ante fallas de red
        try:
            r = requests.get(url, headers=headers, params=params, timeout=45)
            r.raise_for_status()
            ultimo = None
            break
        except Exception as e:
            ultimo = e
            time.sleep(4)
    if ultimo:
        raise ultimo
    if binary:
        return r.content
    raw = r.content
    m = re.search(rb'charset=["\']?([\w\-]+)', raw[:2048], re.I)
    enc = (m.group(1).decode("ascii", "ignore").strip() if m else "") or r.apparent_encoding or "utf-8"
    try:
        return raw.decode(enc, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def leer_fecha(texto):
    t = limpiar(texto)
    md = re.search(r"D[ií\ufffd]a\s+\w+,?\s*(\d{1,2})\s+de\s+([A-Za-zÁ-úá-ú]+)\s+de\s+(\d{4})", t, re.I)
    mh = re.search(r"Hora\s*([0-2]?\d[:\.][0-5]\d)", t, re.I)
    if not md:
        return None, ""
    dia = int(md.group(1))
    mes = MESES.get(norm(md.group(2)), 1)
    anio = int(md.group(3))
    hora = (mh.group(1).replace(".", ":") if mh else "00:00")
    try:
        hh, mm = [int(x) for x in hora.split(":")[:2]]
    except Exception:
        hh, mm = 0, 0
    try:
        dt = datetime(anio, mes, dia, hh, mm, tzinfo=TZ_AR)
    except Exception:
        return None, ""
    return dt, f"{dia:02d}/{mes:02d} {hh:02d}:{mm:02d}"


def _parsear_fecha_iso_agvp(fecha_raw):
    """Convierte '2026-12-29 07:27:00' a (dt_tz_ar, '29/12 07:27')."""
    s = limpiar(fecha_raw)
    if not s:
        return None, ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=TZ_AR)
            return dt, dt.strftime("%d/%m %H:%M")
        except ValueError:
            continue
    return None, s


def mapear_estado(estado_raw, transit_raw):
    e = norm(estado_raw)
    tr = norm(transit_raw)
    if "corte total" in e or "corte total" in tr or "cortad" in e or "cortad" in tr:
        return "CORTADO"
    if "restring" in e or "restring" in tr:
        return "RESTRINGIDO"
    if "intransitable" in tr or "intransitable" in e:
        return "RESTRINGIDO"
    if "extrema" in tr or "extrema" in e:
        return "EXTREMA"
    if "precau" in tr or "precau" in e:
        return "PRECAUCION"
    if "sin datos" in e or "sin datos" in tr:
        return "INFORMACION"
    if "habilitada" in e or "transitable" in e:
        return "NORMAL"
    return "INFORMACION"


def _extraer_nro_ruta(ruta_nombre):
    m = re.search(r"(\d+)", str(ruta_nombre or ""))
    return m.group(1) if m else ""


def _formatear_ruta_corta(ruta_nombre, tipo):
    nro = _extraer_nro_ruta(ruta_nombre)
    pref = "RN" if tipo == "Nacional" else "RP"
    return f"{pref} {nro}" if nro else (limpiar(ruta_nombre) or pref)


def _unir_observaciones_api(item):
    partes = []
    obs_desc = limpiar(item.get("observacion_descripcion") or "")
    if obs_desc:
        partes.append(obs_desc)
    for extra in item.get("observaciones_multiples") or []:
        if isinstance(extra, dict):
            desc = limpiar(extra.get("descripcion") or "")
            if desc and norm(desc) not in [norm(p) for p in partes]:
                partes.append(desc)
    km = limpiar(str(item.get("km") or ""))
    if km and km not in ("0", "0.00"):
        partes.append(f"({km} km)")
    return " · ".join(partes) if partes else "Sin novedades."


def _cargar_datos_api_agvp():
    global _CACHE_API_AGVP
    if _CACHE_API_AGVP is not None:
        return _CACHE_API_AGVP

    api_headers = {
        "Accept": "application/json, text/plain, */*",
        "Referer": AGVP_VISOR_BASE + "?tipo=nacional",
    }

    raw_partes = http_get(
        AGVP_API_URL,
        extra_params={"cmd": "partes-publico", "historico": "false"},
        extra_headers=api_headers,
    )
    partes_data = json.loads(raw_partes)

    raw_tramos = http_get(
        AGVP_API_URL,
        extra_params={"cmd": "listado-tramos"},
        extra_headers=api_headers,
    )
    tramos_data = json.loads(raw_tramos)

    fecha_dt, fecha_leg = None, ""
    if isinstance(partes_data, list) and partes_data:
        fecha_dt, fecha_leg = _parsear_fecha_iso_agvp(partes_data[0].get("fecha", ""))

    por_tipo = {"Nacional": [], "Provincial": []}
    for t in tramos_data if isinstance(tramos_data, list) else []:
        pert = norm(t.get("pertenencia") or "")
        if "nacional" in pert:
            tipo_item = "Nacional"
        elif "provincial" in pert:
            tipo_item = "Provincial"
        else:
            continue

        ruta_raw = limpiar(t.get("ruta_nombre") or "")
        tramo_raw = limpiar(t.get("nombre") or t.get("tramo_nombre") or "")
        estado_raw = limpiar(t.get("estado") or t.get("estado_nombre") or "Sin Datos")
        obs_txt = _unir_observaciones_api(t)
        estado_mapeado = mapear_estado(estado_raw, obs_txt)
        calzada_extraida = _extraer_calzada(obs_txt)

        por_tipo[tipo_item].append({
            "ruta": _formatear_ruta_corta(ruta_raw, tipo_item),
            "_nro": _extraer_nro_ruta(ruta_raw),
            "tipo": tipo_item,
            "tramo": tramo_raw,
            "estado": estado_mapeado,
            "calzada": calzada_extraida,
            "observaciones": obs_txt,
        })

    _CACHE_API_AGVP = {
        "fecha_dt": fecha_dt,
        "fecha_leg": fecha_leg,
        "por_tipo": por_tipo,
        "cant_partes": len(partes_data) if isinstance(partes_data, list) else 0,
        "cant_tramos": len(tramos_data) if isinstance(tramos_data, list) else 0,
    }
    return _CACHE_API_AGVP


# ============================================================
# Orquestacion de un parte, con diagnostico
# ============================================================
def obtener_parte(tipo, urls):
    diag = [f"### {tipo}"]
    muestras = {}
    try:
        datos = _cargar_datos_api_agvp()
        filas = list(datos["por_tipo"].get(tipo, []))
        fdt = datos["fecha_dt"]
        fleg = datos["fecha_leg"]
        diag.append(
            f"- api.php: HTTP OK ({datos['cant_partes']} partes, {datos['cant_tramos']} tramos totales), "
            f"fecha {fleg or 's/f'}, {len(filas)} tramos {tipo.lower()}"
        )
        if not filas:
            diag.append(f"- **RESULTADO: 0 tramos para {tipo}** (se mantiene el parte anterior).")
            return {"filas": [], "fecha_leg": "", "origen": "-", "diag": diag, "muestras": muestras}
        return {
            "filas": filas,
            "fecha_leg": fleg,
            "origen": "api",
            "diag": diag,
            "muestras": muestras,
        }
    except Exception as e:
        diag.append(f"- api.php: ERROR {type(e).__name__}: {e}")
        diag.append(f"- **RESULTADO: 0 tramos para {tipo}** (se mantiene el parte anterior).")
        return {"filas": [], "fecha_leg": "", "origen": "-", "diag": diag, "muestras": muestras}


def _pulir_obs(f):
    """Saca de observaciones el estado de calzada repetido y prolija el texto."""
    obs = f.get("observaciones", "") or ""
    c = (f.get("calzada") or "").strip()

    if not c or c == "-":
        c = _extraer_calzada(obs)
        if c != "-":
            f["calzada"] = c

    if c and c != "-":
        variantes = {
            c,
            c.replace("-", " - "),
            c.replace("-", " "),
            c.lower(),
            c.lower().replace("-", " - "),
            c.lower().replace("-", " "),
        }
        for v in variantes:
            pat = r"\bcalzada\b\s*[:\-]?\s*" + re.escape(v) + r"\b"
            obs = re.sub(pat, " ", obs, flags=re.I)

    obs = re.sub(r"(\s*·\s*){2,}", " · ", obs)
    obs = re.sub(r"^\s*·\s*|\s*·\s*$", "", obs)
    obs = limpiar(obs).strip(" ./")
    f["observaciones"] = (obs + ".") if obs else "Sin novedades."
    return f


def curar(filas_nac, filas_prov):
    """Seleccion final: variedad de rutas (pocos tramos de cada una), en el
    orden de PRIORIDAD_RUTAS (las mas cercanas a Caleta Olivia primero).
    Ronda 1: el tramo mas cercano de cada ruta prioritaria; despues cortes y
    restricciones de cualquier ruta; luego 2da y 3ra ronda de tramos."""
    todas = [_pulir_obs(dict(f)) for f in filas_nac + filas_prov]
    if OCULTAR_SIN_DATOS:
        todas = [f for f in todas if f["estado"] in ESTADOS_SIEMPRE
                 or "sin datos" not in norm(f["observaciones"])]

    elegidas, vistas = [], set()

    def agregar(f):
        clave = (f["ruta"], norm(f["tramo"]))
        if clave in vistas or len(elegidas) >= MAX_FILAS:
            return
        vistas.add(clave)
        elegidas.append(f)

    grupos = []
    for nro in PRIORIDAD_RUTAS:
        g = [f for f in todas if f.get("_nro") == nro][:MAX_TRAMOS_POR_RUTA]
        if g:
            grupos.append(g)

    ronda = 0
    while ronda < MAX_TRAMOS_POR_RUTA and len(elegidas) < MAX_FILAS:
        for g in grupos:
            if ronda < len(g):
                agregar(g[ronda])
        if ronda == 0:
            for f in todas:
                if f["estado"] in ESTADOS_SIEMPRE:
                    agregar(f)
        ronda += 1

    for f in todas:
        if f["estado"] in ESTADOS_SIEMPRE:
            agregar(f)

    return [{k: v for k, v in f.items() if not k.startswith("_")} for f in elegidas[:MAX_FILAS]]


# ============================================================
# Titulares i24
# ============================================================
def _extraer_notas(html_txt):
    """Devuelve [(id, titulo)] EN EL ORDEN en que aparecen en la pagina
    (el orden de la portada = el orden editorial). Dedup por id, y ante
    titulos repetidos se queda con el mas largo."""
    soup = BeautifulSoup(html_txt, "lxml")
    orden, titulos = [], {}
    for a in soup.select('a[href*="/contenido/"]'):
        m = re.search(r"/contenido/(\d+)", a.get("href", ""))
        if not m:
            continue
        cid = int(m.group(1))
        titulo = limpiar(a.get_text())
        if len(titulo) < 25:
            continue
        if cid not in titulos:
            orden.append(cid)
        if len(titulo) > len(titulos.get(cid, "")):
            titulos[cid] = titulo
    return [(cid, titulos[cid]) for cid in orden]


def _avisos_google_news():
    """Respaldo: ultimas notas de i24 indexadas por Google News (RSS)."""
    from email.utils import parsedate_to_datetime
    try:
        txt = http_get(I24_GNEWS)
        soup = BeautifulSoup(txt, "xml")
        items = []
        epoca = datetime(1970, 1, 1, tzinfo=timezone.utc)
        for it in soup.find_all("item"):
            titulo = limpiar(it.title.get_text() if it.title else "")
            titulo = re.sub(r"\s*[-|]\s*i24(\.com\.ar)?\s*$", "", titulo, flags=re.I)
            dt = None
            try:
                if it.pubDate:
                    dt = parsedate_to_datetime(it.pubDate.get_text())
            except Exception:
                dt = None
            if len(titulo) >= 25:
                items.append((dt or epoca, titulo))
        items.sort(key=lambda x: x[0], reverse=True)
        DIAG_I24.append(f"- respaldo Google News: OK, {len(items)} notas")
        return [tt for _, tt in items[:AVISOS_VENTANA]]
    except Exception as e:
        DIAG_I24.append(f"- respaldo Google News: ERROR {type(e).__name__}: {e}")
        return []


def _titulo_con_fecha_vieja(titulo, ahora):
    """True si el titulo menciona una fecha de dias ANTERIORES (noticia vieja).
    Detecta '5 de agosto', '05/08', '5-8'. Solo descarta fechas de los ultimos
    6 dias que no sean hoy (las fechas historicas/lejanas no cuentan)."""
    n = norm(titulo)
    fechas = []
    for m in re.finditer(r"\b(\d{1,2})\s+de\s+([a-z]+)", n):
        mes = MESES.get(m.group(2))
        if mes:
            fechas.append((int(m.group(1)), mes))
    for m in re.finditer(r"\b(\d{1,2})[/-](\d{1,2})\b", n):
        d, mo = int(m.group(1)), int(m.group(2))
        if 1 <= mo <= 12:
            fechas.append((d, mo))
    for dia, mes in fechas:
        try:
            f = datetime(ahora.year, mes, dia, tzinfo=TZ_AR).date()
        except ValueError:
            continue
        dif = (ahora.date() - f).days
        if 1 <= dif <= 6:
            return True
    return False


def obtener_avisos():
    """Junta las notas mas nuevas de i24 (portada + secciones, con reintentos).
    Si i24 no responde desde la nube, usa Google News como respaldo.
    Deja diagnostico en DIAG_I24 (se ve en el resumen del run)."""
    DIAG_I24.clear()
    DIAG_I24.append(f"- llave I24_TOKEN: {'configurada' if I24_TOKEN else 'NO configurada'}")
    AVISOS_INFO["max_id"] = 0
    notas, portada_orden = {}, []
    urls = [I24_URL] + [I24_URL + s for s in I24_SECCIONES]
    for url in urls:
        err = ""
        for _ in (1, 2):                 # 2 intentos por pagina
            try:
                nuevas = _extraer_notas(http_get(url))
                if url == I24_URL and not portada_orden:
                    portada_orden = nuevas
                for cid, tt in nuevas:
                    if cid not in notas or len(tt) > len(notas[cid]):
                        notas[cid] = tt
                DIAG_I24.append(f"- {url}: OK, {len(nuevas)} notas")
                err = ""
                break
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                time.sleep(3)
        if err:
            DIAG_I24.append(f"- {url}: ERROR {err}")

    if notas:
        AVISOS_INFO["max_id"] = max(notas)
        destacadas = [tt for _, tt in portada_orden[:PORTADA_PRIMERAS]]
        resto = [notas[i] for i in sorted(notas, reverse=True) if notas[i] not in destacadas]
        ventana = (destacadas + resto)[:AVISOS_VENTANA + PORTADA_PRIMERAS]
        DIAG_I24.append(f"- {len(notas)} notas unicas; id mas nuevo: {AVISOS_INFO['max_id']}; "
                        f"portada (orden editorial): {[c for c, _ in portada_orden[:PORTADA_PRIMERAS]]}")
    elif USAR_GOOGLE_NEWS:
        ventana = _avisos_google_news()
    else:
        DIAG_I24.append("- i24 sin acceso y respaldo Google News APAGADO: sale la publicidad institucional")
        ventana = []
    if not ventana:
        return []

    def es_local(tt):
        n = norm(tt)
        return any(k in n for k in LOCALES)

    if PRIORIZAR_LOCALES:
        ventana = [tt for tt in ventana if es_local(tt)] + [tt for tt in ventana if not es_local(tt)]

    ahora = datetime.now(TZ_AR)
    orden, vistas_t, viejas = [], set(), 0
    for tt in ventana:
        if norm(tt) in vistas_t:
            continue
        vistas_t.add(norm(tt))
        if _titulo_con_fecha_vieja(tt, ahora):
            viejas += 1
            continue
        orden.append(tt)
        if len(orden) >= CANT_AVISOS:
            break
    if viejas:
        DIAG_I24.append(f"- descartadas por fecha vieja en el titulo: {viejas}")
    return orden


# ============================================================
# Resumen / diagnostico (resumen.md -> se ve en Actions)
# ============================================================
def escribir_resumen(partes, salida, rutas_ok, avisos_ok):
    L = []
    L.append(f"**Corrida del robot:** {salida['actualizado']}  ")
    L.append("")
    if rutas_ok:
        L.append("## ✅ Rutas actualizadas")
        L.append(f"**Parte Vialidad:** Nacional {salida['fecha_parte_nacional']} · "
                 f"Provincial {salida['fecha_parte_provincial']}  ")
    else:
        L.append("## ⚠️ Rutas NO actualizadas (se mantiene el parte anterior)")
        L.append("No se pudo obtener/parsear el parte de Vialidad; la grafica sigue con el ultimo dato bueno.")
    L.append("")
    if salida["filas"]:
        L.append("| Ruta | Tramo | Estado |")
        L.append("|---|---|---|")
        for f in salida["filas"]:
            L.append(f"| {f['ruta']} | {f['tramo']} | {f['estado']} |")
    L.append("")
    if avisos_ok:
        L.append(f"## ✅ Titulares i24 actualizados ({len(salida['avisos'])})")
    else:
        L.append("## ⚠️ Sin acceso a i24: el ticker lleva la publicidad institucional")
    for a in salida["avisos"]:
        L.append(f"- {a}")
    L.append("")
    L.append("---")
    L.append("## Diagnostico tecnico")
    for tipo in ("Nacional", "Provincial"):
        p = partes.get(tipo, {})
        L.extend(p.get("diag", [f"### {tipo}", "- (sin datos)"]))
        m = p.get("muestras", {})
        if m.get("estructura_htm"):
            L.append("")
            L.append(f"<details><summary>Estructura HTML {tipo} (primeras filas, celda por celda)</summary>")
            L.append("")
            L.append("```")
            for i, celdas in enumerate(m["estructura_htm"]):
                L.append(f"[{i}] " + " | ".join(celdas))
            L.append("```")
            L.append("</details>")
        if m.get("muestra_pdf"):
            L.append("")
            L.append(f"<details><summary>Muestra PDF {tipo} (texto extraido)</summary>")
            L.append("")
            L.append("```")
            L.append(m["muestra_pdf"])
            L.append("```")
            L.append("</details>")
    L.append("")
    L.append("### Titulares i24 (diagnostico)")
    L.extend(DIAG_I24 or ["- (sin diagnostico)"])
    with open("resumen.md", "w", encoding="utf-8") as f:
        f.write("\n".join(L))


# ============================================================
# Main (nunca falla el workflow salvo bug real)
# ============================================================
def main():
    partes = {tipo: obtener_parte(tipo, urls) for tipo, urls in FUENTES.items()}
    filas = curar(partes["Nacional"]["filas"], partes["Provincial"]["filas"])
    avisos = obtener_avisos()

    try:
        with open("parte.json", encoding="utf-8") as f:
            previo = json.load(f)
    except Exception:
        previo = {}

    rutas_ok = bool(filas)
    avisos_ok = bool(avisos)

    if not rutas_ok:
        filas = previo.get("filas", [])
    if not avisos_ok:
        avisos = list(PUBLICIDAD_I24)

    prev_max = previo.get("avisos_max_id", 0) or 0
    avisos_max_id = AVISOS_INFO["max_id"] or prev_max
    if avisos_ok and AVISOS_INFO["max_id"] and prev_max and AVISOS_INFO["max_id"] < prev_max:
        avisos = previo.get("avisos", avisos)
        avisos_max_id = prev_max
        DIAG_I24.append(f"- CACHE VIEJO: id mas nuevo {AVISOS_INFO['max_id']} < {prev_max} ya publicado; "
                        "se mantienen los titulares anteriores")

    ahora = datetime.now(TZ_AR)
    salida = {
        "actualizado": ahora.strftime("%d/%m/%Y %H:%M"),
        "fecha_parte_nacional": (partes["Nacional"]["fecha_leg"]
                                 if rutas_ok and partes["Nacional"]["fecha_leg"]
                                 else previo.get("fecha_parte_nacional", "")),
        "fecha_parte_provincial": (partes["Provincial"]["fecha_leg"]
                                   if rutas_ok and partes["Provincial"]["fecha_leg"]
                                   else previo.get("fecha_parte_provincial", "")),
        "fuente_nacional": partes["Nacional"]["origen"] if rutas_ok else previo.get("fuente_nacional", "-"),
        "fuente_provincial": partes["Provincial"]["origen"] if rutas_ok else previo.get("fuente_provincial", "-"),
        "filas": filas,
        "avisos": avisos,
        "avisos_max_id": avisos_max_id,
    }
    if filas or avisos:
        with open("parte.json", "w", encoding="utf-8") as f:
            json.dump(salida, f, ensure_ascii=False, indent=2)
    escribir_resumen(partes, salida, rutas_ok, avisos_ok)
    print(f"rutas: {'nuevas' if rutas_ok else 'se mantienen'} ({len(filas)}) | "
          f"titulares: {'nuevos' if avisos_ok else 'se mantienen'} ({len(avisos)})")


if __name__ == "__main__":
    main()
