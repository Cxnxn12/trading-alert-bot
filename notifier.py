import logging
import threading
import time
from datetime import datetime, timezone
from typing import Optional, Tuple

import requests

log = logging.getLogger("alert_bot.notifier")

HEADERS = {
    "User-Agent": "TradingAlertBot/1.1",
    "Content-Type": "application/json",
}


def fmt_price(val: Optional[float]) -> str:
    if val is None:
        return "—"
    a = abs(val)
    if a == 0:
        return "0"
    if a < 2:
        return f"{val:.5f}"
    if a < 200:
        return f"{val:.4f}".rstrip("0").rstrip(".") if "." in f"{val:.4f}" else f"{val:.4f}"
    return f"{val:.2f}"


def play_pc_beep(event_type: str) -> None:
    """Joue un bip système sur le PC Windows (en arrière-plan, sans bloquer)."""
    def _beep():
        try:
            import winsound
            if event_type == "ENTRY":
                winsound.Beep(880, 180)
                winsound.Beep(1175, 240)
            elif event_type == "TP":
                winsound.Beep(880, 140)
                winsound.Beep(1108, 140)
                winsound.Beep(1318, 280)
            elif event_type == "SL":
                winsound.Beep(520, 240)
                winsound.Beep(370, 340)
        except Exception:
            pass

    threading.Thread(target=_beep, daemon=True).start()


