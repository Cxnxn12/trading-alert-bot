import asyncio
import hmac
import json
import logging
import os
import sqlite3
import struct
import time
import zlib
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set

from dotenv import dotenv_values, load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from cloud_sync import SupabaseStateSync
from notifier import fmt_price, play_pc_beep, send_discord_alert, send_discord_test
from price_feeds import PriceFeedManager, resolve_symbol

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("alert_bot")

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "alerts.db"
STATIC_DIR = BASE_DIR / "static"

load_dotenv(BASE_DIR / ".env")

ADMIN_PIN = os.getenv("ADMIN_PIN", "").strip()
MT5_BRIDGE_TOKEN = os.getenv("MT5_BRIDGE_TOKEN", "").strip()
IS_CLOUD = bool(os.getenv("RENDER") or os.getenv("PORT"))

cloud = SupabaseStateSync()


# ---------------------------------------------------------------------------
# Sécurité (Code PIN Web & Token Pont MT5)
# ---------------------------------------------------------------------------
def check_pin_valid(pin_header: Optional[str]) -> bool:
    if not ADMIN_PIN:
        return True
    provided = (pin_header or "").strip()
    return bool(provided) and hmac.compare_digest(provided, ADMIN_PIN)


def require_admin_pin(x_admin_pin: Optional[str] = Header(default=None)) -> None:
    if not check_pin_valid(x_admin_pin):
        raise HTTPException(
            status_code=401,
            detail="Code PIN requis ou incorrect. Clique sur 🔒 Déverrouiller en haut de la page.",
        )


def require_mt5_token(x_bridge_token: Optional[str] = Header(default=None)) -> None:
    if not MT5_BRIDGE_TOKEN:
        return
    provided = (x_bridge_token or "").strip()
    if not provided or not hmac.compare_digest(provided, MT5_BRIDGE_TOKEN):
        raise HTTPException(status_code=401, detail="MT5_BRIDGE_TOKEN invalide")


