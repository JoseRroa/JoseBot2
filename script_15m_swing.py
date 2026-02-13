import time
import requests
from binance.client import Client

# ===============================================================
# CONFIGURACIÓN TELEGRAM (COMÚN)
# ===============================================================
TELEGRAM_TOKEN = "8230282832:AAFmVGLvBlXQJ8DSpjQ6dDPG9M8VySPaf-g"
TELEGRAM_CHAT_ID = "5184214407"

def telegram_send(msg: str):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("[Telegram] Falta TELEGRAM_TOKEN o TELEGRAM_CHAT_ID, no se envía el mensaje.")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": msg,
        "parse_mode": "HTML"
    }
    try:
        requests.post(url, json=payload, timeout=5)
    except Exception as e:
        print("[Telegram Error]", e)


# ===============================================================
# CONFIGURACIÓN ESTRATEGIA – SCALPING 1m
# ===============================================================
TAG = "[🔥 SCALP 15m]"

variacion = 5.0        # % variación en los últimos 30 minutos
variacion_100 = 6.0    # % variación si tiene menos de 100k de volumen
variacionfast = 1.5    # % variación en los últimos 2 minutos

volumen_min_usd = 100_000_000   # volumen mínimo 24h

COINALYZE_API_KEY = "d2302d5c-9264-4a35-b79b-c0e8a27aadaa"
OI_INTERVAL = "15min"
OI_WINDOW_MINUTES = 60
OI_CHANGE_THRESHOLD = 7.0      # a partir de ±2.5% de cambio de OI
SLEEP_SECONDS = 300             # escanea cada 5 minutos


# ===============================================================
# CLIENTE BINANCE
# ===============================================================
client = Client(api_key="", api_secret="", tld="com")


# ===============================================================
# FUNCIONES AUXILIARES BINANCE
# ===============================================================
def buscarticks():
    ticks = []
    lista_ticks = client.futures_symbol_ticker()
    print('Numero de monedas encontradas #' + str(len(lista_ticks)))

    for tick in lista_ticks:
        if tick["symbol"].endswith("USDT"):
            ticks.append(tick["symbol"])

    print('Numero de monedas encontradas en el par USDT: #' + str(len(ticks)))
    return ticks


def get_klines(tick):
    klines = client.futures_klines(
        symbol=tick,
        interval=Client.KLINE_INTERVAL_1MINUTE,
        limit=30
    )
    return klines


def infoticks(tick):
    info = client.futures_ticker(symbol=tick)
    return info


def human_format(volumen: float) -> str:
    magnitude = 0
    while abs(volumen) >= 1000:
        magnitude += 1
        volumen /= 1000.0
    return '%.2f%s' % (volumen, ['', 'K', 'M', 'G', 'T', 'P'][magnitude])


# ===============================================================
# FUNCIONES COINALYZE (OI)
# ===============================================================
def binance_to_coinalyze_symbol(tick: str):
    if not tick.endswith("USDT"):
        return None
    return tick + "_PERP.A"


def get_oi_change_percent(coinalyze_symbol: str,
                          window_minutes: int = OI_WINDOW_MINUTES,
                          interval: str = OI_INTERVAL):
    if not COINALYZE_API_KEY:
        print("[OI] Falta COINALYZE_API_KEY, no se puede consultar OI.")
        return None

    now = int(time.time())
    start = now - window_minutes * 60

    url = "https://api.coinalyze.net/v1/open-interest-history"
    params = {
        "api_key": COINALYZE_API_KEY,
        "symbols": coinalyze_symbol,
        "interval": interval,
        "from": start,
        "to": now,
        "convert_to_usd": "true",
    }

    for intento in range(3):
        resp = requests.get(url, params=params, timeout=10)

        if resp.status_code == 429:
            print(f"[WARN] 429 para {coinalyze_symbol}, esperando 2s (intento {intento+1}/3)...")
            time.sleep(2)
            continue

        try:
            resp.raise_for_status()
        except Exception as e:
            print(f"[OI] Error HTTP para {coinalyze_symbol}: {e}")
            return None

        data = resp.json()
        break
    else:
        return None

    if not data or "history" not in data[0] or not data[0]["history"]:
        return None

    history = data[0]["history"]
    oi_start = history[0]["c"]
    oi_end = history[-1]["c"]

    if oi_start == 0:
        return None

    change_pct = (oi_end - oi_start) / oi_start * 100.0
    return round(change_pct, 2)


