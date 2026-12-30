"""Time Machine - Bot de análisis intradía para GitHub Actions. Solo avisa: NO envía órdenes.

Probar:     python time_machine.py --demo
Una pasada: python time_machine.py --once
Revisar:    python time_machine.py --revisar
"""
import csv
import json
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import requests

SIMBOLOS = ["SPY", "QQQ", "AAPL", "NVDA", "TSLA", "AMD"]
CADA_SEGUNDOS = 60
COOLDOWN_MIN = 15
BLOQUE_VELAS = 6          # bloques de 30 min
SIMULACIONES = 10_000
TOP = 3
RANKING_CADA_MIN = 15
HORA_LIMITE = (15, 15)    # deja de emitir alertas después de las 15:15 NY
REGISTRO = "registro.csv"
ESTADO_FILE = "estado.json"
CAMPOS = ["fecha", "hora", "simbolo", "lado", "entrada", "stop", "objetivo", "prob_objetivo", "prob_stop"]
NY = ZoneInfo("America/New_York")
DATA = "https://data.alpaca.markets"
RELOJ = "https://paper-api.alpaca.markets/v2/clock"


def api(url, **params):
    h = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
         "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}
    r = requests.get(url, headers=h, params=params, timeout=20)
    r.raise_for_status()
    return r.json()


def descargar(simbolos, marco, inicio, **extra):
    """Velas en hora de Nueva York, solo horario regular. {símbolo: DataFrame}"""
    params = dict(symbols=",".join(simbolos), timeframe=marco, feed="iex",
                  limit=10000, start=inicio, **extra)
    filas = {}
    while True:
        j = api(f"{DATA}/v2/stocks/bars", **params)
        for s, barras in (j.get("bars") or {}).items():
            filas.setdefault(s, []).extend(barras)
        if not j.get("next_page_token"):
            break
        params["page_token"] = j["next_page_token"]
    salida = {}
    for s, barras in filas.items():
        if not barras:
            continue
        df = pd.DataFrame(barras)
        df["t"] = pd.to_datetime(df["t"], utc=True).dt.tz_convert(NY)
        hora = df.t.dt.strftime("%H:%M")
        salida[s] = df[(hora >= "09:30") & (hora < "16:00")].reset_index(drop=True)
    return salida


def velas_de_hoy():
    ahora = datetime.now(NY)
    inicio = ahora.replace(hour=9, minute=30, second=0, microsecond=0).isoformat()
    limite = ahora - timedelta(minutes=1)
    return {s: df[df.t <= limite] for s, df in descargar(SIMBOLOS, "1Min", inicio).items()}


def descargar_historiales():
    hoy = datetime.now(NY).date()
    todo = descargar(SIMBOLOS, "5Min", (hoy - timedelta(days=100)).isoformat(), adjustment="split")
    salida = {}
    for s, df in todo.items():
        df = df[df.t.dt.date < hoy]
        dias = sorted(df.t.dt.date.unique())[-60:]
        salida[s] = df[df.t.dt.date.isin(dias)].reset_index(drop=True)
    return salida


def preparar(hist):
    """Calcula el stop dinámico y los bloques de cada horario."""
    if hist.empty or hist.t.dt.date.nunique() < 20:
        return None
    bloques, rangos = {}, []
    for _, dia in hist.groupby(hist.t.dt.date):
        rangos.append((dia.h.max() - dia.l.min()) / dia.c.iloc[0] * 100)
        f = list(dia[["t", "h", "l", "c"]].itertuples(index=False, name=None))
        for i in range(1, len(f)):
            seq = [(f[j][1] / f[j - 1][3], f[j][2] / f[j - 1][3], f[j][3] / f[j - 1][3])
                   for j in range(i, min(i + BLOQUE_VELAS, len(f)))]
            bloques.setdefault(f[i][0].hour * 60 + f[i][0].minute, []).append(seq)
    stop_pct = round(max(0.4, min(2.5, pd.Series(rangos).median() * 0.45)), 2)
    return {"bloques": bloques, "stop_pct": stop_pct}


def posibilidades(modelo, precio, largo, minuto):
    if not modelo:
        return None
    pasos = []
    for m in range(minuto - minuto % 5, 960, BLOQUE_VELAS * 5):
        grupo = [b for k in range(m - 10, m + 15, 5) for b in modelo["bloques"].get(k, [])]
        if grupo:
            pasos.append(grupo)
    if not pasos:
        return None

    stop_pct, obj_pct = modelo["stop_pct"], round(modelo["stop_pct"] * 2, 2)
    signo = 1 if largo else -1
    stop = precio * (1 - signo * stop_pct / 100)
    objetivo = precio * (1 + signo * obj_pct / 100)
    azar, n, suma_r = random.Random(19), {"objetivo": 0, "stop": 0, "ninguno": 0}, 0.0

    for _ in range(SIMULACIONES):
        p, fin = precio, "ninguno"
        for grupo in pasos:
            for h, l, c in azar.choice(grupo):
                if (p * l <= stop) if largo else (p * h >= stop):
                    fin = "stop"
                    break
                if (p * h >= objetivo) if largo else (p * l <= objetivo):
                    fin = "objetivo"
                    break
                p *= c
            if fin != "ninguno":
                break
        n[fin] += 1
        if fin == "objetivo":
            suma_r += obj_pct / stop_pct
        elif fin == "stop":
            suma_r -= 1
        else:
            suma_r += signo * (p - precio) / abs(precio - stop)

    return {"lado": "compra" if largo else "venta en corto", "stop_pct": stop_pct, "obj_pct": obj_pct,
            "stop_precio": stop, "obj_precio": objetivo, "r": suma_r / SIMULACIONES,
            **{k: 100 * v / SIMULACIONES for k, v in n.items()}}


