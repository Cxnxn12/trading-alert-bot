import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import struct
import time
import zlib
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from dotenv import dotenv_values, load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from cloud_sync import SupabaseStateSync
from macro_intel import MacroIntelEngine
from notifier import fmt_price, play_pc_beep, send_discord_alert, send_discord_macro_alert, send_discord_test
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

ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "Akashi").strip() or "Akashi"
ADMIN_PIN = os.getenv("ADMIN_PIN", "1234").strip() or "1234"
MT5_BRIDGE_TOKEN = os.getenv("MT5_BRIDGE_TOKEN", "").strip()
IS_CLOUD = bool(os.getenv("RENDER") or os.getenv("PORT"))

cloud = SupabaseStateSync()
macro_engine = MacroIntelEngine()


# ---------------------------------------------------------------------------
# Hachage sécurisé des Codes PIN & Tokens de session
# ---------------------------------------------------------------------------
def hash_pin(pin: str, salt: Optional[str] = None) -> str:
    s = salt or secrets.token_hex(8)
    dk = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), s.encode("utf-8"), 60_000)
    return f"{s}${dk.hex()}"


def verify_pin_hash(pin: str, stored: str) -> bool:
    try:
        s, hx = stored.split("$", 1)
        cand = hash_pin(pin, s)
        return hmac.compare_digest(cand, stored)
    except Exception:
        return False


def require_mt5_token(x_bridge_token: Optional[str] = Header(default=None)) -> None:
    if not MT5_BRIDGE_TOKEN:
        return
    provided = (x_bridge_token or "").strip()
    if not provided or not hmac.compare_digest(provided, MT5_BRIDGE_TOKEN):
        raise HTTPException(status_code=401, detail="MT5_BRIDGE_TOKEN invalide")


# ---------------------------------------------------------------------------
# Base de données SQLite multi-utilisateurs + Synchro Cloud Supabase
# ---------------------------------------------------------------------------
def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def get_default_owner_webhook() -> str:
    default_wh = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if not default_wh:
        smc_env = BASE_DIR.parent / "smc_bot" / ".env"
        if smc_env.exists():
            vals = dotenv_values(smc_env)
            default_wh = (vals.get("DISCORD_WEBHOOK_URL") or "").strip()
    return default_wh


