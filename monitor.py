#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Monitor de entradas RC Celta -> Telegram

Vigila https://rccelta.es/entradas/ y avisa por Telegram en cuanto el botón
"Comprar entradas" del partido elegido aparece (o desaparece / cambia de URL).

Uso:
  python3 monitor.py --once                 # una sola comprobación y salir
  python3 monitor.py --test                 # enviar mensaje de prueba a Telegram
  python3 monitor.py                        # bucle infinito (monitorización)
  python3 monitor.py --interval 30          # comprobar cada 30 s
  python3 monitor.py --jornada "Jornada 18" --fecha "03/01/2027"

Config por variables de entorno (o flags):
  TG_BOT_TOKEN   token de Telegram (obligatorio para avisar)
  TG_CHAT_ID     chat id de Telegram (opcional: si no está, se descubre
                 de los últimos mensajes enviados al bot)
"""

import argparse
import gzip
import html as html_lib
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

PAGE_URL = "https://rccelta.es/entradas/"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
DEFAULT_STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")

# ---------------------------------------------------------------- utilidades

def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def fetch_page() -> str:
    """Descarga la página con parámetro anti-caché para siempre verla fresca."""
    url = f"{PAGE_URL}?cb={int(time.time() * 1000)}"
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return raw.decode("utf-8", "replace")


def parse_matches(page_html: str):
    """Extrae la lista de partidos del atributo :secciones-principales de Vue."""
    m = re.search(r':secciones-principales="', page_html)
    if not m:
        raise RuntimeError("No se encontró el bloque de entradas (¿ha cambiado la web?)")
    start = m.end()
    end = page_html.find('"', start)  # las comillas internas van escapadas como &quot;
    if end == -1:
        raise RuntimeError("Bloque de entradas mal formado")
    data = json.loads(html_lib.unescape(page_html[start:end]))

    matches = []
    for sec in data:
        for el in sec.get("elementos", []):
            btn = el.get("boton") or {}
            buttons = btn.get("botones") if isinstance(btn.get("botones"), list) else []
            buy = [
                b for b in buttons
                if "oneboxtds" in (b.get("url") or "").lower()
                and "compr" in (b.get("label") or "").lower()
            ]
            matches.append({
                "section": sec.get("nombre_seccion") or "",
                "fecha": el.get("fecha_hora_partido") or "",
                "jornada": el.get("jornada") or "",
                "avisame": bool(btn.get("habilitar_avisame")),
                "on_sale": bool(buy),
                "url": buy[0].get("url") if buy else None,
                "buttons": [(b.get("label"), b.get("url")) for b in buttons],
            })
    return matches


def find_match(matches, jornada: str, fecha: str, section: str = "PRIMER EQUIPO"):
    """Localiza el partido por jornada (+fecha opcional) dentro de la sección."""
    cand = [m for m in matches
            if m["section"] == section
            and (not jornada or m["jornada"].lower() == jornada.lower())
            and (not fecha or m["fecha"].startswith(fecha))]
    if not cand:
        # si falla la sección, busca en toda la página
        cand = [m for m in matches
                if (not jornada or m["jornada"].lower() == jornada.lower())
                and (not fecha or m["fecha"].startswith(fecha))]
    return cand[0] if cand else None

# ----------------------------------------------------------------- telegram

def tg_api(token: str, method: str, params: dict) -> dict:
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                 data=data)
    with urllib.request.urlopen(req, timeout=30) as resp:
        out = json.load(resp)
    if not out.get("ok"):
        raise RuntimeError(f"Telegram {method} error: {out.get('description')}")
    return out


def tg_discover_chat(token: str) -> str:
    """Toma el chat id del último mensaje que el usuario le haya mandado al bot."""
    out = tg_api(token, "getUpdates", {"timeout": 0})
    chat_id = None
    for r in out.get("result", []):
        for key in ("message", "edited_message", "channel_post"):
            if key in r and r[key].get("chat", {}).get("id"):
                chat_id = r[key]["chat"]["id"]
    return str(chat_id) if chat_id else ""


def tg_send(token: str, chat_id: str, text: str) -> None:
    tg_api(token, "sendMessage", {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "false",
    })

# ------------------------------------------------------------------- estado

def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

# -------------------------------------------------------------------- main

def check(args, state: dict, notify: bool) -> dict:
    page = fetch_page()
    matches = parse_matches(page)
    m = find_match(matches, args.jornada, args.fecha, args.section)
    if m is None:
        raise RuntimeError(f"No encontré el partido {args.jornada!r} {args.fecha!r}")

    key = f"{args.section}|{args.jornada}|{args.fecha}"
    prev = state.get(key, {})
    now = {"on_sale": m["on_sale"], "url": m["url"],
           "checked": datetime.now().isoformat(timespec="seconds")}

    label = (f"{m['fecha'] or 'fecha pendiente'} · {m['jornada']}")
    if not prev:
        log(f"Estado inicial de {label}: "
            f"{'EN VENTA -> ' + (m['url'] or '') if m['on_sale'] else 'sin entradas a la venta'}")
    else:
        log(f"{label}: {'EN VENTA' if m['on_sale'] else 'sin entradas a la venta'}")

    if notify and args.token and (not prev or prev.get("on_sale") != m["on_sale"]
                                  or prev.get("url") != m["url"]):
        if m["on_sale"] and not prev.get("on_sale"):
            text = (f"🚨 <b>¡ENTRADAS A LA VENTA!</b>\n"
                    f"Celta – RC Deportivo\n"
                    f"{label}\n\n"
                    f"👉 <a href=\"{m['url']}\">COMPRA AHORA</a>")
            _send(args, text)
        elif m["on_sale"] and prev.get("on_sale") and prev.get("url") != m["url"]:
            text = (f"🔄 <b>Nuevo enlace/lote de entradas</b>\n"
                    f"Celta – RC Deportivo · {label}\n\n"
                    f"👉 <a href=\"{m['url']}\">COMPRA AHORA</a>")
            _send(args, text)
        elif not m["on_sale"] and prev.get("on_sale"):
            text = (f"⚪ <b>Entradas agotadas / retiradas</b>\n"
                    f"Celta – RC Deportivo · {label}\n\n"
                    f"Sigo vigilando por si reaparecen.")
            _send(args, text)

    if args.chat_id:
        state["_chat_id"] = args.chat_id  # recuerda el chat entre ejecuciones (CI)
    state[key] = now
    return state


def _send(args, text: str) -> None:
    chat_id = args.chat_id or tg_discover_chat(args.token)
    if not chat_id:
        raise RuntimeError("No encuentro tu chat id: manda un mensaje a tu bot en "
                          "Telegram y vuelve a lanzar el monitor")
    args.chat_id = chat_id  # recuerda para los siguientes avisos
    tg_send(args.token, chat_id, text)
    log(f"Aviso enviado a Telegram (chat {chat_id})")


def main():
    p = argparse.ArgumentParser(description="Monitor de entradas Celta -> Telegram")
    p.add_argument("--jornada", default=os.environ.get("MATCH_JORNADA", "Jornada 18"))
    p.add_argument("--fecha", default=os.environ.get("MATCH_FECHA", "03/01/2027"))
    p.add_argument("--section", default="PRIMER EQUIPO")
    p.add_argument("--interval", type=int,
                   default=int(os.environ.get("POLL_INTERVAL", "60")))
    p.add_argument("--token", default=os.environ.get("TG_BOT_TOKEN", ""))
    p.add_argument("--chat-id", default=os.environ.get("TG_CHAT_ID", ""))
    p.add_argument("--state", default=DEFAULT_STATE)
    p.add_argument("--once", action="store_true", help="una sola comprobación")
    p.add_argument("--test", action="store_true", help="mensaje de prueba y salir")
    args = p.parse_args()

    if args.test:
        if not args.token:
            sys.exit("Falta TG_BOT_TOKEN (o --token)")
        chat_id = args.chat_id or tg_discover_chat(args.token)
        if not chat_id:
            sys.exit("No hay mensajes del bot: mándale primero un hola en Telegram")
        tg_send(args.token, chat_id,
                "✅ <b>Monitor de entradas Celta funcionando</b>\n"
                f"Vigilo: {args.jornada} · {args.fecha}\n"
                "Te escribiré en cuanto salgan a la venta.")
        log(f"Mensaje de prueba enviado a {chat_id}")
        return

    log(f"Monitor arrancado → {args.jornada} · {args.fecha or 'cualquier fecha'} "
        f"| cada {args.interval}s | aviso Telegram: {'sí' if args.token else 'NO (dry-run)'}")
    state = load_state(args.state)
    if not args.chat_id:
        args.chat_id = state.get("_chat_id", "")

    failed = False
    while True:
        t0 = time.time()
        try:
            state = check(args, state, notify=True)
            save_state(args.state, state)
        except (urllib.error.URLError, urllib.error.HTTPError, OSError) as e:
            log(f"ERROR de red: {e}")
            failed = True
        except Exception as e:  # noqa: BLE001 - el monitor no debe morirse
            log(f"ERROR: {e}")
            failed = True
        if args.once:
            sys.exit(1 if failed else 0)
        sleep = args.interval - (time.time() - t0) + random.uniform(1, 5)
        time.sleep(max(3, sleep))


if __name__ == "__main__":
    main()