def porcentajes(o):
    return (f"Objetivo {o['objetivo']:.1f}% | Stop {o['stop']:.1f}% | Ninguno {o['ninguno']:.1f}%"
            f" | Promedio {o['r']:+.2f}R")


def niveles(o):
    return (f"Stop -{o['stop_pct']}% (${o['stop_precio']:.2f}) | "
            f"Objetivo +{o['obj_pct']}% (${o['obj_precio']:.2f})")


def texto_posibilidades(o):
    if not o:
        return "\n  Sin tendencia clara o sin datos suficientes para simular."
    return f"\n  Escenario de {o['lado']}: {niveles(o)}\n  {porcentajes(o)}"


def ranking(resultados):
    """Ordena por el resultado promedio en R, que pesa ganancias y pérdidas."""
    validos = sorted((x for x in resultados if x[1]), key=lambda x: x[1]["r"], reverse=True)[:TOP]
    if not validos:
        return ""
    lineas = [f"{i}. {s} ({o['lado']}): {porcentajes(o)}\n   {niveles(o)}"
              for i, (s, o) in enumerate(validos, 1)]
    aviso = "\nNinguna tiene promedio positivo." if validos[0][1]["r"] <= 0 else ""
    return "TIME MACHINE - MEJORES ESCENARIOS\n" + "\n".join(lineas) + aviso


def analizar(df, cierre_previo):
    apertura = df[df.t.dt.strftime("%H:%M") < "09:45"]
    if apertura.empty or len(df) <= len(apertura) or len(df) < 20:
        return None
    precio = df.c.iloc[-1]
    vwap = ((df.h + df.l + df.c) / 3 * df.v).sum() / df.v.sum()
    vol_rel = df.v.tail(5).mean() / df.v.iloc[:-5].mean()

    puntos = 1 if precio > vwap else -1
    razones = ["sobre VWAP" if precio > vwap else "bajo VWAP"]
    if precio > apertura.h.max():
        puntos += 1
        razones.append("rompió máximo de apertura")
    elif precio < apertura.l.min():
        puntos -= 1
        razones.append("rompió mínimo de apertura")
    if vol_rel >= 1.5:
        puntos += 1 if precio > df.c.iloc[-6] else -1
        razones.append(f"volumen {vol_rel:.1f}x")

    estado = "ALCISTA" if puntos >= 2 else "BAJISTA" if puntos <= -2 else "NEUTRAL"
    return {"precio": precio, "cambio": (precio / cierre_previo - 1) * 100,
            "vwap": vwap, "estado": estado, "razones": razones}


def avisar(texto):
    print(texto, flush=True)
    token, chat = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          data={"chat_id": chat, "text": texto}, timeout=10).raise_for_status()
        except requests.RequestException as e:
            print("Telegram falló:", type(e).__name__)


def mensaje(s, r, hora):
    return (f"[Time Machine] {hora} {s} {r['estado']} | ${r['precio']:.2f} ({r['cambio']:+.2f}%) | "
            f"VWAP {r['vwap']:.2f} | {', '.join(r['razones'])}")