def init_db() -> None:
    with get_conn() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username_key TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                pin_hash TEXT NOT NULL,
                session_token TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                discord_webhook_url TEXT NOT NULL DEFAULT '',
                pc_beep_enabled INTEGER NOT NULL DEFAULT 1,
                eco_alerts_enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            )
            """
        )
        u_cols = {c["name"] for c in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "eco_alerts_enabled" not in u_cols:
            conn.execute("ALTER TABLE users ADD COLUMN eco_alerts_enabled INTEGER NOT NULL DEFAULT 1")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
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

        # Migrations douces pour bases existantes (tp/sl optionnels + user_id)
        cols = conn.execute("PRAGMA table_info(alerts)").fetchall()
        col_names = {c["name"] for c in cols}
        tp_notnull = any(c["name"] == "tp" and c["notnull"] == 1 for c in cols)
        if tp_notnull:
            conn.execute("ALTER TABLE alerts RENAME TO alerts_old")
            conn.execute(
                """
                CREATE TABLE alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL DEFAULT 1,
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
                (id, user_id, source, symbol, display_symbol, direction, entry, tp, sl, note, status,
                 initial_price, last_price, created_at, entry_hit_at, closed_at)
                SELECT id, 1, source, symbol, display_symbol, direction, entry, tp, sl, note, status,
                       initial_price, last_price, created_at, entry_hit_at, closed_at
                FROM alerts_old
                """
            )
            conn.execute("DROP TABLE alerts_old")
        elif "user_id" not in col_names:
            conn.execute("ALTER TABLE alerts ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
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
        ev_cols = {c["name"] for c in conn.execute("PRAGMA table_info(events)").fetchall()}
        if "user_id" not in ev_cols:
            conn.execute("ALTER TABLE events ADD COLUMN user_id INTEGER NOT NULL DEFAULT 1")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

        # Restauration depuis Supabase au redémarrage si la base est neuve
        users_cnt = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        if cloud.enabled and users_cnt == 0:
            snap = cloud.load_snapshot()
            if snap:
                for u in snap.get("users", []):
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO users
                        (id, username_key, display_name, pin_hash, session_token, is_admin, discord_webhook_url, pc_beep_enabled, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            u.get("id"),
                            u.get("username_key"),
                            u.get("display_name"),
                            u.get("pin_hash"),
                            u.get("session_token") or secrets.token_urlsafe(24),
                            1 if u.get("is_admin") else 0,
                            u.get("discord_webhook_url", ""),
                            1 if u.get("pc_beep_enabled", 1) else 0,
                            u.get("created_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                        ),
                    )
                for a in snap.get("alerts", []):
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO alerts
                        (id, user_id, source, symbol, display_symbol, direction, entry, tp, sl, note, status,
                         initial_price, last_price, created_at, entry_hit_at, closed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            a.get("id"),
                            a.get("user_id", 1),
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
                        (id, user_id, alert_id, symbol, direction, event_type, price, target_price, message, discord_ok, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ev.get("id"),
                            ev.get("user_id", 1),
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

        # S'assurer que le compte Propriétaire / Admin existe toujours (id=1)
        admin_row = conn.execute("SELECT * FROM users WHERE is_admin = 1 ORDER BY id ASC LIMIT 1").fetchone()
        owner_wh = get_default_owner_webhook()
        if not owner_wh:
            old_wh = conn.execute("SELECT value FROM settings WHERE key = 'discord_webhook_url'").fetchone()
            if old_wh and old_wh["value"]:
                owner_wh = old_wh["value"]

        if admin_row is None:
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            conn.execute(
                """
                INSERT INTO users (username_key, display_name, pin_hash, session_token, is_admin, discord_webhook_url, pc_beep_enabled, created_at)
                VALUES (?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    ADMIN_USERNAME.lower(),
                    ADMIN_USERNAME,
                    hash_pin(ADMIN_PIN),
                    secrets.token_urlsafe(24),
                    owner_wh,
                    0 if IS_CLOUD else 1,
                    now_str,
                ),
            )
        elif owner_wh and not admin_row["discord_webhook_url"]:
            conn.execute(
                "UPDATE users SET discord_webhook_url = ? WHERE id = ?",
                (owner_wh, admin_row["id"]),
            )


def get_user_by_token(token: Optional[str]) -> Optional[dict]:
    tok = (token or "").strip()
    if not tok:
        return None
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE session_token = ?", (tok,)).fetchone()
        return dict(row) if row else None


def get_user_by_id(user_id: int) -> Optional[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None


def require_current_user(x_auth_token: Optional[str] = Header(default=None)) -> dict:
    user = get_user_by_token(x_auth_token)
    if not user:
        raise HTTPException(
            status_code=401,
            detail="Connecte-toi à ton espace personnel (Pseudo + Code PIN).",
        )
    return user


def require_admin_user(user: dict = Depends(require_current_user)) -> dict:
    if not user.get("is_admin"):
        raise HTTPException(status_code=403, detail="Accès réservé à l'administrateur.")
    return user


def list_alerts_db(user_id: Optional[int] = None) -> List[dict]:
    with get_conn() as conn:
        if user_id is None:
            rows = conn.execute("SELECT * FROM alerts ORDER BY id DESC").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM alerts WHERE user_id = ? ORDER BY id DESC", (user_id,)
            ).fetchall()
        return [dict(r) for r in rows]


def list_events_db(user_id: Optional[int] = None, limit: int = 40) -> List[dict]:
    with get_conn() as conn:
        if user_id is None:
            rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM events WHERE user_id = ? ORDER BY id DESC LIMIT ?",
                (user_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]


def push_cloud_snapshot() -> None:
    if not cloud.enabled:
        return
    with get_conn() as conn:
        users_rows = [dict(r) for r in conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()]
    snapshot = {
        "users": users_rows,
        "alerts": list_alerts_db(),
        "events": list_events_db(limit=120),
    }
    cloud.save_snapshot_async(snapshot)


# ---------------------------------------------------------------------------
# Modèles Pydantic
# ---------------------------------------------------------------------------
class AuthPayload(BaseModel):
    username: str = Field(..., min_length=2, max_length=24)
    pin: str = Field(..., min_length=4, max_length=16)


class AdminResetPin(BaseModel):
    new_pin: str = Field(..., min_length=4, max_length=16)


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
    eco_alerts_enabled: bool = True


