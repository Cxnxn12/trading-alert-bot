import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional, Tuple

import requests

log = logging.getLogger("alert_bot.macro")

FF_THISWEEK_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
MYFXBOOK_RSS_URL = "https://www.myfxbook.com/rss/forex-economic-calendar-events"
TV_SCAN_URL = "https://scanner.tradingview.com/global/scan"

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

# Actifs analysés par le Radar Prédictions (Or + Forex peu volatils & majeures)
RADAR_ASSETS = [
    {"symbol": "XAUUSD", "tv": "OANDA:XAUUSD", "label": "Or / Gold", "cat": "GOLD", "base": "XAU", "quote": "USD"},
    {"symbol": "EURUSD", "tv": "FX:EURUSD", "label": "EUR / USD", "cat": "FOREX_MAJ", "base": "EUR", "quote": "USD"},
    {"symbol": "GBPUSD", "tv": "FX:GBPUSD", "label": "GBP / USD", "cat": "FOREX_MAJ", "base": "GBP", "quote": "USD"},
    {"symbol": "USDJPY", "tv": "FX:USDJPY", "label": "USD / JPY", "cat": "FOREX_MAJ", "base": "USD", "quote": "JPY"},
    {"symbol": "USDCHF", "tv": "FX:USDCHF", "label": "USD / CHF (Calme)", "cat": "FOREX_CALM", "base": "USD", "quote": "CHF"},
    {"symbol": "USDCAD", "tv": "FX:USDCAD", "label": "USD / CAD (Stable)", "cat": "FOREX_CALM", "base": "USD", "quote": "CAD"},
    {"symbol": "AUDUSD", "tv": "FX:AUDUSD", "label": "AUD / USD (Doux)", "cat": "FOREX_CALM", "base": "AUD", "quote": "USD"},
    {"symbol": "NZDUSD", "tv": "FX:NZDUSD", "label": "NZD / USD (Doux)", "cat": "FOREX_CALM", "base": "NZD", "quote": "USD"},
    {"symbol": "EURGBP", "tv": "FX:EURGBP", "label": "EUR / GBP (Très calme)", "cat": "FOREX_CALM", "base": "EUR", "quote": "GBP"},
    {"symbol": "EURCHF", "tv": "FX:EURCHF", "label": "EUR / CHF (Très calme)", "cat": "FOREX_CALM", "base": "EUR", "quote": "CHF"},
    {"symbol": "AUDNZD", "tv": "FX:AUDNZD", "label": "AUD / NZD (Range calme)", "cat": "FOREX_CALM", "base": "AUD", "quote": "NZD"},
    {"symbol": "AUDCHF", "tv": "FX:AUDCHF", "label": "AUD / CHF (Peu volatil)", "cat": "FOREX_CALM", "base": "AUD", "quote": "CHF"},
    {"symbol": "AUDCAD", "tv": "FX:AUDCAD", "label": "AUD / CAD (Peu volatil)", "cat": "FOREX_CALM", "base": "AUD", "quote": "CAD"},
    {"symbol": "EURCAD", "tv": "FX:EURCAD", "label": "EUR / CAD (Calme)", "cat": "FOREX_CALM", "base": "EUR", "quote": "CAD"},
]

# Paires principales impactées par chaque devise
CURRENCY_IMPACTED_PAIRS = {
    "USD": [
        ("XAUUSD", "INVERSE"),
        ("EURUSD", "INVERSE"),
        ("GBPUSD", "INVERSE"),
        ("AUDUSD", "INVERSE"),
        ("USDJPY", "DIRECT"),
        ("USDCHF", "DIRECT"),
        ("USDCAD", "DIRECT"),
    ],
    "EUR": [
        ("EURUSD", "DIRECT"),
        ("EURGBP", "DIRECT"),
        ("EURCHF", "DIRECT"),
        ("EURCAD", "DIRECT"),
    ],
    "GBP": [
        ("GBPUSD", "DIRECT"),
        ("EURGBP", "INVERSE"),
        ("GBPCHF", "DIRECT"),
    ],
    "JPY": [
        ("USDJPY", "INVERSE"),
        ("EURJPY", "INVERSE"),
        ("AUDJPY", "INVERSE"),
    ],
    "CHF": [
        ("USDCHF", "INVERSE"),
        ("EURCHF", "INVERSE"),
        ("AUDCHF", "INVERSE"),
    ],
    "AUD": [
        ("AUDUSD", "DIRECT"),
        ("AUDNZD", "DIRECT"),
        ("AUDCHF", "DIRECT"),
        ("AUDCAD", "DIRECT"),
    ],
    "NZD": [
        ("NZDUSD", "DIRECT"),
        ("AUDNZD", "INVERSE"),
    ],
    "CAD": [
        ("USDCAD", "INVERSE"),
        ("AUDCAD", "INVERSE"),
        ("EURCAD", "INVERSE"),
    ],
    "CNY": [
        ("XAUUSD", "DIRECT"),
        ("AUDUSD", "DIRECT"),
    ],
}

