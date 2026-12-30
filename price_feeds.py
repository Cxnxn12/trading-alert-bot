import asyncio
import json
import logging
import time
from typing import Callable, Dict, Optional, Set, Tuple

import websockets

log = logging.getLogger("alert_bot.feeds")

DERIV_WS_URL = "wss://api.derivws.com/trading/v1/options/ws/public"

# Catalogue complet & alias pratiques -> symbole exact Deriv
DERIV_ALIASES = {
    # --- Métaux (XAUUSD conservé en priorité !) ---
    "XAUUSD": "frxXAUUSD",
    "XAU": "frxXAUUSD",
    "GOLD": "frxXAUUSD",
    "OR": "frxXAUUSD",
    "XAGUSD": "frxXAGUSD",
    "SILVER": "frxXAGUSD",
    "XPTUSD": "frxXPTUSD",
    "XPDUSD": "frxXPDUSD",

    # --- Forex Peu Volatiles (Crosses calmes + Majeures stables) & autres paires Deriv ---
    "EURGBP": "frxEURGBP",
    "EURCHF": "frxEURCHF",
    "AUDCHF": "frxAUDCHF",
    "AUDNZD": "frxAUDNZD",
    "AUDCAD": "frxAUDCAD",
    "EURCAD": "frxEURCAD",
    "USDCHF": "frxUSDCHF",
    "AUDUSD": "frxAUDUSD",
    "NZDUSD": "frxNZDUSD",
    "USDCAD": "frxUSDCAD",
    "EURUSD": "frxEURUSD",
    "GBPCHF": "frxGBPCHF",
    "GBPCAD": "frxGBPCAD",
    "EURNZD": "frxEURNZD",
    "EURAUD": "frxEURAUD",
    "AUDJPY": "frxAUDJPY",
    "NZDJPY": "frxNZDJPY",
    "GBPUSD": "frxGBPUSD",
    "USDJPY": "frxUSDJPY",
    "EURJPY": "frxEURJPY",
    "GBPJPY": "frxGBPJPY",
    "GBPAUD": "frxGBPAUD",
    "GBPNZD": "frxGBPNZD",
    "USDMXN": "frxUSDMXN",
    "USDPLN": "frxUSDPLN",

    # --- Crypto Deriv ---
    "BTCUSD": "cryBTCUSD",
    "ETHUSD": "cryETHUSD",

    # --- Tous les Indices Volatility Deriv (Classiques & 1s) ---
    "V10": "R_10",
    "V25": "R_25",
    "V50": "R_50",
    "V75": "R_75",
    "V100": "R_100",
    "V10_1S": "1HZ10V",
    "V15_1S": "1HZ15V",
    "V25_1S": "1HZ25V",
    "V30_1S": "1HZ30V",
    "V50_1S": "1HZ50V",
    "V75_1S": "1HZ75V",
    "V90_1S": "1HZ90V",
    "V100_1S": "1HZ100V",

    # --- Tous les Step Indices Deriv (100 à 500) ---
    "STEP": "stpRNG",
    "STEP100": "stpRNG",
    "STEP200": "stpRNG2",
    "STEP300": "stpRNG3",
    "STEP400": "stpRNG4",
    "STEP500": "stpRNG5",

    # --- Tous les Indices Boom Deriv (50 à 1000) ---
    "BOOM50": "BOOM50",
    "BOOM99": "BOOM99",
    "BOOM100": "BOOM100",
    "BOOM150": "BOOM150N",
    "BOOM150N": "BOOM150N",
    "BOOM200": "BOOM200",
    "BOOM300": "BOOM300N",
    "BOOM300N": "BOOM300N",
    "BOOM500": "BOOM500",
    "BOOM600": "BOOM600",
    "BOOM900": "BOOM900",
    "BOOM1000": "BOOM1000",

    # --- Tous les Indices Crash Deriv (50 à 1000) ---
    "CRASH50": "CRASH50",
    "CRASH99": "CRASH99",
    "CRASH100": "CRASH100",
    "CRASH150": "CRASH150N",
    "CRASH150N": "CRASH150N",
    "CRASH200": "CRASH200",
    "CRASH300": "CRASH300N",
    "CRASH300N": "CRASH300N",
    "CRASH500": "CRASH500",
    "CRASH600": "CRASH600",
    "CRASH900": "CRASH900",
    "CRASH1000": "CRASH1000",

    # --- Tous les Jump Indices Deriv (10 à 100) ---
    "JUMP10": "JD10",
    "JUMP25": "JD25",
    "JUMP50": "JD50",
    "JUMP75": "JD75",
    "JUMP100": "JD100",

    # --- Range Break & Daily Reset (Bull / Bear) ---
    "RANGE100": "RB100",
    "RANGE200": "RB200",
    "BULL": "RDBULL",
    "BEAR": "RDBEAR",

    # --- Baskets Deriv ---
    "GOLD_BASKET": "WLDXAU",
    "USD_BASKET": "WLDUSD",
    "EUR_BASKET": "WLDEUR",
    "GBP_BASKET": "WLDGBP",
    "AUD_BASKET": "WLDAUD",

    # --- Indices Boursiers Deriv (OTC) ---
    "US30": "OTC_DJI",
    "NAS100": "OTC_NDX",
    "USTECH100": "OTC_NDX",
    "US500": "OTC_SPC",
    "GER40": "OTC_GDAXI",
    "DE40": "OTC_GDAXI",
    "UK100": "OTC_FTSE",
    "FRA40": "OTC_FCHI",
    "JP225": "OTC_N225",
    "EU50": "OTC_SX5E",
    "AUS200": "OTC_AS51",
    "NL25": "OTC_AEX",
    "SWISS20": "OTC_SSMI",
    "HK50": "OTC_HSI",
}