class MT5TickBatch(BaseModel):
    ticks: List[dict]


# ---------------------------------------------------------------------------
# Gestionnaire Temps Réel (Mémoire + WebSockets isolés par user_id)
# ---------------------------------------------------------------------------
active_alerts_cache: Dict[int, dict] = {}
# WebSocket -> user_id (ou None si pas encore connecté)
ws_clients: Dict[WebSocket, Optional[int]] = {}
feeds: Optional[PriceFeedManager] = None
STARTED_AT = datetime.now(timezone.utc).isoformat()


def normalize_and_validate(
    direction: str,
    entry: float,
    tp: Optional[float],
    sl: Optional[float],
    already_in_trade: bool = False,
) -> str:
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


async def broadcast_ws(payload: dict, target_user_id: Optional[int] = None) -> None:
    """
    Si target_user_id est précisé, envoie UNIQUEMENT aux appareils de cet utilisateur
    (sonneries, notifications et mises à jour de ses propres alertes).
    Sinon (ex: ticks de prix du marché), diffuse à tous les utilisateurs connectés.
    """
    if not ws_clients:
        return
    msg = json.dumps(payload)
    dead = []
    for client, uid in list(ws_clients.items()):
        if target_user_id is not None and uid != target_user_id:
            continue
        try:
            await client.send_text(msg)
        except Exception:
            dead.append(client)
    for d in dead:
        ws_clients.pop(d, None)


