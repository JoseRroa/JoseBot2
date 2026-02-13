import time
import math
from binance.client import Client
import config

client = Client(config.API_KEY, config.API_SECRET, tld="com")

TF_MAP = {
    "1m": Client.KLINE_INTERVAL_1MINUTE,
    "3m": Client.KLINE_INTERVAL_3MINUTE,
    "5m": Client.KLINE_INTERVAL_5MINUTE,
    "15m": Client.KLINE_INTERVAL_15MINUTE,
    "30m": Client.KLINE_INTERVAL_30MINUTE,
    "1h": Client.KLINE_INTERVAL_1HOUR,
    "2h": Client.KLINE_INTERVAL_2HOUR,
    "4h": Client.KLINE_INTERVAL_4HOUR,
    "6h": Client.KLINE_INTERVAL_6HOUR,
    "8h": Client.KLINE_INTERVAL_8HOUR,
    "12h": Client.KLINE_INTERVAL_12HOUR,
    "1d": Client.KLINE_INTERVAL_1DAY,
}

# ───────── Utilidades ─────────
def _log_error(e: Exception):
    try:
        with open("log.txt", "a", encoding="utf-8") as f:
            f.write(time.strftime("%d-%m-%Y %H:%M:%S", time.localtime()) + " ERROR: " + str(e) + "\n")
    except:
        pass

def ema(series, length):
    if not series or length <= 1 or len(series) < length:
        return [None] * len(series)
    k = 2 / (length + 1.0)
    out = [None] * len(series)
    sma = sum(series[:length]) / length
    out[length-1] = sma
    prev = sma
    for i in range(length, len(series)):
        prev = series[i] * k + prev * (1 - k)
        out[i] = prev
    return out

def rsi(series, length=14):
    if len(series) < length + 1:
        return [None] * len(series)
    gains = [0.0]
    losses = [0.0]
    for i in range(1, len(series)):
        ch = series[i] - series[i-1]
        gains.append(max(ch, 0.0))
        losses.append(abs(min(ch, 0.0)))
    avg_gain = sum(gains[1:length+1]) / length
    avg_loss = sum(losses[1:length+1]) / length
    out = [None] * len(series)
    rs = (avg_gain / avg_loss) if avg_loss != 0 else math.inf
    out[length] = 100 - (100 / (1 + rs))
    for i in range(length+1, len(series)):
        avg_gain = (avg_gain * (length - 1) + gains[i]) / length
        avg_loss = (avg_loss * (length - 1) + losses[i]) / length
        rs = (avg_gain / avg_loss) if avg_loss != 0 else math.inf
        out[i] = 100 - (100 / (1 + rs))
    return out

def _get_interval_const_and_str():
    iv = (config.INTERVAL or "4h").lower()
    if iv not in TF_MAP:
        raise ValueError(f"INTERVAL inválido: {config.INTERVAL}")
    return TF_MAP[iv], iv

def _get_interval_const_from_str(iv: str):
    iv = iv.lower()
    if iv not in TF_MAP:
        raise ValueError(f"Interval inválido: {iv}")
    return TF_MAP[iv]

def _last_closed_index(klines):
    if not klines:
        return None
    now_ms = int(time.time() * 1000)
    last_idx = len(klines) - 1
    if int(klines[last_idx][6]) <= now_ms:
        return last_idx
    return last_idx - 1 if last_idx - 1 >= 0 else None

# ───────── Datos ─────────
def buscarTicks():
    while True:
        try:
            data = client.futures_symbol_ticker()
            break
        except Exception as e:
            print(e)
            _log_error(e)
            time.sleep(2)
    return [t["symbol"] for t in data if t["symbol"].endswith("USDT")]

def get_klines(symbol, limit, interval_const=None):
    if interval_const is None:
        interval_const, _ = _get_interval_const_and_str()
    while True:
        try:
            return client.futures_klines(symbol=symbol, interval=interval_const, limit=limit)
        except Exception as e:
            print("klines error", symbol, e)
            _log_error(e)
            time.sleep(2)