def send_discord_alert(
    webhook_url: str,
    alert: dict,
    event_type: str,
    trigger_price: float,
) -> Tuple[bool, str]:
    """
    Envoie une alerte riche (Embed) sur Discord lorsqu'un niveau (ENTRY, TP, SL) est touché.
    Supporte aussi bien les alertes "Entrée seule (attente confirmation)" que les setups complets Entrée + TP/SL.
    """
    url = (webhook_url or "").strip()
    if not url:
        return False, "Aucun Webhook Discord configuré"

    direction = alert.get("direction", "POI")
    symbol = alert.get("display_symbol") or alert.get("symbol", "?")
    source = alert.get("source", "DERIV")
    entry = alert.get("entry")
    tp = alert.get("tp")
    sl = alert.get("sl")
    note = (alert.get("note") or "").strip()
    entry_only = (tp is None and sl is None)

    rr_str = "—"
    if entry is not None and tp is not None and sl is not None:
        risk = abs(entry - sl)
        reward = abs(tp - entry)
        if risk > 0:
            rr_str = f"1 : {reward / risk:.2f}"

    dir_prefix = "" if direction == "POI" else f"{direction} "

    if event_type == "ENTRY":
        if entry_only:
            title = f"👀 ZONE D'ENTRÉE ATTEINTE — {dir_prefix}{symbol}"
            color = 0xF59E0B  # Or / Ambre pour guetter confirmation
            desc = (
                f"Le prix est arrivé sur ton niveau **`{fmt_price(entry)}`** !\n"
                f"👀 **Guette ta confirmation** sur le graphique (tu peux ajouter TP & SL sur le bot si tu prends le trade)."
            )
        else:
            title = f"🎯 ENTRÉE TOUCHÉE — {dir_prefix}{symbol}"
            color = 0x3B82F6  # Bleu vif
            desc = (
                f"Le prix est arrivé sur ton niveau d'**Entrée** (`{fmt_price(entry)}`).\n"
                f"Surveillance automatique {'du **TP** et du **SL**' if (tp is not None and sl is not None) else ('du **TP**' if tp is not None else 'du **SL**')} activée !"
            )
    elif event_type == "TP":
        title = f"✅ TAKE PROFIT TOUCHÉ — {dir_prefix}{symbol}"
        color = 0x10B981
        desc = f"Objectif **TP** (`{fmt_price(tp)}`) atteint avec succès !"
    elif event_type == "SL":
        title = f"🛑 STOP LOSS TOUCHÉ — {dir_prefix}{symbol}"
        color = 0xEF4444
        desc = f"Le niveau **SL** (`{fmt_price(sl)}`) a été touché."
    else:
        title = f"🔔 ALERTE PRIX — {symbol}"
        color = 0xF59E0B
        desc = f"Niveau atteint à `{fmt_price(trigger_price)}`."

    if direction == "BUY":
        dir_badge = "🟢 BUY (Achat)"
    elif direction == "SELL":
        dir_badge = "🔴 SELL (Vente)"
    else:
        dir_badge = "👀 Zone / Confirmation"

    fields = [
        {"name": "Actif", "value": f"**{symbol}** (`{source}`)", "inline": True},
        {"name": "Sens / Mode", "value": dir_badge, "inline": True},
        {"name": "Prix Actuel", "value": f"**`{fmt_price(trigger_price)}`**", "inline": True},
        {"name": "🎯 Niveau d'Entrée", "value": f"`{fmt_price(entry)}`", "inline": True},
    ]

    if tp is not None:
        fields.append({"name": "✅ Take Profit", "value": f"`{fmt_price(tp)}`", "inline": True})
    if sl is not None:
        fields.append({"name": "🛑 Stop Loss", "value": f"`{fmt_price(sl)}`", "inline": True})
    if tp is not None and sl is not None:
        fields.append({"name": "Ratio R:R", "value": f"**{rr_str}**", "inline": True})
    elif entry_only:
        fields.append({"name": "TP / SL", "value": "*En attente de confirmation*", "inline": True})

    if note:
        fields.append({"name": "📝 Note", "value": note, "inline": False})

    payload = {
        "content": f"@here {title} à **{fmt_price(trigger_price)}**",
        "embeds": [
            {
                "title": title,
                "description": desc,
                "color": color,
                "fields": fields,
                "footer": {"text": "Trading Alert Bot • Surveillance Entrée / Confirmation / TP / SL"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }

    try:
        r = requests.post(url, json=payload, headers=HEADERS, timeout=15)
        if r.status_code == 429:
            retry_after = 2.0
            try:
                retry_after = min(float(r.json().get("retry_after", 2.0)), 8.0)
            except Exception:
                pass
            time.sleep(retry_after)
            r = requests.post(url, json=payload, headers=HEADERS, timeout=15)
        if r.ok:
            return True, "Envoyé sur Discord"
        return False, f"Erreur Discord HTTP {r.status_code}: {r.text[:160]}"
    except Exception as exc:
        log.warning("Erreur d'envoi Discord: %s", exc)
        return False, str(exc)


def send_discord_test(webhook_url: str) -> Tuple[bool, str]:
    url = (webhook_url or "").strip()
    if not url:
        return False, "Entre d'abord l'URL de ton Webhook Discord."
    payload = {
        "embeds": [
            {
                "title": "🔔 Test réussi — Trading Alert Bot",
                "description": "Ton bot d'alerte est bien connecté à Discord !\nTu peux recevoir tes alertes **Entrée / TP / SL** ainsi que les **Prédictions Calendrier Éco (Or & Forex)**.",
                "color": 0x10B981,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ]
    }
    try:
        r = requests.post(url, json=payload, headers=HEADERS, timeout=15)
        if r.ok:
            return True, "Message de test envoyé sur Discord !"
        return False, f"HTTP {r.status_code}: {r.text[:160]}"
    except Exception as exc:
        return False, str(exc)


def send_discord_macro_alert(
    webhook_url: str,
    ev: dict,
    stage: str = "PRE",
    ai_briefing: str = "",
) -> Tuple[bool, str]:
    """
    Envoie une alerte Calendrier Économique + Prédictions Or & Forex (+ Briefing Gemini IA) sur Discord.
    stage = 'PRE' (15-20 min avant l'annonce) ou 'ACTUAL' (résultat publié).
    """
    url = (webhook_url or "").strip()
    if not url:
        return False, "Pas de webhook"

    ccy = ev.get("currency", "USD")
    title_ev = ev.get("title", "Annonce Économique")
    forecast = ev.get("forecast", "—")
    previous = ev.get("previous", "—")
    actual = ev.get("actual", "")
    an = ev.get("analysis") or {}
    pairs_txt = " • ".join(p["label"] for p in (an.get("pair_predictions") or [])[:5]) or "Surveiller la volatilité"

    if stage == "ACTUAL" and actual:
        headline = f"🚨 RÉSULTAT PUBLIÉ [{ccy}] — {title_ev}"
        color = 0x10B981 if an.get("ccy_bias") == "BULLISH" else (0xEF4444 if an.get("ccy_bias") == "BEARISH" else 0xF59E0B)
    else:
        headline = f"⚠️ ANNONCE ROUGE DANS {max(1, ev.get('minutes_until', 15))} MIN [{ccy}] — {title_ev}"
        color = 0xF59E0B

    fields = [
        {"name": "Devise", "value": f"**{ccy}** (🔴 Fort Impact)", "inline": True},
        {"name": "Précédent", "value": f"`{previous}`", "inline": True},
        {"name": "Prévision (Consensus)", "value": f"`{forecast}`", "inline": True},
    ]
    if actual:
        fields.append({"name": "⚡ Chiffre Publié (Actual)", "value": f"**`{actual}`**", "inline": True})

    fields.append({"name": "🔮 Analyse & Prédiction (Or & Forex)", "value": an.get("summary", "—"), "inline": False})
    fields.append({"name": "📊 Impact attendu sur les actifs", "value": pairs_txt, "inline": False})
    fields.append(
        {
            "name": "🎯 Les 2 Scénarios à trader",
            "value": f"• {an.get('scenario_bull_ccy', '')}\n• {an.get('scenario_bear_ccy', '')}",
            "inline": False,
        }
    )
    if ai_briefing:
        fields.append(
            {
                "name": "🤖 Briefing Analyste Gemini IA",
                "value": ai_briefing[:1020],
                "inline": False,
            }
        )

    payload = {
        "content": f"@here {headline}",
        "embeds": [
            {
                "title": headline,
                "color": color,
                "fields": fields,
                "footer": {"text": "Trading Alert Bot • Calendrier Éco & Prédictions Or / Forex"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    try:
        r = requests.post(url, json=payload, headers=HEADERS, timeout=15)
        return (r.ok, "OK" if r.ok else f"HTTP {r.status_code}")
    except Exception as exc:
        return False, str(exc)