async def trigger_alert_event(alert: dict, event_type: str, current_price: float) -> None:
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    aid = alert["id"]
    uid = alert.get("user_id", 1)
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

    owner = get_user_by_id(uid)
    owner_name = owner["display_name"] if owner else f"user#{uid}"
    log.info("[%s] %s", owner_name, msg)

    if not IS_CLOUD and owner and owner.get("pc_beep_enabled", 1) == 1:
        play_pc_beep(event_type)

    # Envoi uniquement sur le Webhook Discord PERSONNEL de cet utilisateur !
    webhook_url = (owner.get("discord_webhook_url") or "").strip() if owner else ""
    discord_ok = False
    if webhook_url:
        discord_ok, _ = await asyncio.to_thread(
            send_discord_alert, webhook_url, dict(alert), event_type, current_price
        )

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO events (user_id, alert_id, symbol, direction, event_type, price, target_price, message, discord_ok, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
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
        "user_id": uid,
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

    # Notifie UNIQUEMENT le propriétaire de cette alerte !
    await broadcast_ws(
        {
            "type": "alert_triggered",
            "event": event_obj,
            "alert": dict(alert),
        },
        target_user_id=uid,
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
# Boucle de surveillance automatique du Calendrier Économique (Or & Forex)
# ---------------------------------------------------------------------------
async def macro_watcher_loop() -> None:
    await asyncio.sleep(5)
    while True:
        try:
            events = await asyncio.to_thread(macro_engine.get_calendar, False)
            for ev in events:
                if ev.get("impact") != "High":
                    continue
                mins = ev.get("minutes_until", 9999)
                ev_id = ev["id"]

                # 1) Alerte Pré-Annonce (entre 12 et 20 min avant une News Rouge)
                pre_key = f"PRE:{ev_id}"
                if 12 <= mins <= 20 and pre_key not in macro_engine.notified_keys:
                    macro_engine.notified_keys.add(pre_key)
                    await dispatch_macro_alert_to_users(ev, stage="PRE")

                # 2) Alerte Résultat Publié (si Actual est dispo dans les 25 min après la sortie)
                act_key = f"ACT:{ev_id}"
                if -25 <= mins <= 3 and ev.get("actual") and act_key not in macro_engine.notified_keys:
                    macro_engine.notified_keys.add(act_key)
                    await dispatch_macro_alert_to_users(ev, stage="ACTUAL")
        except Exception as exc:
            log.warning("Erreur macro_watcher_loop: %s", exc)
        await asyncio.sleep(60)


async def dispatch_macro_alert_to_users(ev: dict, stage: str) -> None:
    with get_conn() as conn:
        users = [dict(r) for r in conn.execute("SELECT * FROM users WHERE eco_alerts_enabled = 1").fetchall()]

    ccy = ev.get("currency", "USD")
    an = ev.get("analysis") or {}
    ai_brief = ""
    if macro_engine.is_gemini_configured():
        try:
            ai_brief = await asyncio.to_thread(macro_engine.generate_ai_event_briefing, ev["id"])
        except Exception as exc:
            log.warning("Gemini macro alert briefing err: %s", exc)

    if stage == "ACTUAL":
        msg = f"🚨 [{ccy}] {ev['title']} publié : {ev['actual']} (prévu {ev['forecast']}) — {an.get('summary', '')}"
    else:
        msg = f"⚠️ [{ccy}] News Rouge dans {ev['minutes_until']} min : {ev['title']} — {an.get('summary', '')}"

    for u in users:
        uid = u["id"]
        wh = (u.get("discord_webhook_url") or "").strip()
        if wh:
            await asyncio.to_thread(send_discord_macro_alert, wh, ev, stage, ai_brief)
        await broadcast_ws(
            {
                "type": "macro_alert",
                "stage": stage,
                "message": msg,
                "ai_briefing": ai_brief,
                "event": ev,
            },
            target_user_id=uid,
        )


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
    watcher_task = asyncio.create_task(macro_watcher_loop())
    yield
    watcher_task.cancel()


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
    with get_conn() as conn:
        users_cnt = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
    return {
        "ok": True,
        "started_at": STARTED_AT,
        "users_count": users_cnt,
        "active_alerts": len(active_alerts_cache),
        "deriv_connected": feeds.deriv_connected if feeds else False,
        "gemini_enabled": macro_engine.is_gemini_configured(),
        "supabase_enabled": cloud.enabled,
        "supabase_last_sync_ok": cloud.last_sync_ok,
    }


# ---------------------------------------------------------------------------
# Authentification Multi-Utilisateurs (Espaces Personnels Amis + Admin)
# ---------------------------------------------------------------------------
@app.post("/api/auth/register")
async def register_user(body: AuthPayload):
    disp = body.username.strip()
    ukey = disp.lower()
    pin = body.pin.strip()

    if not all(ch.isalnum() or ch in ("_", "-", " ") for ch in disp):
        raise HTTPException(
            status_code=400,
            detail="Le pseudo ne doit contenir que des lettres, chiffres, espaces, tirets ou underscores.",
        )
    if ukey == "admin":
        raise HTTPException(status_code=400, detail="Ce pseudo est réservé. Choisis ton propre prénom ou pseudo.")

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tok = secrets.token_urlsafe(24)

    with get_conn() as conn:
        existing = conn.execute("SELECT id FROM users WHERE username_key = ?", (ukey,)).fetchone()
        if existing:
            raise HTTPException(
                status_code=400,
                detail="Ce pseudo existe déjà ! Utilise l'onglet 'Se connecter' (ou choisis un autre pseudo).",
            )
        cur = conn.execute(
            """
            INSERT INTO users (username_key, display_name, pin_hash, session_token, is_admin, discord_webhook_url, pc_beep_enabled, created_at)
            VALUES (?, ?, ?, ?, 0, '', ?, ?)
            """,
            (ukey, disp, hash_pin(pin), tok, 0 if IS_CLOUD else 1, now_str),
        )
        uid = cur.lastrowid

    push_cloud_snapshot()
    return {
        "ok": True,
        "token": tok,
        "user": {"id": uid, "display_name": disp, "is_admin": False},
    }


@app.post("/api/auth/login")
async def login_user(body: AuthPayload):
    ukey = body.username.strip().lower()
    pin = body.pin.strip()

    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username_key = ?", (ukey,)).fetchone()
        # Permettre aussi 'admin' comme raccourci vers le compte propriétaire principal
        if row is None and ukey == "admin":
            row = conn.execute("SELECT * FROM users WHERE is_admin = 1 ORDER BY id ASC LIMIT 1").fetchone()

        if row is None:
            raise HTTPException(
                status_code=401,
                detail="Pseudo introuvable. Si c'est ta première fois, clique sur 'Créer mon espace'.",
            )

        valid = verify_pin_hash(pin, row["pin_hash"])
        # Pour le propriétaire Admin, accepter aussi le ADMIN_PIN actuel des variables Render
        if not valid and row["is_admin"] == 1 and ADMIN_PIN and hmac.compare_digest(pin, ADMIN_PIN):
            valid = True

        if not valid:
            raise HTTPException(status_code=401, detail="Code PIN incorrect.")

        return {
            "ok": True,
            "token": row["session_token"],
            "user": {
                "id": row["id"],
                "display_name": row["display_name"],
                "is_admin": bool(row["is_admin"]),
            },
        }


# ---------------------------------------------------------------------------
# Administration (Réservé au propriétaire : liste amis, reset PIN, suppression)
# ---------------------------------------------------------------------------
@app.get("/api/admin/users")
async def admin_list_users(_: dict = Depends(require_admin_user)):
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT u.id, u.display_name, u.is_admin, u.discord_webhook_url, u.created_at,
                   COUNT(a.id) AS total_alerts,
                   SUM(CASE WHEN a.status IN ('WAITING_ENTRY', 'IN_TRADE', 'ENTRY_HIT') THEN 1 ELSE 0 END) AS active_alerts
            FROM users u
            LEFT JOIN alerts a ON a.user_id = u.id
            GROUP BY u.id
            ORDER BY u.is_admin DESC, u.id ASC
            """
        ).fetchall()
    return {
        "users": [
            {
                "id": r["id"],
                "display_name": r["display_name"],
                "is_admin": bool(r["is_admin"]),
                "has_discord": bool((r["discord_webhook_url"] or "").strip()),
                "created_at": r["created_at"],
                "total_alerts": r["total_alerts"] or 0,
                "active_alerts": r["active_alerts"] or 0,
            }
            for r in rows
        ]
    }


@app.post("/api/admin/users/{target_id}/reset-pin")
async def admin_reset_user_pin(
    target_id: int,
    body: AdminResetPin,
    _: dict = Depends(require_admin_user),
):
    new_tok = secrets.token_urlsafe(24)
    with get_conn() as conn:
        target = conn.execute("SELECT id FROM users WHERE id = ?", (target_id,)).fetchone()
        if not target:
            raise HTTPException(status_code=404, detail="Utilisateur introuvable")
        conn.execute(
            "UPDATE users SET pin_hash = ?, session_token = ? WHERE id = ?",
            (hash_pin(body.new_pin.strip()), new_tok, target_id),
        )
    push_cloud_snapshot()
    return {"ok": True}


@app.delete("/api/admin/users/{target_id}")
async def admin_delete_user(target_id: int, admin: dict = Depends(require_admin_user)):
    if target_id == admin["id"]:
        raise HTTPException(status_code=400, detail="Tu ne peux pas supprimer ton propre compte Admin.")
    for aid, al in list(active_alerts_cache.items()):
        if al.get("user_id") == target_id:
            active_alerts_cache.pop(aid, None)
    with get_conn() as conn:
        conn.execute("DELETE FROM alerts WHERE user_id = ?", (target_id,))
        conn.execute("DELETE FROM events WHERE user_id = ?", (target_id,))
        conn.execute("DELETE FROM users WHERE id = ? AND is_admin = 0", (target_id,))
    push_cloud_snapshot()
    return {"ok": True}


# ---------------------------------------------------------------------------
# État & Alertes isolés par utilisateur connecté
# ---------------------------------------------------------------------------
@app.get("/api/state")
async def get_state(x_auth_token: Optional[str] = Header(default=None)):
    user = get_user_by_token(x_auth_token)
    st = feeds.status_dict() if feeds else {}
    st["supabase_enabled"] = cloud.enabled
    st["supabase_ok"] = cloud.last_sync_ok
    st["gemini_enabled"] = macro_engine.is_gemini_configured()

    if not user:
        return {
            "authenticated": False,
            "owner_hint": ADMIN_USERNAME,
            "user": None,
            "alerts": [],
            "events": [],
            "prices": {},
            "status": st,
            "settings": {
                "discord_webhook_url": "",
                "discord_configured": False,
                "pc_beep_enabled": True,
            },
        }

    uid = user["id"]
    alerts = list_alerts_db(user_id=uid)
    if feeds:
        for a in alerts:
            p = feeds.get_price(a["source"], a["symbol"])
            if p:
                a["live_price"] = p["price"]
                a["market_closed"] = p.get("market_closed", False)
            else:
                a["live_price"] = a.get("last_price")
                a["market_closed"] = False

    wh = user.get("discord_webhook_url", "")
    return {
        "authenticated": True,
        "user": {
            "id": uid,
            "display_name": user["display_name"],
            "is_admin": bool(user["is_admin"]),
        },
        "alerts": alerts,
        "events": list_events_db(user_id=uid, limit=40),
        "prices": feeds.prices if feeds else {},
        "status": st,
        "settings": {
            "discord_webhook_url": wh,
            "discord_configured": bool(wh.strip()),
            "pc_beep_enabled": bool(user.get("pc_beep_enabled", 1)),
            "eco_alerts_enabled": bool(user.get("eco_alerts_enabled", 1)),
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


@app.post("/api/alerts")
async def create_alert(body: AlertCreate, user: dict = Depends(require_current_user)):
    uid = user["id"]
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
            INSERT INTO alerts (user_id, source, symbol, display_symbol, direction, entry, tp, sl, note, status, initial_price, last_price, created_at, entry_hit_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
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
    await broadcast_ws({"type": "alerts_updated"}, target_user_id=uid)
    return row


@app.put("/api/alerts/{alert_id}")
async def update_alert(alert_id: int, body: AlertUpdate, user: dict = Depends(require_current_user)):
    uid = user["id"]
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM alerts WHERE id = ? AND user_id = ?", (alert_id, uid)
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Alerte introuvable dans ton espace")
        base_dir = body.direction or existing["direction"]
        final_dir = normalize_and_validate(base_dir, body.entry, body.tp, body.sl, False)

        init_price = existing["last_price"] or existing["initial_price"]
        new_status = existing["status"]
        if new_status == "ENTRY_HIT" and (body.tp is not None or body.sl is not None):
            new_status = "IN_TRADE"

        conn.execute(
            "UPDATE alerts SET direction = ?, entry = ?, tp = ?, sl = ?, note = ?, initial_price = ?, status = ? WHERE id = ? AND user_id = ?",
            (final_dir, body.entry, body.tp, body.sl, body.note.strip(), init_price, new_status, alert_id, uid),
        )
        updated = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone())

    if updated["status"] in ("WAITING_ENTRY", "IN_TRADE"):
        active_alerts_cache[alert_id] = updated
        if feeds:
            feeds.ensure_watched(updated["source"], updated["symbol"])
    else:
        active_alerts_cache.pop(alert_id, None)

    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"}, target_user_id=uid)
    return updated


@app.post("/api/alerts/{alert_id}/rearm")
async def rearm_alert(alert_id: int, user: dict = Depends(require_current_user)):
    uid = user["id"]
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM alerts WHERE id = ? AND user_id = ?", (alert_id, uid)
        ).fetchone()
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
            WHERE id = ? AND user_id = ?
            """,
            (init_price, init_price, alert_id, uid),
        )
        updated = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone())

    active_alerts_cache[alert_id] = updated
    if feeds:
        feeds.ensure_watched(updated["source"], updated["symbol"])
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"}, target_user_id=uid)
    return updated


