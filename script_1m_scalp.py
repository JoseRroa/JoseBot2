import os
import time
import json
import requests
from dataclasses import dataclass
from typing import Optional, Dict, Any, Tuple, List

from binance.client import Client
from binance.exceptions import BinanceAPIException, BinanceRequestException


# ============================================================
# ✅ CONFIG (ENV VARS)
# ============================================================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "8230282832:AAFmVGLvBlXQJ8DSpjQ6dDPG9M8VySPaf-g")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "5184214407")

BINANCE_API_KEY = os.getenv("BINANCE_API_KEY", "")
BINANCE_API_SECRET = os.getenv("BINANCE_API_SECRET", "")

BINANCE_FAPI_BASE = "https://fapi.binance.com"

# Escaneo
SCAN_INTERVAL_SEC = int(os.getenv("SCAN_INTERVAL_SEC", "60"))
TOP_N_BY_24H_VOL = int(os.getenv("TOP_N_BY_24H_VOL", "120"))
MIN_24H_QUOTE_VOL_USDT = float(os.getenv("MIN_24H_QUOTE_VOL_USDT", "30000000"))

# RSI
RSI_PERIOD = int(os.getenv("RSI_PERIOD", "14"))
RSI_LOW = float(os.getenv("RSI_LOW", "30"))
RSI_HIGH = float(os.getenv("RSI_HIGH", "70"))

# Disparo RSI
RSI_TRIGGER_MODE = os.getenv("RSI_TRIGGER_MODE", "cross").lower()
# cross  -> dispara SOLO cuando entra a la zona (cruce)
# extend -> si ya está en zona, dispara SOLO si hace nuevo extremo vs RSI previo (+ delta)
RSI_EXTEND_DELTA = float(os.getenv("RSI_EXTEND_DELTA", "2.0"))

# Timeframes habilitados
ENABLE_1H = os.getenv("ENABLE_1H", "1") == "1"
ENABLE_4H = os.getenv("ENABLE_4H", "1") == "1"

# Filtro anti “velas muertas” por timeframe (quote vol USDT de la vela cerrada)
MIN_1H_QUOTE_VOL_USDT = float(os.getenv("MIN_1H_QUOTE_VOL_USDT", "150000"))
MIN_4H_QUOTE_VOL_USDT = float(os.getenv("MIN_4H_QUOTE_VOL_USDT", "500000"))

# Klines
KLINE_LIMIT = int(os.getenv("KLINE_LIMIT", "220"))

# Open Interest hist (por defecto 30m como tu ejemplo)
OI_PERIOD = os.getenv("OI_PERIOD", "30m")  # 5m,15m,30m,1h,2h,4h,6h,12h,1d
OI_LIMIT = 2

# Orderbook (solo se consulta cuando hay señal)
ORDERBOOK_LIMIT = int(os.getenv("ORDERBOOK_LIMIT", "500"))  # 100/500/1000
ORDERBOOK_TOP_LEVELS_FOR_IMBALANCE = int(os.getenv("ORDERBOOK_TOP_LEVELS_FOR_IMBALANCE", "50"))

# Dedupe/cooldown
STATE_FILE = os.getenv("STATE_FILE", "rsi_multi_tf_state.json")
COOLDOWN_MIN = int(os.getenv("COOLDOWN_MIN", "20"))
COOLDOWN_SECONDS = COOLDOWN_MIN * 60
DEDUPE_BY_CANDLE = True  # evita re-alertar en la misma vela cerrada por timeframe


# ============================================================
# 🔌 CLIENTS / SESSION
# ============================================================
client = Client(BINANCE_API_KEY, BINANCE_API_SECRET, tld="com")
http = requests.Session()
http.headers.update({"User-Agent": "rsi-multi-tf-oi-orderbook-bot/1.2"})


# ============================================================
# 🧾 HELPERS
# ============================================================
def telegram_ready() -> bool:
    return bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)

def send_telegram_message(text: str) -> None:
    if not telegram_ready():
        print("⚠️ TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID no configurados.")
        print(text)
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "Markdown",
        "disable_web_page_preview": True,
    }
    try:
        r = http.post(url, data=payload, timeout=10)
        if not r.ok:
            print(f"❌ Error Telegram: {r.text}")
    except Exception as e:
        print(f"❌ Excepción Telegram: {e}")

