import os
import time
import math
import asyncio
from dataclasses import dataclass
from typing import Dict, List, Tuple, Optional

import ccxt.async_support as ccxt


# ============================================================
# CONFIG
# ============================================================
EXCHANGES = os.getenv("EXCHANGES", "binanceusdm,bybit").split(",")
SYMBOLS = os.getenv("SYMBOLS", "BTC/USDT:USDT").split(",")  # ejemplo perp: BTC/USDT:USDT
DEPTH = int(os.getenv("DEPTH", "200"))
REFRESH_SEC = float(os.getenv("REFRESH_SEC", "2"))

# Binning: agrupa precios cercanos (para poder "sumar libros" multi-exchange)
BIN_PCT = float(os.getenv("BIN_PCT", "0.02"))  # 0.02% por bin (ajustable)

TOP_WALLS = int(os.getenv("TOP_WALLS", "5"))
MIN_WALL_NOTIONAL = float(os.getenv("MIN_WALL_NOTIONAL", "200000"))  # USDT

# Anti-spoof heurístico por persistencia
SPOOF_MIN_PERSIST = float(os.getenv("SPOOF_MIN_PERSIST", "6"))  # segundos mínimos visible para considerarlo "real"
SPOOF_MAX_JITTER_PCT = float(os.getenv("SPOOF_MAX_JITTER_PCT", "0.04"))  # tolerancia de movimiento del bin (%)

PRINT_HEADER_EVERY = int(os.getenv("PRINT_HEADER_EVERY", "20"))


# ============================================================
# DATA STRUCTS
# ============================================================
@dataclass
class Wall:
    side: str               # "bid" o "ask"
    price: float            # precio representativo del bin
    qty: float              # suma qty (base)
    notional: float         # suma (price * qty)
    exchanges: List[str]    # exchanges que aportan

@dataclass
class SnapshotAgg:
    symbol: str
    mid: float
    bids: List[Wall]
    asks: List[Wall]
    imbalance_top: Optional[float]  # 0..1 (más alto = más bids)


# ============================================================
# HELPERS
# ============================================================
def human(x: float) -> str:
    try:
        x = float(x)
    except Exception:
        return "N/A"
    units = ["", "K", "M", "B", "T"]
    i = 0
    while abs(x) >= 1000 and i < len(units) - 1:
        x /= 1000.0
        i += 1
    return f"{x:.2f}{units[i]}"

def fmt_price(p: float) -> str:
    if p >= 1000:
        return f"{p:.2f}"
    if p >= 1:
        return f"{p:.4f}"
    return f"{p:.6f}"

def bin_price(price: float, mid: float) -> float:
    """
    Agrupa niveles por bins porcentuales sobre el mid:
    bin_size = mid * BIN_PCT/100
    """
    if mid <= 0:
        return price
    step = mid * (BIN_PCT / 100.0)
    if step <= 0:
        return price
    return round(price / step) * step

def calc_imbalance(bids: List[Tuple[float, float]], asks: List[Tuple[float, float]], top_n: int = 50) -> Optional[float]:
    """
    imbalance = bids_notional / (bids_notional + asks_notional) usando top_n niveles.
    """
    if not bids or not asks:
        return None
    bn = 0.0
    an = 0.0
    for p, q in bids[:top_n]:
        bn += p * q
    for p, q in asks[:top_n]:
        an += p * q
    tot = bn + an
    if tot <= 0:
        return None
    return bn / tot


# ============================================================
# SPOOF TRACKER (persistencia de walls)
# ============================================================
class WallTracker:
    """
    Trackea bins grandes y su persistencia en el tiempo.
    Marca como sospechoso si aparece fuerte pero dura poco.
    """
    def __init__(self):
        # key: (symbol, side, bin_price_rounded)
        # val: {first_seen, last_seen, peak_notional}
        self.mem: Dict[Tuple[str, str, float], Dict[str, float]] = {}

    def update(self, symbol: str, side: str, price_bin: float, notional: float, now: float):
        key = (symbol, side, price_bin)
        d = self.mem.get(key)
        if not d:
            self.mem[key] = {"first_seen": now, "last_seen": now, "peak": notional}
        else:
            d["last_seen"] = now
            d["peak"] = max(d["peak"], notional)

    def is_persistent(self, symbol: str, side: str, price_bin: float, now: float) -> bool:
        key = (symbol, side, price_bin)
        d = self.mem.get(key)
        if not d:
            return False
        return (now - d["first_seen"]) >= SPOOF_MIN_PERSIST

    def cleanup(self, now: float, ttl: float = 120.0):
        # limpia bins viejos
        dead = []
        for k, d in self.mem.items():
            if now - d["last_seen"] > ttl:
                dead.append(k)
        for k in dead:
            self.mem.pop(k, None)


tracker = WallTracker()


# ============================================================
# EXCHANGE BOOTSTRAP
# ============================================================
async def make_exchange(name: str):
    name = name.strip()
    if not hasattr(ccxt, name):
        raise RuntimeError(f"Exchange no soportado por ccxt: {name}")
    ex = getattr(ccxt, name)({
        "enableRateLimit": True,
        "options": {"defaultType": "swap"},  # importante para perp
    })
    await ex.load_markets()
    return ex


# ============================================================
# FETCH + AGG
# ============================================================
async def fetch_orderbook(ex, symbol: str, depth: int):
    try:
        ob = await ex.fetch_order_book(symbol, limit=depth)
        bids = [(float(p), float(q)) for p, q in (ob.get("bids") or [])]
        asks = [(float(p), float(q)) for p, q in (ob.get("asks") or [])]
        if not bids or not asks:
            return None
        return bids, asks
    except Exception:
        return None