@app.post("/api/alerts/{alert_id}/mark-entered")
async def mark_entered(alert_id: int, user: dict = Depends(require_current_user)):
    uid = user["id"]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM alerts WHERE id = ? AND user_id = ?", (alert_id, uid)
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Alerte introuvable")
        if existing["tp"] is None and existing["sl"] is None:
            raise HTTPException(
                status_code=400,
                detail="Clique sur '➕ Ajouter TP/SL' pour renseigner ton TP et ton SL avant de passer en position.",
            )
        conn.execute(
            "UPDATE alerts SET status = 'IN_TRADE', entry_hit_at = ? WHERE id = ? AND user_id = ?",
            (now_str, alert_id, uid),
        )
        updated = dict(conn.execute("SELECT * FROM alerts WHERE id = ?", (alert_id,)).fetchone())

    active_alerts_cache[alert_id] = updated
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"}, target_user_id=uid)
    return updated


@app.post("/api/alerts/{alert_id}/archive")
async def archive_entry_alert(alert_id: int, user: dict = Depends(require_current_user)):
    uid = user["id"]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM alerts WHERE id = ? AND user_id = ?", (alert_id, uid)
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Alerte introuvable")
        conn.execute(
            "UPDATE alerts SET status = 'DONE_ENTRY', closed_at = ? WHERE id = ? AND user_id = ?",
            (now_str, alert_id, uid),
        )
    active_alerts_cache.pop(alert_id, None)
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"}, target_user_id=uid)
    return {"ok": True}