# Respect de la casse exacte exigée par l'API Deriv (ex: stpRNG, frxXAUUSD, cryBTCUSD)
EXACT_CASE_DERIV = {
    "STPRNG": "stpRNG",
    "STPRNG2": "stpRNG2",
    "STPRNG3": "stpRNG3",
    "STPRNG4": "stpRNG4",
    "STPRNG5": "stpRNG5",
}

FRIENDLY_DISPLAY = {
    "frxXAUUSD": "XAUUSD",
    "frxXAGUSD": "XAGUSD",
    "stpRNG": "Step 100 (stpRNG)",
    "stpRNG2": "Step 200 (stpRNG2)",
    "stpRNG3": "Step 300 (stpRNG3)",
    "stpRNG4": "Step 400 (stpRNG4)",
    "stpRNG5": "Step 500 (stpRNG5)",
    "BOOM150N": "BOOM150N",
    "BOOM300N": "BOOM300N",
    "CRASH150N": "CRASH150N",
    "CRASH300N": "CRASH300N",
}

MT5_KEYWORDS = ("GAINX", "PAINX", "FX VOL", "SFX VOL", "FLIPX", "SYNTX")


def resolve_symbol(raw_symbol: str, source: str = "AUTO") -> Tuple[str, str, str]:
    """
    Retourne (source_finale, backend_symbol, display_symbol).
    source_finale est 'DERIV' ou 'MT5'.
    """
    clean = (raw_symbol or "").strip()
    upper = clean.upper().replace("/", "").replace(" ", "")
    upper_spaced = clean.upper().strip()
    src = (source or "AUTO").upper().strip()

    if src == "MT5":
        return "MT5", clean, clean

    if src == "AUTO":
        for kw in MT5_KEYWORDS:
            if kw in upper_spaced:
                return "MT5", clean, clean

    # Par défaut : DERIV
    if upper in EXACT_CASE_DERIV:
        backend = EXACT_CASE_DERIV[upper]
        return "DERIV", backend, FRIENDLY_DISPLAY.get(backend, backend)

    if upper in DERIV_ALIASES:
        backend = DERIV_ALIASES[upper]
        disp = FRIENDLY_DISPLAY.get(backend)
        if not disp:
            disp = backend[3:] if backend.startswith(("frx", "cry")) else upper
        return "DERIV", backend, disp

    if clean.lower().startswith("frx") or clean.lower().startswith("cry"):
        prefix = clean[:3].lower()
        rest = clean[3:].upper()
        backend = prefix + rest
        return "DERIV", backend, rest

    return "DERIV", clean, FRIENDLY_DISPLAY.get(clean, clean)