def aggregate_multi_exchange(symbol: str, books: Dict[str, Tuple[List[Tuple[float,float]], List[Tuple[float,float]]]]) -> Optional[SnapshotAgg]:
    # calcular mid promedio simple usando best bid/ask de cada exchange disponible
    mids = []
    for ex_name, (bids, asks) in books.items():
        if bids and asks:
            mids.append((bids[0][0] + asks[0][0]) / 2.0)
    if not mids:
        return None
    mid = sum(mids) / len(mids)

    # bins: side -> bin_price -> {qty, notional, exchanges}
    bins_bid: Dict[float, Dict] = {}
    bins_ask: Dict[float, Dict] = {}

    for ex_name, (bids, asks) in books.items():
        # agrupar bids
        for p, q in bids:
            bp = bin_price(p, mid)
            d = bins_bid.setdefault(bp, {"qty": 0.0, "notional": 0.0, "ex": set()})
            d["qty"] += q
            d["notional"] += p * q
            d["ex"].add(ex_name)

        # agrupar asks
        for p, q in asks:
            ap = bin_price(p, mid)
            d = bins_ask.setdefault(ap, {"qty": 0.0, "notional": 0.0, "ex": set()})
            d["qty"] += q
            d["notional"] += p * q
            d["ex"].add(ex_name)

    # ordenar por notional desc y filtrar mínimo
    bid_walls = [
        Wall("bid", price, data["qty"], data["notional"], sorted(list(data["ex"])))
        for price, data in bins_bid.items()
        if data["notional"] >= MIN_WALL_NOTIONAL
    ]
    ask_walls = [
        Wall("ask", price, data["qty"], data["notional"], sorted(list(data["ex"])))
        for price, data in bins_ask.items()
        if data["notional"] >= MIN_WALL_NOTIONAL
    ]

    bid_walls.sort(key=lambda w: w.notional, reverse=True)
    ask_walls.sort(key=lambda w: w.notional, reverse=True)

    # imbalance usando top N niveles (sumando por exchange ya lo tenemos)
    # tomamos una aproximación: reconstruimos listas "pseudo" por bins cercanos al mid
    # (solo para imbalance rápido)
    bids_flat = []
    asks_flat = []
    for price, data in bins_bid.items():
        bids_flat.append((price, data["qty"]))
    for price, data in bins_ask.items():
        asks_flat.append((price, data["qty"]))
    bids_flat.sort(key=lambda x: x[0], reverse=True)
    asks_flat.sort(key=lambda x: x[0])

    imb = calc_imbalance(bids_flat, asks_flat, top_n=ORDERBOOK_TOP_LEVELS_FOR_IMBALANCE)

    return SnapshotAgg(
        symbol=symbol,
        mid=mid,
        bids=bid_walls[:TOP_WALLS],
        asks=ask_walls[:TOP_WALLS],
        imbalance_top=imb
    )


def print_snapshot(s: SnapshotAgg, now: float):
    imb = f"{(s.imbalance_top*100):.1f}%" if s.imbalance_top is not None else "N/A"
    print(f"\n=== {s.symbol} | mid {fmt_price(s.mid)} | imbalance(top) {imb} | BIN {BIN_PCT}% | t={time.strftime('%H:%M:%S')} ===")

    def wall_line(w: Wall) -> str:
        persistent = tracker.is_persistent(s.symbol, w.side, w.price, now)
        flag = "✅" if persistent else "⚠️"
        return f"{flag} {w.side.upper():3} @ {fmt_price(w.price)} | notional {human(w.notional)} | qty {human(w.qty)} | ex={','.join(w.exchanges)}"

    print(">> TOP BID WALLS (soportes)")
    if not s.bids:
        print("  (none)")
    for w in s.bids:
        print("  " + wall_line(w))

    print(">> TOP ASK WALLS (resistencias)")
    if not s.asks:
        print("  (none)")
    for w in s.asks:
        print("  " + wall_line(w))


# ============================================================
# MAIN LOOP
# ============================================================
async def main():
    exchanges = {}
    for name in EXCHANGES:
        name = name.strip()
        try:
            exchanges[name] = await make_exchange(name)
            print(f"✅ exchange cargado: {name}")
        except Exception as e:
            print(f"❌ no pude cargar {name}: {e}")

    if not exchanges:
        raise RuntimeError("No hay exchanges disponibles. Revisá EXCHANGES.")

    counter = 0

    try:
        while True:
            now = time.time()
            tracker.cleanup(now)

            for symbol in SYMBOLS:
                symbol = symbol.strip()
                books = {}

                # fetch paralelo por exchange
                tasks = []
                keys = []
                for ex_name, ex in exchanges.items():
                    # si el símbolo no existe en el exchange, lo salteamos
                    if symbol not in ex.markets:
                        continue
                    tasks.append(fetch_orderbook(ex, symbol, DEPTH))
                    keys.append(ex_name)

                if not tasks:
                    continue

                results = await asyncio.gather(*tasks, return_exceptions=True)
                for ex_name, res in zip(keys, results):
                    if isinstance(res, Exception) or res is None:
                        continue
                    books[ex_name] = res

                if not books:
                    continue

                snap = aggregate_multi_exchange(symbol, books)
                if not snap:
                    continue

                # actualizar tracker con walls (para heurística anti-spoof)
                for w in snap.bids + snap.asks:
                    tracker.update(symbol, w.side, w.price, w.notional, now)

                print_snapshot(snap, now)
                await asyncio.sleep(0.15)

            counter += 1
            await asyncio.sleep(REFRESH_SEC)

    finally:
        for ex in exchanges.values():
            try:
                await ex.close()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