@app.delete("/api/alerts/{alert_id}")
async def delete_alert(alert_id: int, user: dict = Depends(require_current_user)):
    uid = user["id"]
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM alerts WHERE id = ? AND user_id = ?", (alert_id, uid))
        if cur.rowcount > 0:
            active_alerts_cache.pop(alert_id, None)
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"}, target_user_id=uid)
    return {"ok": True}


@app.delete("/api/alerts-completed")
async def clear_completed_alerts(user: dict = Depends(require_current_user)):
    uid = user["id"]
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM alerts WHERE user_id = ? AND status IN ('TP_HIT', 'SL_HIT', 'DONE_ENTRY')",
            (uid,),
        )
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"}, target_user_id=uid)
    return {"ok": True}


@app.delete("/api/events")
async def clear_events(user: dict = Depends(require_current_user)):
    uid = user["id"]
    with get_conn() as conn:
        conn.execute("DELETE FROM events WHERE user_id = ?", (uid,))
    push_cloud_snapshot()
    await broadcast_ws({"type": "alerts_updated"}, target_user_id=uid)
    return {"ok": True}


@app.post("/api/settings")
async def save_settings(body: SettingsUpdate, user: dict = Depends(require_current_user)):
    uid = user["id"]
    with get_conn() as conn:
        conn.execute(
            "UPDATE users SET discord_webhook_url = ?, pc_beep_enabled = ?, eco_alerts_enabled = ? WHERE id = ?",
            (
                body.discord_webhook_url.strip(),
                1 if body.pc_beep_enabled else 0,
                1 if body.eco_alerts_enabled else 0,
                uid,
            ),
        )
    push_cloud_snapshot()
    return {"ok": True}


