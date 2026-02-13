API_KEY = ""
API_SECRET = ""

# === Qué escanear ===
INTERVAL = "4h"          # "1m","3m","5m","15m","30m","1h","2h","4h","6h","8h","12h","1d"
BARS_BACK = 365          # cuántas velas mirar hacia atrás (para % y bandas)

SIDE = "ALL"             # "BUY", "SELL", "ALL"

# === EMAs porcentuales (tipo Scalping Sniper) ===
EMA_LEN = 100            # EMA central
PCT_BASE = 1.618         # porcentaje base por banda (1.618% por defecto)
BANDS = [1, 2, 3]        # 1×, 2×, 3×

# === (Opcional) Filtros RSI ===
USE_RSI_FILTERS = True
RSI14_LEN = 14
RSI14_MIN = 30
RSI14_MAX = 70
USE_RSI_TREND = True
RSI180_LEN = 180
RSI_TREND_LONG = 50      # BUY: RSI180 >= 50
RSI_TREND_SHORT = 50     # SELL: RSI180 <= 50

# === Filtro de Volumen (en USD/USDT, "quote volume") ===
VOLUME_FILTER_ENABLED = True
VOLUME_MIN_USD = 50_000_000   # 100 millones
VOLUME_LOOKBACK_HOURS = 24     # ventana de cálculo (ej. 24h)
VOLUME_INTERVAL = "1h"         # timeframe para sumar volumen (1h recomendado)