COUNTRY_TO_CCY = {
    "united states": "USD",
    "euro area": "EUR",
    "eurozone": "EUR",
    "germany": "EUR",
    "france": "EUR",
    "italy": "EUR",
    "spain": "EUR",
    "united kingdom": "GBP",
    "japan": "JPY",
    "switzerland": "CHF",
    "australia": "AUD",
    "new zealand": "NZD",
    "canada": "CAD",
    "china": "CNY",
}

# Mots-clés d'annonces où un chiffre PLUS BAS est HAUSSIER pour la devise (ex: Chômage)
INVERSE_INDICATORS = (
    "unemployment",
    "jobless",
    "claimant count",
)


def parse_numeric_value(raw: Optional[str]) -> Optional[float]:
    """Extrait la valeur numérique d'une chaîne comme '0.3%', '-15.2K', '218K', '$985B'."""
    if not raw:
        return None
    s = raw.strip().replace(",", "")
    m = re.search(r"[-+]?\d+(?:\.\d+)?", s)
    if not m:
        return None
    val = float(m.group(0))
    upper = s.upper()
    if "T" in upper:
        val *= 1_000_000.0
    elif "B" in upper:
        val *= 1_000.0
    elif "M" in upper:
        val *= 1.0
    elif "K" in upper:
        val *= 0.001
    return val


def is_speech_or_statement(title: str) -> bool:
    t = title.lower()
    return any(
        k in t
        for k in (
            "speaks",
            "speech",
            "press conference",
            "statement",
            "minutes",
            "testifies",
            "hearing",
            "summit",
            "meeting",
        )
    )


