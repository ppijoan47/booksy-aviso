#!/usr/bin/env python3
"""Avisador de huecos libres en Booksy: Daniel Caceres (Las Rozas de Madrid).

Uso:
  python booksy_avisador.py capturar   (1 vez: aprende como pide Booksy los huecos)
  python booksy_avisador.py probar     (comprueba que todo funciona)
  python booksy_avisador.py vigilar    (vigila y avisa por Telegram)
  python booksy_avisador.py unavez     (una sola revision; para GitHub Actions)
"""
import json
import os
import random
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ============ CONFIGURA ESTAS DOS LINEAS ============
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "PEGA_AQUI_EL_TOKEN")
CHAT_ID = os.environ.get("CHAT_ID", "PEGA_AQUI_TU_CHAT_ID")
# ====================================================

NEGOCIO_URL = "https://booksy.com/es-es/2961_daniel-caceres_barberia_52988_las-rozas-de-madrid"
FECHA_FIN = date(2026, 12, 29)   # ultimo dia a vigilar (incluido)
INTERVALO_SEG = 180              # cada cuanto revisar (3 min)

BASE = Path(__file__).resolve().parent
CAPTURA = BASE / "captura.json"
ESTADO = BASE / "estado.json"
FALLO = BASE / "fallo.txt"

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
HORA_RE = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}[T ])?(\d{1,2}:\d{2})(?::\d{2})?(?:[.,]\d+)?$"
)
CLAVES_URL = ("time_slot", "timeslot", "availab", "slots")
HEADERS_EXCLUIDOS = {"host", "content-length", "accept-encoding", "connection"}


# ---------- utilidades ----------
def extraer_huecos(nodo):
    """Devuelve todas las horas HH:MM que aparecen en un JSON."""
    res = []
    if isinstance(nodo, dict):
        for v in nodo.values():
            res += extraer_huecos(v)
    elif isinstance(nodo, list):
        for v in nodo:
            res += extraer_huecos(v)
    elif isinstance(nodo, str):
        m = HORA_RE.match(nodo.strip())
        if m:
            res.append(m.group(1).zfill(5))
    return res


def ahora_madrid():
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Europe/Madrid"))
    except Exception:
        return datetime.now()


MOSTRAR_DEBUG = False  # anade al aviso un trozo de la respuesta de Booksy (para afinar)
DETALLES = {}
DEBUG = {}
GENERICAS = {"timeslots", "time_slots", "slots", "data", "result", "results", "items"}


def extraer_detalle(nodo, ruta=None, res=None, en_lista=False):
    """Devuelve {hora: texto} con los datos que acompanan a cada hora (peluquero, etc.)."""
    if res is None:
        res = {}
    ruta = ruta or []
    if isinstance(nodo, dict):
        for k, v in nodo.items():
            extraer_detalle(v, ruta + [(str(k), nodo)], res)
    elif isinstance(nodo, list):
        for v in nodo:
            extraer_detalle(v, ruta, res, True)
    elif isinstance(nodo, str):
        m = HORA_RE.match(nodo.strip())
        if not m:
            return res
        h = m.group(1).zfill(5)
        datos = []
        if ruta and en_lista:
            for k, _ in ruta:
                if not DATE_RE.fullmatch(k) and k.lower() not in GENERICAS:
                    datos.append(f"clave={k}")
        elif ruta:
            clave, padre = ruta[-1]
            for k, v in padre.items():
                if k == clave or isinstance(v, (dict, list)) or v is None:
                    continue
                sv = str(v)
                if DATE_RE.search(sv) or HORA_RE.match(sv.strip()):
                    continue
                datos.append(f"{k}={sv}")
            for k, _ in ruta[:-1]:
                if not DATE_RE.fullmatch(k) and k.lower() not in GENERICAS:
                    datos.append(f"clave={k}")
        res.setdefault(h, [])
        for d in datos:
            if d not in res[h]:
                res[h].append(d)
    return res


def firma(metodo, url, body):
    return DATE_RE.sub("DATE", f"{metodo}|{url}|{body or ''}")