# ───────── Volumen (quote USD/USDT) ─────────
def get_quote_volume_usd(symbol) -> float:
    """
    Suma el 'quote asset volume' (índice 7 de las klines) en la ventana pedida.
    Por defecto: 24 velas de 1h = 24h.
    """
    if not config.VOLUME_FILTER_ENABLED:
        return float("inf")  # sin filtro

    hours = max(1, int(config.VOLUME_LOOKBACK_HOURS))
    iv = config.VOLUME_INTERVAL.lower() if hasattr(config, "VOLUME_INTERVAL") else "1h"
    interval_const = _get_interval_const_from_str(iv)

    # cuántas velas traer según el intervalo elegido
    # (suponemos minutos_por_vela estándar)
    minutes_map = {"1m":1,"3m":3,"5m":5,"15m":15,"30m":30,"1h":60,"2h":120,"4h":240,"6h":360,"8h":480,"12h":720,"1d":1440}
    mins = minutes_map[iv]
    bars = max(1, min(1500, (hours*60)//mins))

    kl = get_klines(symbol, limit=bars+2, interval_const=interval_const)
    if not kl:
        return 0.0
    last_idx = _last_closed_index(kl)
    if last_idx is None:
        return 0.0
    start_idx = max(0, last_idx - bars + 1)

    # índice 7 = quote asset volume en cada vela
    qv = 0.0
    for i in range(start_idx, last_idx+1):
        try:
            qv += float(kl[i][7])
        except:
            pass
    return qv

# ───────── EMAs porcentuales ─────────
def _bands_from_ema(ema_value, pct_base, multipliers):
    pct = pct_base / 100.0
    ups = [ema_value * (1 + pct * m) for m in multipliers]
    downs = [ema_value * (1 - pct * m) for m in multipliers]
    return ups, downs

def evaluar_par(symbol):
    """
    Aplica:
      - EMAs porcentuales (PCT_BASE × BANDS) sobre EMA_LEN
      - Señal BUY si close_now > banda superior más externa
        Señal SELL si close_now < banda inferior más externa
      - (Opcionales) filtros RSI14 y RSI180
      - (Nuevo) filtro de VOLUMEN (quote) en una ventana, p.ej. 24h

    Devuelve dict con info si pasa todos los filtros; None si no pasa.
    """
    want_bars = max(2, int(config.BARS_BACK))
    limit = min(1500, want_bars + 2)

    # --- klines para precio/EMA/bandas ---
    klines = get_klines(symbol, limit=limit)
    if not klines:
        return None
    last_idx = _last_closed_index(klines)
    if last_idx is None:
        return None

    start_idx = max(0, last_idx - want_bars + 1)
    bars_used = last_idx - start_idx + 1

    closes = [float(k[4]) for k in klines]
    ema_series = ema(closes, config.EMA_LEN)
    ema_now = ema_series[last_idx]
    if ema_now is None:
        return None

    ups, downs = _bands_from_ema(ema_now, config.PCT_BASE, config.BANDS)
    upper_ext = ups[-1]
    lower_ext = downs[-1]

    price_now = closes[last_idx]
    side_now = "BUY" if price_now > upper_ext else ("SELL" if price_now < lower_ext else None)
    if side_now is None:
        return None

    # --- filtros RSI (opcionales) ---
    if config.USE_RSI_FILTERS:
        rsi14 = rsi(closes, config.RSI14_LEN)[last_idx]
        if rsi14 is None or not (config.RSI14_MIN <= rsi14 <= config.RSI14_MAX):
            return None
        if config.USE_RSI_TREND:
            rsi180 = rsi(closes, config.RSI180_LEN)[last_idx]
            if rsi180 is None:
                return None
            if side_now == "BUY" and rsi180 < config.RSI_TREND_LONG:
                return None
            if side_now == "SELL" and rsi180 > config.RSI_TREND_SHORT:
                return None

    # --- filtro de volumen (nuevo) ---
    quote_vol = get_quote_volume_usd(symbol)
    if quote_vol < float(config.VOLUME_MIN_USD):
        return None

    # --- filtro por SIDE ---
    if config.SIDE.upper() != "ALL" and side_now != config.SIDE.upper():
        return None

    # % informativo desde el inicio del rango
    old_close = float(klines[start_idx][4])
    pct_move = round((price_now - old_close) / old_close * 100, 4)

    _, tf_str = _get_interval_const_and_str()
    return {
        "symbol": symbol,
        "tf": tf_str,
        "side": side_now,
        "price": price_now,
        "ema": ema_now,
        "upper_ext": upper_ext,
        "lower_ext": lower_ext,
        "pct_move": pct_move,
        "bars_wanted": want_bars,
        "bars_used": bars_used,
        "quote_volume_window": f"{config.VOLUME_LOOKBACK_HOURS}h@{config.VOLUME_INTERVAL}",
        "quote_volume": quote_vol,
    }