def analyze_event_prediction(
    title: str,
    ccy: str,
    impact: str,
    forecast: str,
    previous: str,
    actual: str = "",
) -> dict:
    """
    Analyse une annonce économique et génère :
    - Le biais attendu sur la devise (BULLISH / BEARISH / NEUTRAL)
    - L'impact détaillé sur l'Or (XAUUSD) et sur les paires Forex concernées
    - Les 2 scénarios opérationnels (Si chiffre > Prévision vs Si chiffre < Prévision)
    - Le verdict immédiat si le chiffre réel (Actual) vient de tomber !
    """
    t_low = (title or "").lower()
    lower_is_bullish = any(k in t_low for k in INVERSE_INDICATORS)
    speech = is_speech_or_statement(title)

    f_num = parse_numeric_value(forecast)
    p_num = parse_numeric_value(previous)
    a_num = parse_numeric_value(actual)

    impacted = CURRENCY_IMPACTED_PAIRS.get(ccy, [])

    def format_pair_effects(ccy_strong: bool) -> List[dict]:
        out = []
        for sym, rel in impacted[:5]:
            bullish_pair = ccy_strong if rel == "DIRECT" else (not ccy_strong)
            out.append(
                {
                    "symbol": sym,
                    "bias": "BUY" if bullish_pair else "SELL",
                    "label": f"{'🟢 Haussier' if bullish_pair else '🔴 Baissier'} {sym}",
                }
            )
        return out

    effects_if_ccy_strong = format_pair_effects(True)
    effects_if_ccy_weak = format_pair_effects(False)

    if speech:
        scenario_high = (
            f"Ton Hawkish (taux fermes) ➔ {ccy} Fort ↗ : "
            + ", ".join(e["label"] for e in effects_if_ccy_strong[:3])
        )
        scenario_low = (
            f"Ton Dovish (baisse de taux) ➔ {ccy} Faible ↘ : "
            + ", ".join(e["label"] for e in effects_if_ccy_weak[:3])
        )
    elif lower_is_bullish:
        scenario_high = (
            f"Si Chiffre < {forecast or previous or 'Prévision'} ( baisse chômage ) ➔ {ccy} Fort ↗ : "
            + ", ".join(e["label"] for e in effects_if_ccy_strong[:3])
        )
        scenario_low = (
            f"Si Chiffre > {forecast or previous or 'Prévision'} ( hausse chômage ) ➔ {ccy} Faible ↘ : "
            + ", ".join(e["label"] for e in effects_if_ccy_weak[:3])
        )
    else:
        scenario_high = (
            f"Si Chiffre > {forecast or previous or 'Prévision'} ➔ {ccy} Fort ↗ : "
            + ", ".join(e["label"] for e in effects_if_ccy_strong[:3])
        )
        scenario_low = (
            f"Si Chiffre < {forecast or previous or 'Prévision'} ➔ {ccy} Faible ↘ : "
            + ", ".join(e["label"] for e in effects_if_ccy_weak[:3])
        )

    # 1) Si le chiffre RÉEL (Actual) est déjà sorti : Verdict réel !
    ccy_bias = "NEUTRAL"
    summary = ""
    pair_predictions: List[dict] = []
    phase = "PRE_RELEASE"

    ref_num = f_num if f_num is not None else p_num
    ref_str = forecast if f_num is not None else previous

    if a_num is not None and ref_num is not None:
        phase = "RELEASED"
        if a_num > ref_num:
            ccy_strong = not lower_is_bullish
            ccy_bias = "BULLISH" if ccy_strong else "BEARISH"
            pair_predictions = effects_if_ccy_strong if ccy_strong else effects_if_ccy_weak
            summary = (
                f"⚡ Publié ({actual}) supérieur à l'attente ({ref_str}) ➔ "
                f"{ccy} {'renforcé ↗' if ccy_strong else 'affaibli ↘'}."
            )
        elif a_num < ref_num:
            ccy_strong = lower_is_bullish
            ccy_bias = "BULLISH" if ccy_strong else "BEARISH"
            pair_predictions = effects_if_ccy_strong if ccy_strong else effects_if_ccy_weak
            summary = (
                f"⚡ Publié ({actual}) inférieur à l'attente ({ref_str}) ➔ "
                f"{ccy} {'renforcé ↗' if ccy_strong else 'affaibli ↘'}."
            )
        else:
            summary = f"⚖️ Publié ({actual}) exactement conforme au consensus ({ref_str}) ➔ Réaction neutre / range."

    # 2) Avant l'annonce : Prédiction selon Consensus (Forecast) vs Précédent (Previous)
    elif f_num is not None and p_num is not None:
        if f_num > p_num:
            ccy_strong = not lower_is_bullish
            ccy_bias = "BULLISH" if ccy_strong else "BEARISH"
            pair_predictions = effects_if_ccy_strong if ccy_strong else effects_if_ccy_weak
            summary = (
                f"🔮 Prévision ({forecast}) en hausse vs précédent ({previous}) : "
                f"le consensus penche pour un {ccy} {'plus fort ↗' if ccy_strong else 'plus faible ↘'}."
            )
        elif f_num < p_num:
            ccy_strong = lower_is_bullish
            ccy_bias = "BULLISH" if ccy_strong else "BEARISH"
            pair_predictions = effects_if_ccy_strong if ccy_strong else effects_if_ccy_weak
            summary = (
                f"🔮 Prévision ({forecast}) en baisse vs précédent ({previous}) : "
                f"le consensus penche pour un {ccy} {'plus fort ↗' if ccy_strong else 'plus faible ↘'}."
            )
        else:
            summary = f"⚖️ Consensus ({forecast}) stable par rapport au précédent ({previous}) — attendre l'écart à la sortie."
    else:
        if speech:
            summary = f"🎙️ Intervention / Banque centrale ({ccy}) : forte volatilité possible sur mèches M5/M15."
        else:
            summary = f"📊 Surveiller l'écart par rapport à {forecast or previous or 'la référence'} à la publication."

    # Prédiction spécifique Or (XAUUSD) si USD ou CNY ou Majeure
    gold_bias = "NEUTRAL"
    for p in pair_predictions:
        if p["symbol"] == "XAUUSD":
            gold_bias = p["bias"]
            break

    return {
        "phase": phase,
        "ccy_bias": ccy_bias,
        "gold_bias": gold_bias,
        "summary": summary,
        "pair_predictions": pair_predictions,
        "scenario_bull_ccy": scenario_high,
        "scenario_bear_ccy": scenario_low,
    }