def telegram(texto):
    r = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
        data={"chat_id": CHAT_ID, "text": texto[:3900], "disable_web_page_preview": "true"},
        timeout=20,
    )
    if r.status_code != 200:
        raise RuntimeError(f"Telegram devolvio {r.status_code}: {r.text[:200]}")


def comprobar_config():
    if "PEGA_AQUI" in TELEGRAM_TOKEN or "PEGA_AQUI" in CHAT_ID:
        sys.exit("ERROR: edita TELEGRAM_TOKEN y CHAT_ID al principio del script.")


def cargar_plantillas():
    if not CAPTURA.exists():
        sys.exit("ERROR: falta captura.json. Ejecuta primero: python booksy_avisador.py capturar")
    plantillas = json.loads(CAPTURA.read_text(encoding="utf-8"))
    if not plantillas:
        sys.exit("ERROR: captura.json esta vacio. Repite el paso 'capturar'.")
    # Nos quedamos solo con las peticiones de horarios (time_slots), que son las utiles.
    horarios = [
        p
        for p in plantillas
        if re.search(r"time_?slots?", p["url"].lower()) and "change" not in p["url"].lower()
    ]
    base = horarios or plantillas
    con_nombre = [p for p in base if p.get("peluquero")]
    return con_nombre or base


# ---------- modo capturar ----------
def capturar():
    from playwright.sync_api import sync_playwright

    nombre = " ".join(sys.argv[2:]).strip() or None
    plantillas = {}
    if CAPTURA.exists():
        for t in json.loads(CAPTURA.read_text(encoding="utf-8")):
            plantillas[firma(t["method"], t["url"], t["body"])] = t
    if nombre:
        print(f"Capturando para el peluquero: {nombre}")

    def on_response(resp):
        try:
            url = resp.url
            req = resp.request
            if req.method not in ("GET", "POST"):
                return
            if not any(k in url.lower() for k in CLAVES_URL):
                return
            if resp.status != 200:
                return
            data = resp.json()
            body = req.post_data
            headers = {
                k: v
                for k, v in req.all_headers().items()
                if k.lower() not in HEADERS_EXCLUIDOS and not k.startswith(":")
            }
            n = len(set(extraer_huecos(data)))
            nueva = {
                "method": req.method,
                "url": url,
                "body": body,
                "headers": headers,
            }
            if nombre:
                nueva["peluquero"] = nombre
            plantillas[firma(req.method, url, body)] = nueva
            print(f"  capturada: {req.method} {url[:90]}  ({n} horas en la respuesta)")
        except Exception as e:
            print(f"  (aviso al capturar: {e})")

    print("Se abre un navegador. Sigue los pasos de las instrucciones.")
    print("Cuando termines, CIERRA la ventana del navegador.")
    with sync_playwright() as p:
        nav = p.chromium.launch(headless=False)
        ctx = nav.new_context(locale="es-ES")
        ctx.on("response", on_response)
        page = ctx.new_page()
        page.goto(NEGOCIO_URL)
        while nav.is_connected():
            try:
                page.wait_for_timeout(500)
            except Exception:
                try:
                    ctx.pages[0].wait_for_timeout(500)
                except Exception:
                    break

    if not plantillas:
        print("No se capturo ninguna peticion de huecos. Repite y asegurate de llegar")
        print("a ver el calendario con dias y horas, y de cambiar de dia una vez.")
        return
    CAPTURA.write_text(json.dumps(list(plantillas.values()), ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"OK: guardadas {len(plantillas)} peticion(es) en captura.json")


# ---------- consulta ----------
def consultar_dia(plantilla, dia):
    ds = dia.isoformat()
    url = DATE_RE.sub(ds, plantilla["url"])
    body = DATE_RE.sub(ds, plantilla["body"]) if plantilla["body"] else None
    for intento in range(2):  # un reintento ante fallos puntuales
        try:
            r = requests.request(
                plantilla["method"],
                url,
                headers=plantilla["headers"],
                data=body.encode("utf-8") if body else None,
                timeout=20,
            )
        except requests.RequestException:
            if intento == 1:
                raise
            time.sleep(5)
            continue
        if intento == 0 and (r.status_code in (401, 403, 429) or r.status_code >= 500):
            time.sleep(5)
            continue
        break
    if r.status_code in (401, 403):
        raise PermissionError(
            f"Booksy rechazo la peticion ({r.status_code}). Hay que repetir 'capturar'."
        )
    if r.status_code in (400, 404, 422):
        return None  # esta peticion no sirve para este dia
    r.raise_for_status()
    data = r.json()
    det = extraer_detalle(data)
    if det:
        DEBUG[ds] = json.dumps(data, ensure_ascii=False, separators=(",", ":"))[:350]
    return {h: plantilla.get("peluquero", "") for h in det}


def revisar(resumen=False):
    plantillas = cargar_plantillas()
    t = ahora_madrid()
    hoy = t.date()
    ahora = t.strftime("%H:%M")
    encontrados = set()
    DETALLES.clear()
    DEBUG.clear()
    ok = [0] * len(plantillas)
    mal = [0] * len(plantillas)
    for n in range((FECHA_FIN - hoy).days + 1):
        dia = hoy + timedelta(days=n)
        for i, pl in enumerate(plantillas):
            horas = consultar_dia(pl, dia)
            if horas is None:
                mal[i] += 1
                continue
            ok[i] += 1
            for h, detalle in horas.items():
                if dia == hoy and h <= ahora:
                    continue
                clave = f"{dia.isoformat()} {h}"
                encontrados.add(clave)
                if detalle:
                    nombres = set(DETALLES.get(clave, "").split(", ")) - {""}
                    nombres.add(detalle)
                    DETALLES[clave] = ", ".join(sorted(nombres))
        time.sleep(1)
    if resumen:
        print("Resumen por peticion (dias aceptados / dias rechazados):")
        for i, pl in enumerate(plantillas):
            print(f"  {i + 1}. {pl['method']} ...{pl['url'][-40:]}  ->  {ok[i]} / {mal[i]}")
    if not any(ok):
        raise PermissionError(
            "Booksy rechazo todas las peticiones (400). Repite 'capturar' y llega hasta "
            "ver las horas de un dia."
        )
    return encontrados


def formato(huecos):
    por_dia = {}
    for s in sorted(huecos):
        d, h = s.split(" ")
        por_dia.setdefault(d, []).append((h, DETALLES.get(s)))
    lineas = ["🔔 Hueco libre en Daniel Caceres"]
    for d, hs in por_dia.items():
        f = datetime.strptime(d, "%Y-%m-%d").strftime("%d/%m")
        texto = ", ".join(f"{h} ({det})" if det else h for h, det in hs)
        lineas.append(f"{f}: {texto}")
    lineas.append(NEGOCIO_URL)
    if MOSTRAR_DEBUG:
        for d in por_dia:
            if d in DEBUG:
                lineas.append(f"datos {d}: {DEBUG[d]}")
                break
    return "\n".join(lineas)


def cargar_estado():
    if ESTADO.exists():
        try:
            return set(json.loads(ESTADO.read_text(encoding="utf-8")))
        except Exception:
            return set()
    return set()


def guardar_estado(huecos):
    ESTADO.write_text(json.dumps(sorted(huecos)), encoding="utf-8")


# ---------- modo diagnostico ----------
def _sustituir_rango(texto, ini, fin):
    """Primera fecha -> ini, segunda (y siguientes) -> fin."""
    if not texto:
        return texto
    cuenta = {"n": 0}

    def f(_m):
        cuenta["n"] += 1
        return ini if cuenta["n"] == 1 else fin

    return DATE_RE.sub(f, texto)


def diagnostico():
    """Muestra que envia el script y que responde Booksy (sin datos personales)."""
    if not CAPTURA.exists():
        sys.exit("ERROR: falta captura.json. Ejecuta primero 'capturar'.")
    todas = json.loads(CAPTURA.read_text(encoding="utf-8"))
    utiles = [
        p for p in todas
        if re.search(r"timeslots?|time_slots?|booking_available", p["url"].lower())
        and "change" not in p["url"].lower()
    ]
    ini = (date.today() + timedelta(days=1)).isoformat()
    fin = FECHA_FIN.isoformat()
    for i, pl in enumerate(utiles, 1):
        url = _sustituir_rango(pl["url"], ini, fin)
        body = _sustituir_rango(pl["body"], ini, fin)
        r = requests.request(
            pl["method"], url, headers=pl["headers"],
            data=body.encode("utf-8") if body else None, timeout=20,
        )
        print(f"\n=== peticion {i} | {pl['method']} ...{url[-60:]} | estado {r.status_code}")
        print("ENVIADO :", (body or "(sin cuerpo)")[:300])
        print("RESPUESTA:", r.text[:900])


# ---------- modos probar / vigilar ----------
def probar():
    comprobar_config()
    huecos = revisar(resumen=True)
    print(f"Huecos encontrados hasta el {FECHA_FIN}: {len(huecos)}")
    for s in sorted(huecos)[:40]:
        print("  ", s)
    telegram("✅ Prueba OK: el script puede leer Booksy y escribirte por Telegram.")
    print("Mensaje de prueba enviado a Telegram. Compara los huecos con la app de Booksy.")


def vigilar():
    comprobar_config()
    cargar_plantillas()
    telegram(f"👀 Vigilancia iniciada en Daniel Caceres hasta el {FECHA_FIN.strftime('%d/%m')}.")
    fallos = 0
    avisado = False
    while True:
        if date.today() > FECHA_FIN:
            try:
                telegram("Fin de la vigilancia (pasada la fecha limite).")
            except Exception:
                pass
            break
        try:
            actuales = revisar()
            nuevos = actuales - cargar_estado()
            if nuevos:
                telegram(formato(nuevos))
                print(datetime.now().strftime("%H:%M"), "aviso enviado:", len(nuevos), "huecos")
            else:
                print(datetime.now().strftime("%H:%M"), "sin novedades")
            guardar_estado(actuales)
            fallos = 0
            avisado = False
        except Exception as e:
            fallos += 1
            print(datetime.now().strftime("%H:%M"), "error:", e)
            if fallos >= 3 and not avisado:
                try:
                    telegram(f"⚠️ El script falla ({e}). Revisalo o repite 'capturar'.")
                    avisado = True
                except Exception:
                    pass
        time.sleep(INTERVALO_SEG + random.randint(0, 20))


# ---------- modo unavez (GitHub Actions) ----------
def leer_fallos():
    try:
        return int(FALLO.read_text().strip())
    except Exception:
        return 0


def unavez():
    comprobar_config()
    if ahora_madrid().date() > FECHA_FIN:
        print("Fuera de fecha: nada que vigilar.")
        return
    raw = os.environ.get("CAPTURA_JSON")
    if raw:
        CAPTURA.write_text(raw, encoding="utf-8")
    manual = os.environ.get("MANUAL") == "true"
    try:
        actuales = revisar()
    except Exception as e:
        n = leer_fallos() + 1
        FALLO.write_text(str(n))
        print("error en la revision:", type(e).__name__, "| seguidos:", n)
        # Avisa al 3.o fallo seguido (unos 15 min) y luego cada 24 (unas 2 h)
        if n == 3 or (n > 3 and n % 24 == 0):
            try:
                telegram(f"⚠️ La vigilancia en la nube lleva {n} fallos seguidos: {e}. Si sigue asi, repite 'capturar' y actualiza el secreto CAPTURA_JSON.")
            except Exception:
                print("no se pudo avisar por Telegram")
        return
    n = leer_fallos()
    if FALLO.exists():
        FALLO.unlink()
    if n >= 3:
        telegram("✅ La vigilancia en la nube vuelve a funcionar.")
    nuevos = actuales - cargar_estado()
    if nuevos:
        telegram(formato(nuevos))
        print("aviso enviado:", len(nuevos), "huecos")
    else:
        print("sin novedades")
    guardar_estado(actuales)
    if manual:
        telegram(f"☁️ Prueba en la nube OK. Huecos ahora mismo: {len(actuales)}.")


def uso():
    print(__doc__)


if __name__ == "__main__":
    modo = sys.argv[1] if len(sys.argv) > 1 else ""
    {"capturar": capturar, "probar": probar, "vigilar": vigilar, "diagnostico": diagnostico, "unavez": unavez}.get(modo, uso)()