# ---------------------------------------------------------------------------
# Base de données SQLite locale + Migration TP/SL optionnels + Synchro Supabase
# ---------------------------------------------------------------------------
def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                symbol TEXT NOT NULL,
                display_symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                entry REAL NOT NULL,
                tp REAL,
                sl REAL,
                note TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'WAITING_ENTRY',
                initial_price REAL,
                last_price REAL,
                created_at TEXT NOT NULL,
                entry_hit_at TEXT,
                closed_at TEXT
            )
            """
        )

        # Migration douce si l'ancienne table avait tp/sl en NOT NULL
        cols = conn.execute("PRAGMA table_info(alerts)").fetchall()
        tp_notnull = any(c["name"] == "tp" and c["notnull"] == 1 for c in cols)
        if tp_notnull:
            conn.execute("ALTER TABLE alerts RENAME TO alerts_old")
            conn.execute(
                """
                CREATE TABLE alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    display_symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    entry REAL NOT NULL,
                    tp REAL,
                    sl REAL,
                    note TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'WAITING_ENTRY',
                    initial_price REAL,
                    last_price REAL,
                    created_at TEXT NOT NULL,
                    entry_hit_at TEXT,
                    closed_at TEXT
                )
                """
            )
            conn.execute(
                """
                INSERT INTO alerts
                (id, source, symbol, display_symbol, direction, entry, tp, sl, note, status,
                 initial_price, last_price, created_at, entry_hit_at, closed_at)
                SELECT id, source, symbol, display_symbol, direction, entry, tp, sl, note, status,
                       initial_price, last_price, created_at, entry_hit_at, closed_at
                FROM alerts_old
                """
            )
            conn.execute("DROP TABLE alerts_old")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                alert_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                direction TEXT NOT NULL,
                event_type TEXT NOT NULL,
                price REAL NOT NULL,
                target_price REAL NOT NULL,
                message TEXT NOT NULL,
                discord_ok INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

        # Restauration automatique depuis Supabase si la base locale est vide
        alerts_cnt = conn.execute("SELECT COUNT(*) AS c FROM alerts").fetchone()["c"]
        if cloud.enabled and alerts_cnt == 0:
            snap = cloud.load_snapshot()
            if snap:
                for a in snap.get("alerts", []):
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO alerts
                        (id, source, symbol, display_symbol, direction, entry, tp, sl, note, status,
                         initial_price, last_price, created_at, entry_hit_at, closed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            a.get("id"),
                            a.get("source", "DERIV"),
                            a.get("symbol", ""),
                            a.get("display_symbol", a.get("symbol", "")),
                            a.get("direction", "POI"),
                            a.get("entry", 0),
                            a.get("tp"),
                            a.get("sl"),
                            a.get("note", ""),
                            a.get("status", "WAITING_ENTRY"),
                            a.get("initial_price"),
                            a.get("last_price"),
                            a.get("created_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                            a.get("entry_hit_at"),
                            a.get("closed_at"),
                        ),
                    )
                for ev in snap.get("events", []):
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO events
                        (id, alert_id, symbol, direction, event_type, price, target_price, message, discord_ok, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ev.get("id"),
                            ev.get("alert_id", 0),
                            ev.get("symbol", ""),
                            ev.get("direction", "POI"),
                            ev.get("event_type", "ENTRY"),
                            ev.get("price", 0),
                            ev.get("target_price", 0),
                            ev.get("message", ""),
                            1 if ev.get("discord_ok") else 0,
                            ev.get("created_at", ""),
                        ),
                    )
                for k, v in (snap.get("settings") or {}).items():
                    conn.execute(
                        "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                        (str(k), str(v)),
                    )

        cur = conn.execute("SELECT value FROM settings WHERE key = 'discord_webhook_url'").fetchone()
        env_wh = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
        if cur is None or (not cur["value"] and env_wh):
            default_wh = env_wh
            if not default_wh:
                smc_env = BASE_DIR.parent / "smc_bot" / ".env"
                if smc_env.exists():
                    vals = dotenv_values(smc_env)
                    default_wh = (vals.get("DISCORD_WEBHOOK_URL") or "").strip()
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                ("discord_webhook_url", default_wh),
            )

        cur_beep = conn.execute("SELECT value FROM settings WHERE key = 'pc_beep_enabled'").fetchone()
        if cur_beep is None:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES ('pc_beep_enabled', ?)",
                ("0" if IS_CLOUD else "1",),
            )


def get_setting(key: str, default: str = "") -> str:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def list_alerts_db() -> List[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM alerts ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]


def list_events_db(limit: int = 40) -> List[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def push_cloud_snapshot() -> None:
    if not cloud.enabled:
        return
    with get_conn() as conn:
        settings_rows = conn.execute("SELECT key, value FROM settings").fetchall()
        settings_map = {r["key"]: r["value"] for r in settings_rows}
    snapshot = {
        "alerts": list_alerts_db(),
        "events": list_events_db(40),
        "settings": settings_map,
    }
    cloud.save_snapshot_async(snapshot)


# ---------------------------------------------------------------------------
# Modèles Pydantic (TP et SL désormais 100% optionnels !)
# ---------------------------------------------------------------------------
class AlertCreate(BaseModel):
    symbol: str = Field(..., min_length=1)
    source: str = Field(default="AUTO")
    direction: str = Field(default="POI", pattern="^(BUY|SELL|POI)$")
    entry: float
    tp: Optional[float] = None
    sl: Optional[float] = None
    note: str = ""
    already_in_trade: bool = False


class AlertUpdate(BaseModel):
    direction: Optional[str] = Field(default=None, pattern="^(BUY|SELL|POI)$")
    entry: float
    tp: Optional[float] = None
    sl: Optional[float] = None
    note: str = ""


class SettingsUpdate(BaseModel):
    discord_webhook_url: str = ""
    pc_beep_enabled: bool = True


class PinCheck(BaseModel):
    pin: str


class MT5TickBatch(BaseModel):
    ticks: List[dict]


# ---------------------------------------------------------------------------
# Gestionnaire Temps Réel (Mémoire + WebSocket Clients)
# ---------------------------------------------------------------------------
active_alerts_cache: Dict[int, dict] = {}
ws_clients: Set[WebSocket] = set()
feeds: Optional[PriceFeedManager] = None
STARTED_AT = datetime.now(timezone.utc).isoformat()


def normalize_and_validate(
    direction: str,
    entry: float,
    tp: Optional[float],
    sl: Optional[float],
    already_in_trade: bool = False,
) -> str:
    """
    Valide les niveaux et déduit automatiquement BUY / SELL si l'utilisateur
    était en mode 'POI' et ajoute un TP ou un SL.
    """
    if entry <= 0:
        raise HTTPException(status_code=400, detail="Le prix d'Entrée doit être supérieur à 0.")
    if tp is not None and tp <= 0:
        raise HTTPException(status_code=400, detail="Le Take Profit (TP) doit être supérieur à 0 (ou laissé vide).")
    if sl is not None and sl <= 0:
        raise HTTPException(status_code=400, detail="Le Stop Loss (SL) doit être supérieur à 0 (ou laissé vide).")

    if already_in_trade and tp is None and sl is None:
        raise HTTPException(
            status_code=400,
            detail="Si tu es déjà en position, indique au moins un TP ou un SL à surveiller.",
        )

    final_dir = direction
    if final_dir == "POI" and (tp is not None or sl is not None):
        if tp is not None:
            final_dir = "BUY" if tp > entry else "SELL"
        elif sl is not None:
            final_dir = "BUY" if sl < entry else "SELL"

    if final_dir == "BUY":
        if tp is not None and tp <= entry:
            raise HTTPException(status_code=400, detail="Pour un BUY (Achat), le Take Profit (TP) doit être supérieur à l'Entrée.")
        if sl is not None and sl >= entry:
            raise HTTPException(status_code=400, detail="Pour un BUY (Achat), le Stop Loss (SL) doit être inférieur à l'Entrée.")
    elif final_dir == "SELL":
        if tp is not None and tp >= entry:
            raise HTTPException(status_code=400, detail="Pour un SELL (Vente), le Take Profit (TP) doit être inférieur à l'Entrée.")
        if sl is not None and sl <= entry:
            raise HTTPException(status_code=400, detail="Pour un SELL (Vente), le Stop Loss (SL) doit être supérieur à l'Entrée.")

    return final_dir


def reload_active_cache() -> None:
    global active_alerts_cache
    all_rows = list_alerts_db()
    active_alerts_cache = {
        r["id"]: r for r in all_rows if r["status"] in ("WAITING_ENTRY", "IN_TRADE")
    }
    if feeds:
        for a in active_alerts_cache.values():
            feeds.ensure_watched(a["source"], a["symbol"])


async def broadcast_ws(payload: dict) -> None:
    if not ws_clients:
        return
    msg = json.dumps(payload)
    dead = []
    for client in list(ws_clients):
        try:
            await client.send_text(msg)
        except Exception:
            dead.append(client)
    for d in dead:
        ws_clients.discard(d)


async def trigger_alert_event(alert: dict, event_type: str, current_price: float) -> None:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    aid = alert["id"]
    disp = alert["display_symbol"]
    direction = alert["direction"]
    has_tp_or_sl = (alert.get("tp") is not None) or (alert.get("sl") is not None)
    dir_lbl = "" if direction == "POI" else f" ({direction})"

    if event_type == "ENTRY":
        target = alert["entry"]
        if has_tp_or_sl:
            new_status = "IN_TRADE"
            msg = f"🎯 ENTRÉE touchée sur {disp}{dir_lbl} à {fmt_price(current_price)} (cible {fmt_price(target)}) — TP/SL actifs"
            alert["status"] = new_status
            alert["entry_hit_at"] = now_str
            with get_conn() as conn:
                conn.execute(
                    "UPDATE alerts SET status = ?, entry_hit_at = ?, last_price = ? WHERE id = ?",
                    (new_status, now_str, current_price, aid),
                )
        else:
            # Alerte Entrée / Zone seule : on avertit le trader pour qu'il guette sa confirmation !
            new_status = "ENTRY_HIT"
            msg = f"👀 ZONE D'ENTRÉE atteinte sur {disp}{dir_lbl} à {fmt_price(current_price)} (niveau {fmt_price(target)}) — Guette ta confirmation !"
            alert["status"] = new_status
            alert["entry_hit_at"] = now_str
            active_alerts_cache.pop(aid, None)
            with get_conn() as conn:
                conn.execute(
                    "UPDATE alerts SET status = ?, entry_hit_at = ?, last_price = ? WHERE id = ?",
                    (new_status, now_str, current_price, aid),
                )
    elif event_type == "TP":
        target = alert["tp"]
        new_status = "TP_HIT"
        msg = f"✅ TAKE PROFIT touché sur {disp}{dir_lbl} à {fmt_price(current_price)} (TP {fmt_price(target)})"
        alert["status"] = new_status
        alert["closed_at"] = now_str
        active_alerts_cache.pop(aid, None)
        with get_conn() as conn:
            conn.execute(
                "UPDATE alerts SET status = ?, closed_at = ?, last_price = ? WHERE id = ?",
                (new_status, now_str, current_price, aid),
            )
    else:  # SL
        target = alert["sl"]
        new_status = "SL_HIT"
        msg = f"🛑 STOP LOSS touché sur {disp}{dir_lbl} à {fmt_price(current_price)} (SL {fmt_price(target)})"
        alert["status"] = new_status
        alert["closed_at"] = now_str
        active_alerts_cache.pop(aid, None)
        with get_conn() as conn:
            conn.execute(
                "UPDATE alerts SET status = ?, closed_at = ?, last_price = ? WHERE id = ?",
                (new_status, now_str, current_price, aid),
            )

    log.info(msg)

    if not IS_CLOUD and get_setting("pc_beep_enabled", "1") == "1":
        play_pc_beep(event_type)

    webhook_url = get_setting("discord_webhook_url", "") or os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    discord_ok = False
    if webhook_url:
        discord_ok, _ = await asyncio.to_thread(
            send_discord_alert, webhook_url, dict(alert), event_type, current_price
        )

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO events (alert_id, symbol, direction, event_type, price, target_price, message, discord_ok, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                aid,
                disp,
                direction,
                event_type,
                current_price,
                target,
                msg,
                1 if discord_ok else 0,
                now_str,
            ),
        )
        event_id = cur.lastrowid

    push_cloud_snapshot()

    event_obj = {
        "id": event_id,
        "alert_id": aid,
        "symbol": disp,
        "direction": direction,
        "event_type": event_type,
        "price": current_price,
        "target_price": target,
        "message": msg,
        "discord_ok": discord_ok,
        "created_at": now_str,
    }

    await broadcast_ws(
        {
            "type": "alert_triggered",
            "event": event_obj,
            "alert": dict(alert),
        }
    )


async def on_price_tick(source: str, symbol: str, price: float, info: dict) -> None:
    await broadcast_ws(
        {
            "type": "tick",
            "source": source,
            "symbol": symbol,
            "price": price,
            "bid": info.get("bid", price),
            "ask": info.get("ask", price),
            "ts": info.get("ts", time.time()),
        }
    )

    sym_upper = symbol.upper()
    for aid, alert in list(active_alerts_cache.items()):
        if alert["source"] != source or alert["symbol"].upper() != sym_upper:
            continue

        prev_price = alert.get("last_price")
        init_price = alert.get("initial_price")
        alert["last_price"] = price

        if init_price is None:
            alert["initial_price"] = price
            init_price = price
            with get_conn() as conn:
                conn.execute(
                    "UPDATE alerts SET initial_price = ?, last_price = ? WHERE id = ?",
                    (price, price, aid),
                )
            if alert["status"] == "WAITING_ENTRY" and abs(price - alert["entry"]) <= 1e-9:
                await trigger_alert_event(alert, "ENTRY", price)
            continue

        status = alert["status"]
        entry = alert["entry"]
        tp = alert.get("tp")
        sl = alert.get("sl")
        direction = alert["direction"]

        if status == "WAITING_ENTRY":
            hit_entry = False
            if init_price > entry and price <= entry:
                hit_entry = True
            elif init_price < entry and price >= entry:
                hit_entry = True
            elif prev_price is not None and (
                (prev_price <= entry <= price) or (price <= entry <= prev_price)
            ):
                hit_entry = True

            if hit_entry:
                await trigger_alert_event(alert, "ENTRY", price)

        elif status == "IN_TRADE":
            if direction == "BUY":
                if tp is not None and price >= tp:
                    await trigger_alert_event(alert, "TP", price)
                elif sl is not None and price <= sl:
                    await trigger_alert_event(alert, "SL", price)
            elif direction == "SELL":
                if tp is not None and price <= tp:
                    await trigger_alert_event(alert, "TP", price)
                elif sl is not None and price >= sl:
                    await trigger_alert_event(alert, "SL", price)


def _write_icon_png(path: Path, size: int) -> None:
    rows = []
    cx = cy = (size - 1) / 2.0
    r_bg = size * 0.48
    corner = size * 0.22
    for y in range(size):
        row = bytearray([0])
        for x in range(size):
            dx = max(abs(x - cx) - (r_bg - corner), 0.0)
            dy = max(abs(y - cy) - (r_bg - corner), 0.0)
            if dx * dx + dy * dy > corner * corner:
                row.extend((0, 0, 0, 0))
                continue
            dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 / (size * 0.5)
            t = (x + y) / (2.0 * size)
            r, g, b = int(15 + 25 * t), int(23 + 42 * t), int(45 + 110 * t)
            if 0.56 <= dist <= 0.66:
                r, g, b = 59, 130, 246
            elif 0.34 <= dist <= 0.43:
                r, g, b = 16, 185, 129
            elif dist <= 0.17:
                r, g, b = 245, 158, 11
            elif (abs(x - cx) <= size * 0.022 and 0.22 <= dist <= 0.76) or (
                abs(y - cy) <= size * 0.022 and 0.22 <= dist <= 0.76
            ):
                r, g, b = 147, 197, 253
            row.extend((r, g, b, 255))
        rows.append(bytes(row))

    raw = b"".join(rows)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack("!I", len(data))
            + tag
            + data
            + struct.pack("!I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack("!IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw, 9)) + _chunk(b"IEND", b"")
    path.write_bytes(png)


def ensure_pwa_icons() -> None:
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    for sz in (192, 512):
        p = STATIC_DIR / f"icon-{sz}.png"
        if not p.exists():
            _write_icon_png(p, sz)


# ---------------------------------------------------------------------------
# Cycle de vie FastAPI
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    global feeds
    ensure_pwa_icons()
    init_db()
    feeds = PriceFeedManager(on_tick=on_price_tick)
    reload_active_cache()
    await feeds.start()
    yield


app = FastAPI(title="Trading Alert Bot", lifespan=lifespan)
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index():
    target = STATIC_DIR / "index.html"
    if not target.exists():
        target = BASE_DIR / "index.html"
    return FileResponse(target)


@app.get("/manifest.json")
async def pwa_manifest():
    return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")


@app.get("/sw.js")
async def pwa_service_worker():
    return FileResponse(
        STATIC_DIR / "sw.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.api_route("/health", methods=["GET", "HEAD"])
async def health_check(request: Request):
    if request.method == "HEAD":
        return Response(status_code=200)
    return {
        "ok": True,
        "started_at": STARTED_AT,
        "active_alerts": len(active_alerts_cache),
        "deriv_connected": feeds.deriv_connected if feeds else False,
        "supabase_enabled": cloud.enabled,
        "supabase_last_sync_ok": cloud.last_sync_ok,
    }


@app.post("/api/verify-pin")
async def verify_pin(body: PinCheck):
    if not check_pin_valid(body.pin):
        raise HTTPException(status_code=401, detail="Code PIN incorrect")
    return {"ok": True}


@app.get("/api/state")
async def get_state(x_admin_pin: Optional[str] = Header(default=None)):
    alerts = list_alerts_db()
    if feeds:
        for a in alerts:
            p = feeds.get_price(a["source"], a["symbol"])
            if p:
                a["live_price"] = p["price"]
                a["market_closed"] = p.get("market_closed", False)
            else:
                a["live_price"] = a.get("last_price")
                a["market_closed"] = False

    unlocked = check_pin_valid(x_admin_pin)
    wh = get_setting("discord_webhook_url", "")
    st = feeds.status_dict() if feeds else {}
    st["supabase_enabled"] = cloud.enabled
    st["supabase_ok"] = cloud.last_sync_ok

    return {
        "alerts": alerts,
        "events": list_events_db(40),
        "prices": feeds.prices if feeds else {},
        "status": st,
        "auth": {
            "pin_required": bool(ADMIN_PIN),
            "unlocked": unlocked,
        },
        "settings": {
            "discord_webhook_url": wh if unlocked else "",
            "discord_configured": bool(wh.strip()),
            "pc_beep_enabled": get_setting("pc_beep_enabled", "1") == "1",
        },
    }


@app.get("/api/quote")
async def get_quote(symbol: str, source: str = "AUTO"):
    src, backend_sym, disp_sym = resolve_symbol(symbol, source)
    if feeds:
        feeds.ensure_watched(src, backend_sym)
        p = feeds.get_price(src, backend_sym)
        if p is None and src == "DERIV":
            for _ in range(12):
                await asyncio.sleep(0.2)
                p = feeds.get_price(src, backend_sym)
                if p is not None:
                    break
        if p:
            return {
                "found": True,
                "source": src,
                "symbol": backend_sym,
                "display_symbol": disp_sym,
                "price": p["price"],
                "market_closed": p.get("market_closed", False),
            }
    return {
        "found": False,
        "source": src,
        "symbol": backend_sym,
        "display_symbol": disp_sym,
        "price": None,
    }


@app.post("/api/alerts", dependencies=[Depends(require_admin_pin)])
async def create_alert(body: AlertCreate):
    final_dir = normalize_and_validate(
        body.direction, body.entry, body.tp, body.sl, body.already_in_trade
    )
    src, backend_sym, disp_sym = resolve_symbol(body.symbol, body.source)

    init_price = None
    if feeds:
        feeds.ensure_watched(src, backend_sym)
        p = feeds.get_price(src, backend_sym)
        if p and not p.get("market_closed", False):
            init_price = p["price"]

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    status = "IN_TRADE" if body.already_in_trade else "WAITING_ENTRY"
    entry_hit_at = now_str if body.already_in_trade else None

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO alerts (source, symbol, display_symbol, direction, entry, tp, sl, note, status, initial_price, last_price, created_at, entry_hit_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                src,
                backend_sym,
                disp_sym,
                final_dir,
                body.entry,
                body.tp,
                body.sl,
                body.note.strip(),
                status,
                init_price,
                init_price,
                now_str,
                entry_hit_at,
            ),
        )
        new_id = cur.lastrowid
        row = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (new_id,)).fetchone())

    active_alerts_cache[new_id] = row
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"})
    return row


@app.put("/api/alerts/{alert_id}", dependencies=[Depends(require_admin_pin)])
async def update_alert(alert_id: int, body: AlertUpdate):
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Alerte introuvable")
        base_dir = body.direction or existing["direction"]
        final_dir = normalize_and_validate(base_dir, body.entry, body.tp, body.sl, False)

        init_price = existing["last_price"] or existing["initial_price"]
        new_status = existing["status"]
        # Si la zone d'entrée avait été atteinte (ENTRY_HIT) et que le trader ajoute maintenant son TP et/ou SL après confirmation :
        if new_status == "ENTRY_HIT" and (body.tp is not None or body.sl is not None):
            new_status = "IN_TRADE"

        conn.execute(
            "UPDATE alerts SET direction = ?, entry = ?, tp = ?, sl = ?, note = ?, initial_price = ?, status = ? WHERE id = ?",
            (final_dir, body.entry, body.tp, body.sl, body.note.strip(), init_price, new_status, alert_id),
        )
        updated = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone())

    if updated["status"] in ("WAITING_ENTRY", "IN_TRADE"):
        active_alerts_cache[alert_id] = updated
        if feeds:
            feeds.ensure_watched(updated["source"], updated["symbol"])
    else:
        active_alerts_cache.pop(alert_id, None)

    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"})
    return updated


@app.post("/api/alerts/{alert_id}/rearm", dependencies=[Depends(require_admin_pin)])
async def rearm_alert(alert_id: int):
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Alerte introuvable")
        init_price = None
        if feeds:
            p = feeds.get_price(existing["source"], existing["symbol"])
            if p and not p.get("market_closed", False):
                init_price = p["price"]
        conn.execute(
            """
            UPDATE alerts
            SET status = 'WAITING_ENTRY', initial_price = ?, last_price = ?, entry_hit_at = NULL, closed_at = NULL
            WHERE id = ?
            """,
            (init_price, init_price, alert_id),
        )
        updated = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone())

    active_alerts_cache[alert_id] = updated
    if feeds:
        feeds.ensure_watched(updated["source"], updated["symbol"])
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"})
    return updated


@app.post("/api/alerts/{alert_id}/mark-entered", dependencies=[Depends(require_admin_pin)])
async def mark_entered(alert_id: int):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        existing = conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Alerte introuvable")
        if existing["tp"] is None and existing["sl"] is None:
            raise HTTPException(
                status_code=400,
                detail="Clique sur '➕ Ajouter TP/SL' pour renseigner ton TP et ton SL avant de passer en position.",
            )
        conn.execute(
            "UPDATE alerts SET status = 'IN_TRADE', entry_hit_at = ? WHERE id = ?",
            (now_str, alert_id),
        )
        updated = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone())

    active_alerts_cache[alert_id] = updated
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"})
    return updated


@app.post("/api/alerts/{alert_id}/archive", dependencies=[Depends(require_admin_pin)])
async def archive_entry_alert(alert_id: int):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    active_alerts_cache.pop(alert_id, None)
    with get_conn() as conn:
        conn.execute(
            "UPDATE alerts SET status = 'DONE_ENTRY', closed_at = ? WHERE id = ?",
            (now_str, alert_id),
        )
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"})
    return {"ok": True}


@app.delete("/api/alerts/{alert_id}", dependencies=[Depends(require_admin_pin)])
async def delete_alert(alert_id: int):
    active_alerts_cache.pop(alert_id, None)
    with get_conn() as conn:
        conn.execute("DELETE FROM alerts WHERE id = ?", (alert_id,))
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"})
    return {"ok": True}


@app.delete("/api/alerts-completed", dependencies=[Depends(require_admin_pin)])
async def clear_completed_alerts():
    with get_conn() as conn:
        conn.execute("DELETE FROM alerts WHERE status IN ('TP_HIT', 'SL_HIT', 'DONE_ENTRY')")
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"})
    return {"ok": True}


@app.delete("/api/events", dependencies=[Depends(require_admin_pin)])
async def clear_events():
    with get_conn() as conn:
        conn.execute("DELETE FROM events")
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"})
    return {"ok": True}


@app.post("/api/settings", dependencies=[Depends(require_admin_pin)])
async def save_settings(body: SettingsUpdate):
    set_setting("discord_webhook_url", body.discord_webhook_url.strip())
    set_setting("pc_beep_enabled", "1" if body.pc_beep_enabled else "0")
    push_cloud_snapshot()
    return {"ok": True}


@app.post("/api/test-discord", dependencies=[Depends(require_admin_pin)])
async def test_discord(body: Optional[SettingsUpdate] = None):
    url = (
        body.discord_webhook_url.strip()
        if body and body.discord_webhook_url
        else get_setting("discord_webhook_url", "")
    )
    ok, msg = await asyncio.to_thread(send_discord_test, url)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}


@app.post("/api/mt5/ticks", dependencies=[Depends(require_mt5_token)])
async def receive_mt5_ticks(batch: MT5TickBatch):
    count = 0
    if feeds:
        count = await feeds.ingest_mt5_ticks(batch.ticks)
    wanted = sorted(list(feeds.wanted_mt5)) if feeds else []
    return {"ok": True, "ingested": count, "wanted_symbols": wanted}


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    ws_clients.add(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        ws_clients.discard(ws)
    except Exception:
        ws_clients.discard(ws)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT") or os.getenv("ALERT_BOT_PORT", "8055"))
    host = "0.0.0.0" if os.getenv("PORT") else "127.0.0.1"
    uvicorn.run("app:app", host=host, port=port, reload=False)