def human_format(num: float) -> str:
    try:
        num = float(num)
    except Exception:
        return "N/A"
    magnitude = 0
    while abs(num) >= 1000 and magnitude < 5:
        magnitude += 1
        num /= 1000.0
    return "%.2f%s" % (num, ["", "K", "M", "B", "T", "P"][magnitude])

def pct_change(new: float, old: float) -> Optional[float]:
    if old in (0, None) or new is None:
        return None
    return ((new - old) / old) * 100.0

def safe_float(x, default=None):
    try:
        return float(x)
    except Exception:
        return default

def fmt_price(x: Optional[float]) -> str:
    if x is None:
        return "N/A"
    if x >= 1000:
        return f"{x:.2f}"
    if x >= 1:
        return f"{x:.4f}"
    return f"{x:.6f}"

def load_state() -> Dict[str, Any]:
    if not os.path.exists(STATE_FILE):
        return {"symbols": {}}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"symbols": {}}

def save_state(state: Dict[str, Any]) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ No se pudo guardar state: {e}")

def get_sym_tf_state(state: Dict[str, Any], symbol: str, tf: str) -> Dict[str, Any]:
    """
    Estado por símbolo y timeframe para dedupe/cooldown independientes.
    """
    if "symbols" not in state:
        state["symbols"] = {}

    if symbol not in state["symbols"]:
        state["symbols"][symbol] = {}

    if tf not in state["symbols"][symbol]:
        state["symbols"][symbol][tf] = {
            "last_sent_ts_long": 0,
            "last_sent_ts_short": 0,
            "last_candle_long": None,
            "last_candle_short": None,
        }
    return state["symbols"][symbol][tf]


# ============================================================
# 📈 RSI (Wilder)
# ============================================================
def rsi_wilder(closes: List[float], period: int = 14) -> Optional[float]:
    if closes is None or len(closes) < period + 2:
        return None

    deltas = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
    gains = [max(d, 0.0) for d in deltas]
    losses = [abs(min(d, 0.0)) for d in deltas]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period

    if avg_loss == 0:
        return 100.0

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


# ============================================================
# 📡 BINANCE DATA
# ============================================================
def get_top_symbols_by_volume() -> Dict[str, dict]:
    try:
        tickers = client.futures_ticker()
    except Exception as e:
        print(f"❌ futures_ticker error: {e}")
        return {}

    by_symbol = {}
    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.endswith("USDT"):
            continue
        qv = safe_float(t.get("quoteVolume", 0), 0.0)
        if qv < MIN_24H_QUOTE_VOL_USDT:
            continue
        by_symbol[sym] = t

    top = dict(sorted(
        by_symbol.items(),
        key=lambda kv: float(kv[1].get("quoteVolume", 0)),
        reverse=True
    )[:TOP_N_BY_24H_VOL])

    return top

def get_klines(symbol: str, interval: str, limit: int) -> List[list]:
    try:
        return client.futures_klines(symbol=symbol, interval=interval, limit=limit)
    except (BinanceAPIException, BinanceRequestException) as e:
        print(f"❌ Klines error {symbol} {interval}: {e}")
        return []
    except Exception as e:
        print(f"❌ Klines error {symbol} {interval}: {e}")
        return []

def get_mark_price(symbol: str) -> Optional[float]:
    try:
        mp = client.futures_mark_price(symbol=symbol)
        return float(mp["markPrice"])
    except Exception:
        return None

def get_open_interest_hist(symbol: str, period: str = "30m", limit: int = 2) -> List[dict]:
    url = f"{BINANCE_FAPI_BASE}/futures/data/openInterestHist"
    params = {"symbol": symbol, "period": period, "limit": limit}
    try:
        r = http.get(url, params=params, timeout=10)
        if not r.ok:
            return []
        return r.json()
    except Exception as e:
        print(f"❌ OI hist error {symbol}: {e}")
        return []

def get_depth(symbol: str, limit: int = 500) -> Optional[dict]:
    url = f"{BINANCE_FAPI_BASE}/fapi/v1/depth"
    params = {"symbol": symbol, "limit": limit}
    try:
        r = http.get(url, params=params, timeout=10)
        if not r.ok:
            return None
        return r.json()
    except Exception as e:
        print(f"❌ depth error {symbol}: {e}")
        return None