def ultima_noticia(simbolo):
    desde = (datetime.now(timezone.utc) - timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        n = api(f"{DATA}/v1beta1/news", symbols=simbolo, start=desde, limit=1).get("news")
        return f"\n  Noticia: {n[0]['headline']}" if n else ""
    except requests.RequestException:
        return "\n  (no se pudieron consultar noticias)"


def registrar(simbolo, precio, o, ahora):
    nuevo = not os.path.exists(REGISTRO)
    with open(REGISTRO, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if nuevo:
            w.writerow(CAMPOS)
        w.writerow([ahora.date(), ahora.strftime("%H:%M"), simbolo, o["lado"], round(precio, 4),
                    round(o["stop_precio"], 4), round(o["obj_precio"], 4),
                    round(o["objetivo"], 1), round(o["stop"], 1)])


def resultado(velas, lado, stop, objetivo):
    largo = lado == "compra"
    for h, l in velas[["h", "l"]].itertuples(index=False, name=None):
        if (l <= stop) if largo else (h >= stop):
            return "stop"
        if (h >= objetivo) if largo else (l <= objetivo):
            return "objetivo"
    return "ninguno"


def revisar():
    """Compara lo que el bot estimó con lo que ocurrió."""
    if not os.path.exists(REGISTRO):
        avisar("Time Machine Auditoría: Todavía no hay avisos registrados.")
        return
    reg = pd.read_csv(REGISTRO)
    ahora, filas, cache = datetime.now(NY), [], {}
    for a in reg.itertuples(index=False):
        inicio = datetime.fromisoformat(f"{a.fecha}T{a.hora}").replace(tzinfo=NY)
        cierre = inicio.replace(hour=16, minute=0)
        if ahora < cierre + timedelta(minutes=20):
            continue
        clave = (a.simbolo, a.fecha)
        if clave not in cache:
            cache[clave] = descargar([a.simbolo], "1Min", inicio.replace(hour=9, minute=30).isoformat(),
                                     end=cierre.isoformat()).get(a.simbolo, pd.DataFrame())
        df = cache[clave]
        if not df.empty:
            filas.append((resultado(df[df.t >= inicio], a.lado, a.stop, a.objetivo),
                          a.prob_objetivo, a.prob_stop))
    if not filas:
        print("Aún no hay días terminados para revisar.")
        return
    res = pd.DataFrame(filas, columns=["fin", "po", "ps"])
    reporte = (f"TIME MACHINE - AUDITORÍA ({len(res)} avisos)\n"
               f"Objetivo: estimado {res.po.mean():.1f}% | real {(res.fin == 'objetivo').mean() * 100:.1f}%\n"
               f"Stop:     estimado {res.ps.mean():.1f}% | real {(res.fin == 'stop').mean() * 100:.1f}%")
    if len(res) < 100:
        reporte += "\nMuestra pequeña: todavía no permite concluir."
    avisar(reporte)


def cargar_estado():
    hoy = str(datetime.now(NY).date())
    if os.path.exists("estado.json"):
        import json
        with open("estado.json", "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("fecha") == hoy:
            return data
    return {"fecha": hoy, "estados": {}, "alertas": {}, "ranking": 0}


def guardar_estado(estado):
    import json
    with open("estado.json", "w", encoding="utf-8") as f:
        json.dump(estado, f)


def ejecutar_turno():
    """Una pasada única para GitHub Actions."""
    if not api(RELOJ)["is_open"]:
        print("Mercado cerrado.")
        return

    ahora = datetime.now(NY)
    if (ahora.hour, ahora.minute) >= HORA_LIMITE:
        print("Fuera de horario operativo (después de 15:15 NY).")
        return

    estado = cargar_estado()
    modelos = {s: preparar(df) for s, df in descargar_historiales().items()}
    snaps = api(f"{DATA}/v2/stocks/snapshots", symbols=",".join(SIMBOLOS), feed="iex")
    ahora_ts = time.time()
    toca_ranking = (ahora_ts - estado["ranking"]) >= RANKING_CADA_MIN * 60
    resultados = []

    for s, df in velas_de_hoy().items():
        previo = (snaps.get(s) or {}).get("prevDailyBar")
        if df.empty or not previo or ahora - df.t.iloc[-1] > timedelta(minutes=5):
            continue
        r = analizar(df, previo["c"])
        if not r:
            continue

        cambio = r["estado"] != estado["estados"].get(s)
        libre = (ahora_ts - estado["alertas"].get(s, 0)) >= COOLDOWN_MIN * 60
        if not (toca_ranking or (cambio and libre)):
            continue

        o = None
        if r["estado"] != "NEUTRAL":
            o = posibilidades(modelos.get(s), r["precio"], r["estado"] == "ALCISTA",
                              ahora.hour * 60 + ahora.minute)
        resultados.append((s, o))

        if cambio and libre:
            avisar(mensaje(s, r, f"{ahora:%H:%M}") + texto_posibilidades(o) + ultima_noticia(s))
            if o:
                registrar(s, r["precio"], o, ahora)
            estado["estados"][s] = r["estado"]
            estado["alertas"][s] = ahora_ts

    if toca_ranking and (texto := ranking(resultados)):
        avisar(texto)
        estado["ranking"] = ahora_ts

    guardar_estado(estado)


def datos_demo():
    azar, filas = random.Random(7), []
    for dia in pd.bdate_range("2026-09-01", periods=60):
        p = 100.0
        for i in range(78):
            o, p = p, p * (1 + azar.uniform(-0.003, 0.003))
            filas.append((pd.Timestamp(dia, tz=NY) + pd.Timedelta(minutes=570 + 5 * i),
                          max(o, p) * 1.001, min(o, p) * 0.999, p))
    return pd.DataFrame(filas, columns=["t", "h", "l", "c"])


def demo():
    modelo = preparar(datos_demo())
    print("TIME MACHINE - DATOS INVENTADOS")
    print(ranking([(n, posibilidades(modelo, 100.0, largo, 630))
                   for n, largo in (("DEMO_A", True), ("DEMO_B", False))]))


if __name__ == "__main__":
    try:
        if "--demo" in sys.argv:
            demo()
        elif "--revisar" in sys.argv:
            revisar()
        else:
            ejecutar_turno()
    except KeyError as e:
        sys.exit(f"Falta la variable de entorno o el dato {e}")
    except KeyboardInterrupt:
        print("\nTime Machine detenido.")