# ===============================================================
# CLASIFICADOR OI + PRECIO
# ===============================================================
def clasificar_oi_precio(price_change_pct: float, oi_change_pct: float):
    if oi_change_pct is None:
        return "⚪", "Sin datos de OI"

    if oi_change_pct > 0 and price_change_pct > 0:
        return "🟢", "ENTRADA DE DINERO – OI↑ + Precio↑ (continuación alcista)"

    if oi_change_pct < 0 and price_change_pct > 0:
        return "🟠", "DISTRIBUCIÓN – OI↓ + Precio↑ (posible toma de ganancias / shorts)"

    if oi_change_pct < 0 and price_change_pct < 0:
        return "🔴", "SALIDA DE LONGS – OI↓ + Precio↓ (dump / cierre masivo)"

    if oi_change_pct > 0 and price_change_pct < 0:
        return "🔵", "SHORTS ATRAPADOS – OI↑ + Precio↓ (posible reversal alcista)"

    return "⚪", "Combinación mixta (sin ventaja clara)"


# ===============================================================
# ALERTAS PRECIO + OI
# ===============================================================
def analizar_precio_y_oi(tick, klines, knumber, info, cambio_oi):
    inicial = float(klines[0][4])
    final = float(klines[knumber][4])
    volumen = float(info["quoteVolume"])

    price_change_pct_30m = round(((final - inicial) / inicial) * 100, 2)

    if abs(price_change_pct_30m) < variacion:
        return

    if volumen < volumen_min_usd and abs(price_change_pct_30m) < variacion_100:
        return

    emoji, texto_clasificacion = clasificar_oi_precio(price_change_pct_30m, cambio_oi)
    volumen_humano = human_format(volumen)

    print("===================================")
    print(TAG)
    print(f"{emoji} {texto_clasificacion}")
    print(f"Symbol: {tick}")
    print(f"Cambio OI {OI_WINDOW_MINUTES}m: {cambio_oi:+.2f}%")
    print(f"Variación precio 30m: {price_change_pct_30m:+.2f}%")
    print("Volumen 24h: " + volumen_humano)
    print("Precio max: " + info["highPrice"])
    print("Precio min: " + info["lowPrice"])

    msg = f"""
{TAG}
{emoji} <b>{texto_clasificacion}</b>
Symbol: <code>{tick}</code>
Cambio OI {OI_WINDOW_MINUTES}m: {cambio_oi:+.2f}%
Variación precio 30m: {price_change_pct_30m:+.2f}%
Volumen 24h: {volumen_humano}
Precio max: {info['highPrice']}
Precio min: {info['lowPrice']}
"""
    telegram_send(msg)

    if knumber >= 3:
        inicial_fast = float(klines[knumber - 2][4])
        final_fast = float(klines[knumber][4])
        fast_change = round(((final_fast - inicial_fast) / inicial_fast) * 100, 2)

        if abs(fast_change) >= variacionfast:
            emoji_fast, texto_fast = clasificar_oi_precio(fast_change, cambio_oi)
            print("")
            print(f"{emoji_fast} FAST MOVE 2m: {fast_change:+.2f}%")
            print(f"    {texto_fast}")

            msg_fast = f"""
{TAG}
{emoji_fast} <b>FAST MOVE 2m</b> ({tick})
Cambio precio 2m: {fast_change:+.2f}%
{texto_fast}
"""
            telegram_send(msg_fast)

    print("===================================\n")