# ============================================================
# 📚 ORDERBOOK ANALYSIS
# ============================================================
def biggest_wall(levels: List[List[str]]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    best_p = best_q = best_n = None
    for p_str, q_str in levels:
        p = safe_float(p_str)
        q = safe_float(q_str)
        if p is None or q is None:
            continue
        n = p * q
        if best_n is None or n > best_n:
            best_n, best_p, best_q = n, p, q
    return best_p, best_q, best_n

def orderbook_imbalance(bids: List[List[str]], asks: List[List[str]], top_n: int = 50) -> Optional[float]:
    def sum_notional(levels: List[List[str]]) -> float:
        s = 0.0
        for p_str, q_str in levels[:top_n]:
            p = safe_float(p_str, 0.0)
            q = safe_float(q_str, 0.0)
            s += p * q
        return s

    if not bids or not asks:
        return None

    bn = sum_notional(bids)
    an = sum_notional(asks)
    tot = bn + an
    if tot <= 0:
        return None
    return bn / tot


# ============================================================
# 🧠 CORE: señal RSI + extras (multi TF)
# ============================================================
@dataclass
class SignalData:
    symbol: str
    tf: str              # "1H" o "4H"
    interval: str        # Binance interval
    direction: str       # "LONG" o "SHORT"
    rsi: float
    rsi_prev: float
    mark_price: float
    candle_open_time: int
    vol_24h_usdt: float
    vol_tf_usdt: float

    # OI
    oi_from_contracts: float
    oi_to_contracts: float
    oi_change_contracts_pct: Optional[float]
    oi_from_value: float
    oi_to_value: float
    oi_change_value_pct: Optional[float]

    # Orderbook
    bid_wall_price: Optional[float]
    bid_wall_qty: Optional[float]
    bid_wall_notional: Optional[float]
    ask_wall_price: Optional[float]
    ask_wall_qty: Optional[float]
    ask_wall_notional: Optional[float]
    imbalance: Optional[float]


def build_signal(symbol: str, ticker: dict, tf: str, interval: str, min_tf_vol_usdt: float) -> Optional[SignalData]:
    mark = get_mark_price(symbol)
    if mark is None:
        return None

    kl = get_klines(symbol, interval, KLINE_LIMIT)
    if len(kl) < RSI_PERIOD + 5:
        return None

    closed = kl[:-1] if len(kl) >= 2 else kl
    if len(closed) < RSI_PERIOD + 3:
        return None

    closes = [float(k[4]) for k in closed]
    rsi_curr = rsi_wilder(closes, RSI_PERIOD)
    if rsi_curr is None:
        return None

    rsi_prev = rsi_wilder(closes[:-1], RSI_PERIOD)
    if rsi_prev is None:
        return None

    last_closed_candle = closed[-1]
    candle_open_time = int(last_closed_candle[0])

    vol_24h_usdt = safe_float(ticker.get("quoteVolume", 0), 0.0)
    vol_tf_usdt = safe_float(last_closed_candle[7], 0.0)

    # filtro anti velas muertas
    if vol_tf_usdt < min_tf_vol_usdt:
        return None

    # Trigger
    direction = None

    if RSI_TRIGGER_MODE == "cross":
        if (rsi_prev > RSI_LOW) and (rsi_curr <= RSI_LOW):
            direction = "LONG"
        elif (rsi_prev < RSI_HIGH) and (rsi_curr >= RSI_HIGH):
            direction = "SHORT"
        else:
            return None

    elif RSI_TRIGGER_MODE == "extend":
        if (rsi_curr <= RSI_LOW) and (rsi_curr <= rsi_prev - RSI_EXTEND_DELTA):
            direction = "LONG"
        elif (rsi_curr >= RSI_HIGH) and (rsi_curr >= rsi_prev + RSI_EXTEND_DELTA):
            direction = "SHORT"
        else:
            return None
    else:
        return None

    # OI
    oi_hist = get_open_interest_hist(symbol, period=OI_PERIOD, limit=OI_LIMIT)
    if len(oi_hist) >= 2:
        oi_from_c = safe_float(oi_hist[0].get("sumOpenInterest", 0), 0.0)
        oi_to_c = safe_float(oi_hist[-1].get("sumOpenInterest", 0), 0.0)
        oi_ch_c = pct_change(oi_to_c, oi_from_c)

        oi_from_v = safe_float(oi_hist[0].get("sumOpenInterestValue", 0), 0.0)
        oi_to_v = safe_float(oi_hist[-1].get("sumOpenInterestValue", 0), 0.0)
        oi_ch_v = pct_change(oi_to_v, oi_from_v)
    else:
        oi_from_c = oi_to_c = 0.0
        oi_from_v = oi_to_v = 0.0
        oi_ch_c = oi_ch_v = None

    # Orderbook (solo si hay señal)
    depth = get_depth(symbol, ORDERBOOK_LIMIT)
    if depth and "bids" in depth and "asks" in depth:
        bids = depth["bids"]
        asks = depth["asks"]
        bwp, bwq, bwn = biggest_wall(bids)
        awp, awq, awn = biggest_wall(asks)
        imb = orderbook_imbalance(bids, asks, ORDERBOOK_TOP_LEVELS_FOR_IMBALANCE)
    else:
        bwp = bwq = bwn = None
        awp = awq = awn = None
        imb = None

    return SignalData(
        symbol=symbol,
        tf=tf,
        interval=interval,
        direction=direction,
        rsi=float(rsi_curr),
        rsi_prev=float(rsi_prev),
        mark_price=float(mark),
        candle_open_time=candle_open_time,
        vol_24h_usdt=vol_24h_usdt,
        vol_tf_usdt=vol_tf_usdt,

        oi_from_contracts=oi_from_c,
        oi_to_contracts=oi_to_c,
        oi_change_contracts_pct=oi_ch_c,
        oi_from_value=oi_from_v,
        oi_to_value=oi_to_v,
        oi_change_value_pct=oi_ch_v,

        bid_wall_price=bwp,
        bid_wall_qty=bwq,
        bid_wall_notional=bwn,
        ask_wall_price=awp,
        ask_wall_qty=awq,
        ask_wall_notional=awn,
        imbalance=imb,
    )


# ============================================================
# 🧾 MENSAJE TELEGRAM
# ============================================================
def format_signal_message(s: SignalData) -> str:
    base = s.symbol.replace("USDT", "")
    direction_line = "🟢 *Posible Long*" if s.direction == "LONG" else "🔴 *Posible Short*"

    rsi_str = f"{s.rsi:.2f}"
    rsi_prev_str = f"{s.rsi_prev:.2f}"
    price_str = fmt_price(s.mark_price)

    vol24 = human_format(s.vol_24h_usdt)
    voltf = human_format(s.vol_tf_usdt)

    oi_c_pct = f"{s.oi_change_contracts_pct:+.2f}%" if s.oi_change_contracts_pct is not None else "N/A"
    oi_v_pct = f"{s.oi_change_value_pct:+.2f}%" if s.oi_change_value_pct is not None else "N/A"

    oi_from_c = human_format(s.oi_from_contracts)
    oi_to_c = human_format(s.oi_to_contracts)
    oi_from_v = human_format(s.oi_from_value)
    oi_to_v = human_format(s.oi_to_value)

    bid_wall = (
        f"`{fmt_price(s.bid_wall_price)}` | qty `{human_format(s.bid_wall_qty or 0)}` | notional `{human_format(s.bid_wall_notional or 0)} USDT`"
        if s.bid_wall_price is not None else "N/A"
    )
    ask_wall = (
        f"`{fmt_price(s.ask_wall_price)}` | qty `{human_format(s.ask_wall_qty or 0)}` | notional `{human_format(s.ask_wall_notional or 0)} USDT`"
        if s.ask_wall_price is not None else "N/A"
    )
    imb = f"{(s.imbalance * 100):.1f}%" if s.imbalance is not None else "N/A"

    trig = f"trigger: `{RSI_TRIGGER_MODE}`"
    if RSI_TRIGGER_MODE == "extend":
        trig += f" (Δ={RSI_EXTEND_DELTA})"

    lines = [
        "⚡ *SEÑAL RSI* ⚡",
        direction_line,
        "",
        f"🕒 Timeframe: *{s.tf}*",
        f"🟡 *{base}USDT*",
        f"💰 Precio (mark): `{price_str}`",
        f"📉 RSI({RSI_PERIOD}) {s.tf}: *{rsi_str}* (prev: *{rsi_prev_str}*)",
        f"🧠 {trig}",
        "",
        f"📊 Volumen 24H (USDT): *{vol24}*",
        f"⏳ Volumen última vela {s.tf} (USDT): *{voltf}*",
        "",
        f"🧲 OI cambio ({OI_PERIOD} contracts): *{oi_c_pct}*",
        f"🧾 OI contracts: `{oi_from_c} → {oi_to_c}`",
        f"💵 OI cambio ({OI_PERIOD} value): *{oi_v_pct}*",
        f"💰 OI value: `{oi_from_v} → {oi_to_v}`",
        "",
        "📚 *Orderbook (mayor concentración)*",
        f"🟩 Bid wall (soporte): {bid_wall}",
        f"🟥 Ask wall (resistencia): {ask_wall}",
        f"⚖️ Imbalance top {ORDERBOOK_TOP_LEVELS_FOR_IMBALANCE}: *{imb}* (más alto = más bids)",
    ]
    return "\n".join(lines)


# ============================================================
# ✅ DEDUPE / COOLDOWN (por timeframe)
# ============================================================
def should_send(tf_state: Dict[str, Any], sig: SignalData) -> bool:
    now = time.time()

    if sig.direction == "LONG":
        last_ts = tf_state.get("last_sent_ts_long", 0)
        last_candle = tf_state.get("last_candle_long")
    else:
        last_ts = tf_state.get("last_sent_ts_short", 0)
        last_candle = tf_state.get("last_candle_short")

    if now - last_ts < COOLDOWN_SECONDS:
        return False

    if DEDUPE_BY_CANDLE and last_candle == sig.candle_open_time:
        return False

    return True

def mark_sent(tf_state: Dict[str, Any], sig: SignalData) -> None:
    now = time.time()
    if sig.direction == "LONG":
        tf_state["last_sent_ts_long"] = now
        tf_state["last_candle_long"] = sig.candle_open_time
    else:
        tf_state["last_sent_ts_short"] = now
        tf_state["last_candle_short"] = sig.candle_open_time


# ============================================================
# 🔁 MAIN LOOP
# ============================================================
if __name__ == "__main__":
    enabled_tfs = []
    if ENABLE_1H:
        enabled_tfs.append(("1H", Client.KLINE_INTERVAL_1HOUR, MIN_1H_QUOTE_VOL_USDT))
    if ENABLE_4H:
        enabled_tfs.append(("4H", Client.KLINE_INTERVAL_4HOUR, MIN_4H_QUOTE_VOL_USDT))

    if not enabled_tfs:
        print("⚠️ No hay timeframes habilitados. Setea ENABLE_1H=1 y/o ENABLE_4H=1")
        raise SystemExit(1)

    print(f"🚀 Bot RSI multi-TF iniciado: {', '.join([tf for tf, _, _ in enabled_tfs])} | trigger={RSI_TRIGGER_MODE}")
    send_telegram_message(
        "✅ Bot *RSI multi-TF (1H/4H) + Volumen + OI + Orderbook* iniciado.\n"
        f"TFs: `{', '.join([tf for tf, _, _ in enabled_tfs])}` | trigger: `{RSI_TRIGGER_MODE}`"
    )

    state = load_state()

    while True:
        try:
            top = get_top_symbols_by_volume()
            symbols = list(top.keys())
            print(f"🔎 Escaneando {len(symbols)} símbolos...")

            for sym in symbols:
                ticker = top[sym]

                for tf, interval, min_tf_vol in enabled_tfs:
                    tf_state = get_sym_tf_state(state, sym, tf)

                    sig = build_signal(sym, ticker, tf=tf, interval=interval, min_tf_vol_usdt=min_tf_vol)
                    if not sig:
                        continue

                    if not should_send(tf_state, sig):
                        continue

                    msg = format_signal_message(sig)
                    print(msg)
                    send_telegram_message(msg)
                    mark_sent(tf_state, sig)

                    time.sleep(0.12)  # aliviar rate limits

            save_state(state)
            time.sleep(SCAN_INTERVAL_SEC)

        except KeyboardInterrupt:
            print("🛑 Bot detenido manualmente.")
            send_telegram_message("⛔ Bot detenido manualmente.")
            break
        except Exception as e:
            print(f"⚠️ Error en bucle principal: {e}")
            time.sleep(10)