class MacroIntelEngine:
    """
    Agrège et met en cache (sans surcharger les APIs publiques) :
    1. Calendrier Forex Factory + Résultats réels Myfxbook RSS
    2. Scanner Technique Multi-Timeframe TradingView (XAUUSD + 13 paires Forex + DXY)
    3. Génère le Radar Prédictions (Or + Forex) & déclenche les alertes pré-news.
    """

    def __init__(self):
        self._cal_cache: List[dict] = []
        self._cal_ts: float = 0.0
        self._radar_cache: dict = {"assets": [], "dxy": None, "updated_at": None}
        self._radar_ts: float = 0.0
        self._ai_cache: Dict[str, Tuple[float, str]] = {}
        self.notified_keys: set = set()

    def is_gemini_configured(self, override_key: Optional[str] = None) -> bool:
        k = (override_key or os.getenv("GEMINI_API_KEY", "")).strip()
        return bool(k)

    def _call_gemini(self, system_prompt: str, user_prompt: str, override_key: Optional[str] = None) -> str:
        api_key = (override_key or os.getenv("GEMINI_API_KEY", "")).strip()
        if not api_key:
            raise RuntimeError("Clé GEMINI_API_KEY non configurée sur le serveur.")
        from google import genai

        client = genai.Client(api_key=api_key)
        interaction = client.interactions.create(
            model="gemini-3.5-flash-lite",
            system_instruction=system_prompt,
            input=user_prompt,
            store=False,
        )
        return (interaction.output_text or "").strip()

    def generate_ai_event_briefing(self, event_id: str, override_key: Optional[str] = None) -> str:
        """Génère un briefing d'analyste macro en français avec Gemini IA pour une annonce économique."""
        cal = self.get_calendar()
        ev = next((x for x in cal if x["id"] == event_id), None)
        if not ev:
            raise ValueError("Annonce introuvable dans le calendrier.")

        cache_key = f"ev:{event_id}:{ev.get('actual', '')}"
        now = time.time()
        if cache_key in self._ai_cache and (now - self._ai_cache[cache_key][0]) < 1800:
            return self._ai_cache[cache_key][1]

        radar = self.get_market_radar()
        dxy = radar.get("dxy") or {}
        assets_map = {a["symbol"]: a for a in radar.get("assets", [])}
        gold = assets_map.get("XAUUSD") or {}

        ccy = ev["currency"]
        impacted_syms = [s for s, _ in CURRENCY_IMPACTED_PAIRS.get(ccy, [])[:4]]
        live_context_lines = []
        if dxy:
            live_context_lines.append(f"- Dollar Index (DXY) : {dxy.get('price')} ({dxy.get('bias')})")
        if gold:
            live_context_lines.append(
                f"- Or (XAUUSD) : prix {gold.get('price')}, Support {gold.get('support')}, Résistance {gold.get('resistance')}, Verdict technique {gold.get('verdict')}"
            )
        for sym in impacted_syms:
            if sym != "XAUUSD" and sym in assets_map:
                a = assets_map[sym]
                live_context_lines.append(
                    f"- {sym} : prix {a.get('price')}, Support {a.get('support')}, Résistance {a.get('resistance')}, Verdict {a.get('verdict')}"
                )

        sys_inst = (
            "Tu es un analyste macroéconomique senior spécialisé sur l'Or (XAUUSD) et le Forex (SMC / Price Action). "
            "Rédige en français clair, direct et professionnel (maximum 6 lignes courtes avec puces •, sans jargon inutile ni avertissement légal générique). "
            "Donne : 1) L'enjeu de cette annonce, 2) L'impact précis sur XAUUSD et les paires Forex concernées selon la surprise, "
            "3) Le piège classique de liquidité (fausse mèche M5) à éviter à la sortie."
        )
        prompt = (
            f"Annonce : [{ccy}] {ev['title']} (Impact : {ev['impact']}, {ev.get('countdown', '')})\n"
            f"Précédent : {ev['previous']} | Prévision (Consensus) : {ev['forecast']} | Publié (Actual) : {ev['actual'] or 'Pas encore publié'}\n"
            f"Contexte marché en direct :\n" + "\n".join(live_context_lines)
        )

        text = self._call_gemini(sys_inst, prompt, override_key=override_key)
        if text:
            self._ai_cache[cache_key] = (now, text)
        return text

    def generate_ai_asset_briefing(self, symbol: str, override_key: Optional[str] = None) -> str:
        """Génère un plan d'analyse IA (Technique TradingView + Macro Calendrier + DXY) sur XAUUSD ou une paire Forex."""
        sym_up = symbol.upper().strip()
        now = time.time()
        cache_key = f"asset:{sym_up}"
        if cache_key in self._ai_cache and (now - self._ai_cache[cache_key][0]) < 600:
            return self._ai_cache[cache_key][1]

        radar = self.get_market_radar()
        asset = next((a for a in radar.get("assets", []) if a["symbol"] == sym_up), None)
        if not asset:
            raise ValueError(f"Actif {sym_up} non trouvé dans le Radar.")

        dxy = radar.get("dxy") or {}
        cal = self.get_calendar()
        upcoming = [
            f"[{e['currency']}] {e['title']} ({e['countdown']}, Prévu {e['forecast']} vs Préc. {e['previous']})"
            for e in cal
            if not e.get("is_past") and e.get("impact") in ("High", "Medium")
        ][:5]

        sys_inst = (
            "Tu es un analyste institutionnel Or (XAUUSD) et Forex. "
            "Rédige un briefing opérationnel en français en 4 puces courtes (•) maximum : "
            "1) Biais directionnel & corrélation Dollar/Macro, "
            "2) Lecture multi-timeframe (H1/H4/D1 & RSI), "
            "3) Quelle zone clé (Support ou Résistance) attendre pour guetter une confirmation (CHoCH / rejet M5-M15), "
            "4) Risque news à surveiller."
        )
        prompt = (
            f"Actif : {asset['symbol']} ({asset['label']})\n"
            f"Prix actuel : {asset['price']} ({asset['change_pct']}%)\n"
            f"Signaux TradingView : H1={asset['tv_h1']}, H4={asset['tv_h4']}, D1={asset['tv_d1']} | RSI H1={asset['rsi_h1']}, RSI H4={asset['rsi_h4']}\n"
            f"Verdict composite : {asset['verdict']} (Confiance {asset['confidence']}%)\n"
            f"Support Clé : {asset['support']} | Résistance Clé : {asset['resistance']}\n"
            f"Dollar Index DXY : {dxy.get('price', '—')} ({dxy.get('bias', '—')})\n"
            f"Prochaines annonces économiques majeures : {'; '.join(upcoming) if upcoming else 'Aucune annonce majeure imminente'}"
        )

        text = self._call_gemini(sys_inst, prompt, override_key=override_key)
        if text:
            self._ai_cache[cache_key] = (now, text)
        return text

    def _fetch_myfxbook_actuals(self) -> Tuple[Dict[str, str], List[dict]]:
        """
        Lit le flux RSS Myfxbook pour :
        1. Récupérer les chiffres 'Actual' déjà sortis
        2. Compléter le calendrier si Forex Factory est en fin de semaine.
        """
        actual_by_title: Dict[str, str] = {}
        extra_events: List[dict] = []
        try:
            r = requests.get(MYFXBOOK_RSS_URL, headers={"User-Agent": USER_AGENT}, timeout=10)
            if not r.ok:
                return actual_by_title, extra_events
            root = ET.fromstring(r.text)
            for it in root.findall("./channel/item"):
                raw_title = (it.findtext("title") or "").strip()
                pub = (it.findtext("pubDate") or "").strip()
                desc = it.findtext("description") or ""
                if not raw_title or not desc:
                    continue

                tds = re.findall(r"<td[^>]*>(.*?)</td>", desc, flags=re.DOTALL | re.IGNORECASE)
                if len(tds) < 5:
                    continue

                imp_html = tds[1].lower()
                if "high-impact" in imp_html:
                    impact = "High"
                elif "medium-impact" in imp_html:
                    impact = "Medium"
                elif "low-impact" in imp_html:
                    impact = "Low"
                else:
                    continue

                clean_td = lambda s: re.sub(r"<[^>]+>", "", s).strip()
                prev_val = clean_td(tds[2])
                cons_val = clean_td(tds[3])
                act_val = clean_td(tds[4])

                # Identifier le pays / la devise au début du titre Myfxbook
                ccy = None
                event_name = raw_title
                low_title = raw_title.lower()
                for country_name, code in COUNTRY_TO_CCY.items():
                    if low_title.startswith(country_name + " "):
                        ccy = code
                        event_name = raw_title[len(country_name) :].strip()
                        break

                if act_val:
                    norm_key = re.sub(r"[^a-z0-9]", "", event_name.lower())[:24]
                    if ccy:
                        actual_by_title[f"{ccy}:{norm_key}"] = act_val

                if ccy and pub:
                    try:
                        dt = parsedate_to_datetime(pub).astimezone(timezone.utc)
                        extra_events.append(
                            {
                                "title": event_name,
                                "country": ccy,
                                "dt_utc": dt,
                                "impact": impact,
                                "forecast": cons_val,
                                "previous": prev_val,
                                "actual": act_val,
                                "source": "Myfxbook",
                            }
                        )
                    except Exception:
                        pass
        except Exception as exc:
            log.warning("Myfxbook RSS err: %s", exc)
        return actual_by_title, extra_events

    def get_calendar(self, force: bool = False) -> List[dict]:
        now = time.time()
        if not force and self._cal_cache and (now - self._cal_ts) < 300:
            self._refresh_countdowns(self._cal_cache)
            return self._cal_cache

        actuals_map, mfx_events = self._fetch_myfxbook_actuals()
        raw_events: List[dict] = []
        seen_keys = set()

        # 1. Forex Factory (source principale)
        try:
            r = requests.get(FF_THISWEEK_URL, headers={"User-Agent": USER_AGENT}, timeout=10)
            if r.ok:
                for item in r.json():
                    imp = item.get("impact", "")
                    if imp not in ("High", "Medium", "Low"):
                        continue
                    ccy = (item.get("country") or "").upper().strip()
                    title = (item.get("title") or "").strip()
                    date_str = item.get("date") or ""
                    if not ccy or not title or not date_str:
                        continue
                    try:
                        dt = datetime.fromisoformat(date_str).astimezone(timezone.utc)
                    except Exception:
                        continue

                    norm_t = re.sub(r"[^a-z0-9]", "", title.lower())[:24]
                    actual_val = actuals_map.get(f"{ccy}:{norm_t}", "")
                    dedup_k = f"{ccy}:{dt.strftime('%Y-%m-%d %H')}:{norm_t[:12]}"
                    seen_keys.add(dedup_k)

                    raw_events.append(
                        {
                            "title": title,
                            "country": ccy,
                            "dt_utc": dt,
                            "impact": imp,
                            "forecast": (item.get("forecast") or "").strip(),
                            "previous": (item.get("previous") or "").strip(),
                            "actual": actual_val,
                            "source": "ForexFactory",
                        }
                    )
        except Exception as exc:
            log.warning("ForexFactory calendar err: %s", exc)

        # 2. Complément Myfxbook (utile le week-end / changement de semaine ou pour Actual)
        for ev in mfx_events:
            norm_t = re.sub(r"[^a-z0-9]", "", ev["title"].lower())[:12]
            dedup_k = f"{ev['country']}:{ev['dt_utc'].strftime('%Y-%m-%d %H')}:{norm_t}"
            if dedup_k not in seen_keys:
                seen_keys.add(dedup_k)
                raw_events.append(ev)

        raw_events.sort(key=lambda x: x["dt_utc"])

        enriched: List[dict] = []
        for idx, ev in enumerate(raw_events):
            analysis = analyze_event_prediction(
                title=ev["title"],
                ccy=ev["country"],
                impact=ev["impact"],
                forecast=ev["forecast"],
                previous=ev["previous"],
                actual=ev["actual"],
            )
            dt_iso = ev["dt_utc"].isoformat()
            enriched.append(
                {
                    "id": f"{ev['country']}_{int(ev['dt_utc'].timestamp())}_{idx}",
                    "title": ev["title"],
                    "currency": ev["country"],
                    "impact": ev["impact"],
                    "time_utc": dt_iso,
                    "timestamp": ev["dt_utc"].timestamp(),
                    "forecast": ev["forecast"] or "—",
                    "previous": ev["previous"] or "—",
                    "actual": ev["actual"] or "",
                    "source": ev["source"],
                    "analysis": analysis,
                }
            )

        self._refresh_countdowns(enriched)
        self._cal_cache = enriched
        self._cal_ts = now
        return enriched

    def _refresh_countdowns(self, events: List[dict]) -> None:
        now_ts = datetime.now(timezone.utc).timestamp()
        for ev in events:
            diff_min = int(round((ev["timestamp"] - now_ts) / 60.0))
            ev["minutes_until"] = diff_min
            if diff_min > 0:
                if diff_min >= 1440:
                    d = diff_min // 1440
                    h = (diff_min % 1440) // 60
                    ev["countdown"] = f"Dans {d}j {h}h"
                elif diff_min >= 60:
                    ev["countdown"] = f"Dans {diff_min // 60}h {diff_min % 60:02d}m"
                else:
                    ev["countdown"] = f"⏱️ Dans {diff_min} min"
                ev["is_past"] = False
            elif diff_min >= -30:
                ev["countdown"] = "🔴 EN COURS"
                ev["is_past"] = False
            else:
                ev["countdown"] = "Terminé"
                ev["is_past"] = True

    def get_market_radar(self, force: bool = False) -> dict:
        """
        Croise en direct :
        1. Scanner Technique Multi-Timeframe TradingView (H1 + H4 + D1 + RSI + Supports/Résistances H4/D1)
        2. Direction du Dollar Index (DXY)
        3. Pression fondamentale des annonces économiques à venir (Forex Factory / Myfxbook)
        pour produire une prédiction chiffrée sur l'OR (XAUUSD) ET sur les 13 paires FOREX !
        """
        now = time.time()
        if not force and self._radar_cache["assets"] and (now - self._radar_ts) < 120:
            return self._radar_cache

        calendar = self.get_calendar()
        # Calculer le biais fondamental par devise sur les prochaines 36h et dernières 12h
        ccy_macro_score: Dict[str, float] = {}
        ccy_next_high_news: Dict[str, str] = {}

        for ev in calendar:
            m = ev.get("minutes_until", 0)
            ccy = ev["currency"]
            imp_weight = 1.0 if ev["impact"] == "High" else (0.45 if ev["impact"] == "Medium" else 0.15)

            if -15 <= m <= 480 and ev["impact"] == "High" and ccy not in ccy_next_high_news:
                ccy_next_high_news[ccy] = f"{ev['title']} ({ev['countdown']})"

            if -720 <= m <= 2160:
                cb = ev["analysis"]["ccy_bias"]
                if cb == "BULLISH":
                    ccy_macro_score[ccy] = ccy_macro_score.get(ccy, 0.0) + imp_weight
                elif cb == "BEARISH":
                    ccy_macro_score[ccy] = ccy_macro_score.get(ccy, 0.0) - imp_weight

        tickers = [a["tv"] for a in RADAR_ASSETS] + ["TVC:DXY"]
        columns = [
            "Recommend.All|60",   # 0: Score TV H1 (-1 à +1)
            "Recommend.All|240",  # 1: Score TV H4 (-1 à +1)
            "Recommend.All",      # 2: Score TV D1 (-1 à +1)
            "RSI|60",             # 3: RSI H1
            "RSI|240",            # 4: RSI H4
            "close",              # 5: Prix actuel
            "change",             # 6: Variation % jour
            "high|240",           # 7: Résistance H4
            "low|240",            # 8: Support H4
            "high",               # 9: Haut du jour (Résistance D1)
            "low",                # 10: Bas du jour (Support D1)
            "EMA50|60",           # 11: EMA 50 H1
        ]

        tv_rows: Dict[str, list] = {}
        try:
            r = requests.post(
                TV_SCAN_URL,
                json={"symbols": {"tickers": tickers, "query": {"types": []}}, "columns": columns},
                headers={"User-Agent": USER_AGENT},
                timeout=10,
            )
            if r.ok:
                for row in r.json().get("data", []):
                    tv_rows[row["s"]] = row["d"]
        except Exception as exc:
            log.warning("TradingView scanner err: %s", exc)

        dxy_raw = tv_rows.get("TVC:DXY")
        dxy_info = None
        dxy_score = 0.0
        if dxy_raw:
            s60 = float(dxy_raw[0] or 0.0)
            s240 = float(dxy_raw[1] or 0.0)
            sd1 = float(dxy_raw[2] or 0.0)
            dxy_score = 0.45 * s60 + 0.35 * s240 + 0.20 * sd1
            dxy_info = {
                "price": round(float(dxy_raw[5] or 0.0), 3),
                "change_pct": round(float(dxy_raw[6] or 0.0), 2),
                "bias": "HAUSSIER (USD Fort ↗)" if dxy_score > 0.12 else ("BAISSIER (USD Faible ↘)" if dxy_score < -0.12 else "NEUTRE (Range)"),
                "score": round(dxy_score, 3),
            }

        results = []
        for asset in RADAR_ASSETS:
            d = tv_rows.get(asset["tv"])
            if not d or d[5] is None:
                continue

            rec_h1 = float(d[0] or 0.0)
            rec_h4 = float(d[1] or 0.0)
            rec_d1 = float(d[2] or 0.0)
            rsi_h1 = round(float(d[3] or 50.0), 1)
            rsi_h4 = round(float(d[4] or 50.0), 1)
            price = float(d[5])
            chg = round(float(d[6] or 0.0), 2)
            r_h4 = float(d[7] or price)
            s_h4 = float(d[8] or price)
            r_d1 = float(d[9] or r_h4)
            s_d1 = float(d[10] or s_h4)
            ema50_h1 = float(d[11] or price)

            # 1) Score Technique TradingView (-1 à +1)
            tech_score = 0.40 * rec_h1 + 0.35 * rec_h4 + 0.25 * rec_d1

            # 2) Score Corrélation Dollar DXY (-1 à +1)
            corr_score = 0.0
            if asset["quote"] == "USD":
                corr_score = -dxy_score
            elif asset["base"] == "USD":
                corr_score = dxy_score

            # 3) Score Macro Calendrier Éco (-1 à +1)
            base_m = ccy_macro_score.get(asset["base"], 0.0)
            quote_m = ccy_macro_score.get(asset["quote"], 0.0)
            macro_raw = base_m - quote_m
            macro_score = max(-1.0, min(1.0, macro_raw * 0.45))

            # Score Composite (-1 à +1) -> Probabilité directionnelle 50%..95%
            composite = 0.60 * tech_score + 0.22 * corr_score + 0.18 * macro_score
            abs_c = abs(composite)
            confidence = int(min(92, round(52 + abs_c * 46)))

            if composite >= 0.35:
                verdict = "FORT HAUSSIER (BUY)"
                bias_dir = "BUY"
            elif composite >= 0.10:
                verdict = "BIAIS HAUSSIER (BUY)"
                bias_dir = "BUY"
            elif composite <= -0.35:
                verdict = "FORT BAISSIER (SELL)"
                bias_dir = "SELL"
            elif composite <= -0.10:
                verdict = "BIAIS BAISSIER (SELL)"
                bias_dir = "SELL"
            else:
                verdict = "NEUTRE / ATTENTE ZONE"
                bias_dir = "POI"

            def tv_lbl(v: float) -> str:
                return "Achat" if v > 0.15 else ("Vente" if v < -0.15 else "Neutre")

            # Niveaux clés intelligents (Support = min de bas H4 / D1 pertinent, Résistance = max de haut H4 / D1)
            support = s_h4 if s_h4 < price else s_d1
            resistance = r_h4 if r_h4 > price else r_d1
            if support >= price:
                support = round(price * 0.9965, 5)
            if resistance <= price:
                resistance = round(price * 1.0035, 5)

            # Avertissement News Rouge imminente sur l'une des 2 devises
            warn_list = []
            if asset["base"] in ccy_next_high_news:
                warn_list.append(f"{asset['base']}: {ccy_next_high_news[asset['base']]}")
            if asset["quote"] in ccy_next_high_news:
                warn_list.append(f"{asset['quote']}: {ccy_next_high_news[asset['quote']]}")

            reasons = [
                f"TradingView : H1 {tv_lbl(rec_h1)} • H4 {tv_lbl(rec_h4)} • D1 {tv_lbl(rec_d1)} (RSI H1 {rsi_h1})",
            ]
            if dxy_info and (asset["base"] == "USD" or asset["quote"] == "USD"):
                reasons.append(f"Dollar DXY : {dxy_info['bias']}")
            if abs(macro_score) > 0.05:
                reasons.append(
                    f"Calendrier Macro : favorable {'à la hausse ↗' if macro_score > 0 else 'à la baisse ↘'}"
                )

            results.append(
                {
                    "symbol": asset["symbol"],
                    "label": asset["label"],
                    "category": asset["cat"],
                    "price": price,
                    "change_pct": chg,
                    "ema50_h1": ema50_h1,
                    "rsi_h1": rsi_h1,
                    "rsi_h4": rsi_h4,
                    "tv_h1": tv_lbl(rec_h1),
                    "tv_h4": tv_lbl(rec_h4),
                    "tv_d1": tv_lbl(rec_d1),
                    "bias_dir": bias_dir,
                    "verdict": verdict,
                    "confidence": confidence,
                    "composite_score": round(composite, 3),
                    "support": support,
                    "resistance": resistance,
                    "reasons": reasons,
                    "news_warning": " | ".join(warn_list),
                }
            )

        out = {
            "assets": results,
            "dxy": dxy_info,
            "updated_at": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        }
        self._radar_cache = out
        self._radar_ts = now
        return out