@app.get("/api/macro/overview")
async def get_macro_overview(force: bool = False):
    cal, radar = await asyncio.gather(
        asyncio.to_thread(macro_engine.get_calendar, force),
        asyncio.to_thread(macro_engine.get_market_radar, force),
    )
    return {
        "calendar": cal,
        "radar": radar,
        "gemini_enabled": macro_engine.is_gemini_configured(),
    }


@app.get("/api/macro/ai-event")
async def get_ai_event_analysis(event_id: str, _: dict = Depends(require_current_user)):
    if not macro_engine.is_gemini_configured():
        raise HTTPException(status_code=400, detail="Clé GEMINI_API_KEY non configurée sur le serveur.")
    try:
        text = await asyncio.to_thread(macro_engine.generate_ai_event_briefing, event_id)
        return {"ok": True, "event_id": event_id, "briefing": text}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erreur Gemini IA : {exc}")


@app.get("/api/macro/ai-asset")
async def get_ai_asset_analysis(symbol: str, _: dict = Depends(require_current_user)):
    if not macro_engine.is_gemini_configured():
        raise HTTPException(status_code=400, detail="Clé GEMINI_API_KEY non configurée sur le serveur.")
    try:
        text = await asyncio.to_thread(macro_engine.generate_ai_asset_briefing, symbol)
        return {"ok": True, "symbol": symbol.upper(), "briefing": text}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Erreur Gemini IA : {exc}")


@app.post("/api/test-discord")
async def test_discord(
    body: Optional[SettingsUpdate] = None,
    user: dict = Depends(require_current_user),
):
    url = (
        body.discord_webhook_url.strip()
        if body and body.discord_webhook_url
        else (user.get("discord_webhook_url") or "")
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
async def websocket_endpoint(ws: WebSocket, token: Optional[str] = Query(default=None)):
    await ws.accept()
    user = get_user_by_token(token)
    ws_clients[ws] = user["id"] if user else None
    try:
        while True:
            raw = await ws.receive_text()
            # Permet de mettre à jour le token de session à chaud après connexion
            try:
                msg = json.loads(raw)
                if msg.get("type") == "auth":
                    u = get_user_by_token(msg.get("token"))
                    ws_clients[ws] = u["id"] if u else None
            except Exception:
                pass
    except WebSocketDisconnect:
        ws_clients.pop(ws, None)
    except Exception:
        ws_clients.pop(ws, None)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT") or os.getenv("ALERT_BOT_PORT", "8055"))
    host = "0.0.0.0" if os.getenv("PORT") else "127.0.0.1"
    uvicorn.run("app:app", host=host, port=port, reload=False)