class PriceFeedManager:
    """
    Gère en temps réel :
    1. Le flux WebSocket Deriv (XAUUSD, Forex peu volatils, TOUS les indices Deriv)
    2. Le flux MetaTrader 5 (librairie Python MetaTrader5 ou pont EA MQL5)
    """

    def __init__(self, on_tick: Callable[[str, str, float, dict], asyncio.Future]):
        self.on_tick = on_tick
        self.prices: Dict[str, dict] = {}
        self.wanted_deriv: Set[str] = {
            "frxXAUUSD",
            "frxEURGBP",
            "frxEURCHF",
            "frxEURUSD",
            "R_10",
            "1HZ10V",
            "stpRNG",
            "R_75",
        }
        self.wanted_mt5: Set[str] = set()

        self.deriv_connected: bool = False
        self.deriv_last_msg_ts: float = 0.0
        self.deriv_subscribed: Set[str] = set()
        self.deriv_closed_symbols: Dict[str, str] = {}
        self._ws = None
        self._sub_queue: asyncio.Queue = asyncio.Queue()

        self.mt5_mode: str = "attente_ea"
        self.mt5_last_seen_ts: float = 0.0
        self._mt5_py_available: bool = False
        self._running: bool = False

    def ensure_watched(self, source: str, backend_symbol: str) -> None:
        if source == "DERIV":
            if backend_symbol not in self.wanted_deriv:
                self.wanted_deriv.add(backend_symbol)
            if backend_symbol not in self.deriv_subscribed:
                try:
                    self._sub_queue.put_nowait(backend_symbol)
                except Exception:
                    pass
        elif source == "MT5":
            self.wanted_mt5.add(backend_symbol)

    def get_price(self, source: str, backend_symbol: str) -> Optional[dict]:
        key = f"{source}:{backend_symbol}"
        if key in self.prices:
            return self.prices[key]
        target = f"{source}:{backend_symbol}".upper()
        for k, v in self.prices.items():
            if k.upper() == target:
                return v
        return None

    async def ingest_mt5_ticks(self, ticks: list) -> int:
        now = time.time()
        self.mt5_last_seen_ts = now
        if self.mt5_mode == "attente_ea":
            self.mt5_mode = "ea_bridge"

        count = 0
        for item in ticks:
            sym = str(item.get("symbol", "")).strip()
            if not sym:
                continue
            bid = item.get("bid")
            ask = item.get("ask")
            price = item.get("price")
            if price is None:
                price = bid if bid is not None else ask
            if price is None:
                continue
            price_f = float(price)
            info = {
                "source": "MT5",
                "symbol": sym,
                "price": price_f,
                "bid": float(bid) if bid is not None else price_f,
                "ask": float(ask) if ask is not None else price_f,
                "ts": now,
                "market_closed": False,
            }
            self.prices[f"MT5:{sym}"] = info
            count += 1
            await self.on_tick("MT5", sym, price_f, info)
        return count

    async def start(self) -> None:
        self._running = True
        asyncio.create_task(self._deriv_loop())
        asyncio.create_task(self._deriv_retry_closed_loop())
        asyncio.create_task(self._mt5_python_loop())

    async def _send_deriv_sub(self, ws, sym: str) -> None:
        await ws.send(json.dumps({"ticks": sym, "subscribe": 1}))

    async def _fetch_deriv_last_price(self, ws, sym: str) -> None:
        await ws.send(
            json.dumps(
                {
                    "ticks_history": sym,
                    "count": 1,
                    "end": "latest",
                    "style": "ticks",
                }
            )
        )

    async def _deriv_retry_closed_loop(self) -> None:
        while self._running:
            await asyncio.sleep(45)
            if self.deriv_connected and self._ws and self.deriv_closed_symbols:
                for sym in list(self.deriv_closed_symbols.keys()):
                    try:
                        await self._send_deriv_sub(self._ws, sym)
                    except Exception:
                        break

    async def _deriv_loop(self) -> None:
        while self._running:
            try:
                async with websockets.connect(
                    DERIV_WS_URL,
                    additional_headers={"Origin": "https://app.deriv.com"},
                    open_timeout=15,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    self._ws = ws
                    self.deriv_connected = True
                    self.deriv_subscribed.clear()
                    log.info("Connecté au flux temps réel Deriv")

                    while not self._sub_queue.empty():
                        try:
                            self._sub_queue.get_nowait()
                        except Exception:
                            break

                    for sym in list(self.wanted_deriv):
                        await self._send_deriv_sub(ws, sym)
                        self.deriv_subscribed.add(sym)

                    async def sub_worker():
                        while self.deriv_connected:
                            sym = await self._sub_queue.get()
                            if sym not in self.deriv_subscribed:
                                await self._send_deriv_sub(ws, sym)
                                self.deriv_subscribed.add(sym)

                    worker_task = asyncio.create_task(sub_worker())
                    try:
                        async for raw in ws:
                            self.deriv_last_msg_ts = time.time()
                            data = json.loads(raw)
                            msg_type = data.get("msg_type")

                            if "error" in data:
                                err = data["error"]
                                code = err.get("code", "")
                                echo = data.get("echo_req", {})
                                sym = echo.get("ticks") or echo.get("ticks_history")
                                if sym and code == "MarketIsClosed":
                                    self.deriv_closed_symbols[sym] = err.get("message", "Marché fermé")
                                    self.deriv_subscribed.discard(sym)
                                    await self._fetch_deriv_last_price(ws, sym)
                                elif sym:
                                    log.warning("Erreur Deriv sur %s: %s", sym, err.get("message"))
                                continue

                            if msg_type == "tick" and "tick" in data:
                                t = data["tick"]
                                sym = t.get("symbol")
                                quote = float(t.get("quote"))
                                bid = float(t.get("bid", quote))
                                ask = float(t.get("ask", quote))
                                self.deriv_closed_symbols.pop(sym, None)
                                info = {
                                    "source": "DERIV",
                                    "symbol": sym,
                                    "price": quote,
                                    "bid": bid,
                                    "ask": ask,
                                    "ts": time.time(),
                                    "market_closed": False,
                                }
                                self.prices[f"DERIV:{sym}"] = info
                                await self.on_tick("DERIV", sym, quote, info)

                            elif msg_type == "history" and "history" in data:
                                echo = data.get("echo_req", {})
                                sym = echo.get("ticks_history")
                                prices = data["history"].get("prices") or []
                                if sym and prices:
                                    quote = float(prices[-1])
                                    info = {
                                        "source": "DERIV",
                                        "symbol": sym,
                                        "price": quote,
                                        "bid": quote,
                                        "ask": quote,
                                        "ts": time.time(),
                                        "market_closed": sym in self.deriv_closed_symbols,
                                        "closed_msg": self.deriv_closed_symbols.get(sym, ""),
                                    }
                                    self.prices[f"DERIV:{sym}"] = info
                    finally:
                        worker_task.cancel()

            except Exception as exc:
                log.warning("Déconnexion Deriv WS (%s), reconnexion dans 3s...", exc)
            finally:
                self.deriv_connected = False
                self._ws = None
            await asyncio.sleep(3)

    async def _mt5_python_loop(self) -> None:
        try:
            import MetaTrader5 as mt5  # type: ignore
        except ImportError:
            return

        self._mt5_py_available = True
        initialized = False
        while self._running:
            try:
                if not initialized:
                    initialized = bool(mt5.initialize())
                    if initialized:
                        self.mt5_mode = "python_direct"
                        log.info("Connecté directement au terminal MetaTrader 5 local via Python")
                    else:
                        await asyncio.sleep(5)
                        continue

                ticks_batch = []
                for sym in list(self.wanted_mt5):
                    mt5.symbol_select(sym, True)
                    tick = mt5.symbol_info_tick(sym)
                    if tick is not None and (tick.bid > 0 or tick.ask > 0):
                        price = tick.bid if tick.bid > 0 else tick.ask
                        ticks_batch.append(
                            {
                                "symbol": sym,
                                "bid": tick.bid,
                                "ask": tick.ask,
                                "price": price,
                            }
                        )
                if ticks_batch:
                    await self.ingest_mt5_ticks(ticks_batch)
            except Exception as exc:
                log.warning("Erreur boucle MT5 Python: %s", exc)
                initialized = False
            await asyncio.sleep(0.8)

    def status_dict(self) -> dict:
        now = time.time()
        mt5_online = (now - self.mt5_last_seen_ts) < 12.0
        return {
            "deriv_connected": self.deriv_connected,
            "deriv_symbols_count": len(self.prices),
            "mt5_connected": mt5_online,
            "mt5_mode": self.mt5_mode if mt5_online else "attente_ea",
            "mt5_last_seen_sec": round(now - self.mt5_last_seen_ts, 1) if self.mt5_last_seen_ts else None,
        }
