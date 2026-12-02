"""
Bot Telegram Prédiction Football
- Score actuel ≠ prédiction (toujours séparés)
- Live : stats en direct (buts, corners, cartons) + H2H → prédiction finale
- Pas de cotes bookmakers : modèle IA (stats + H2H + forces)
"""
import os
import re
import time
import logging
import requests
from datetime import datetime
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes
from telegram.constants import ParseMode

logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "9147810550:AAGONtIiLM0Eu2P02Gzf7aXthI8J8eWQpSs")
API_KEY = os.getenv("API_FOOTBALL_KEY", "318dafbcd432e33b5623fe09f5ee65c9")
API_BASE = "https://v3.football.api-sports.io"
HEADERS = {"x-apisports-key": API_KEY}
MAX_MATCHES = 12

_cache = {}
PRIORITY_IDS = {2, 3, 848, 39, 140, 135, 78, 61, 94, 88, 203, 71, 128, 253, 307}


def cache_get(key, ttl=600):
    if key in _cache:
        ts, val = _cache[key]
        if time.time() - ts < ttl:
            return val
    return None


def cache_set(key, val):
    _cache[key] = (time.time(), val)


def api_get(endpoint, params=None):
    try:
        r = requests.get(f"{API_BASE}/{endpoint}", headers=HEADERS, params=params or {}, timeout=15)
        data = r.json()
        if data.get("errors"):
            logger.warning(f"API error: {data['errors']}")
            return None
        return data.get("response", [])
    except Exception as e:
        logger.error(f"Request error: {e}")
        return None


def get_live():
    c = cache_get("live", 40)
    if c is not None:
        return c
    data = api_get("fixtures", {"live": "all"}) or []
    cache_set("live", data)
    return data


def get_today():
    today = datetime.utcnow().strftime("%Y-%m-%d")
    c = cache_get(f"today:{today}", 480)
    if c is not None:
        return c
    data = api_get("fixtures", {"date": today, "timezone": "Europe/Paris"}) or []
    cache_set(f"today:{today}", data)
    return data


def get_fixture(fid):
    c = cache_get(f"fix:{fid}", 90)
    if c is not None:
        return c
    data = api_get("fixtures", {"id": fid})
    result = data[0] if data else None
    if result:
        cache_set(f"fix:{fid}", result)
    return result


def get_predictions(fid):
    c = cache_get(f"pred:{fid}", 900)
    if c is not None:
        return c
    data = api_get("predictions", {"fixture": fid})
    result = data[0] if data else None
    if result:
        cache_set(f"pred:{fid}", result)
    return result


def get_statistics(fid):
    """Stats match (corners, cartons, tirs…) — utile en live"""
    c = cache_get(f"stats:{fid}", 60)
    if c is not None:
        return c
    data = api_get("fixtures/statistics", {"fixture": fid})
    if data:
        cache_set(f"stats:{fid}", data)
    return data or []


def get_h2h(t1, t2):
    key = f"h2h:{min(t1, t2)}-{max(t1, t2)}"
    c = cache_get(key, 43200)
    if c is not None:
        return c[:6]
    data = api_get("fixtures/headtohead", {"h2h": f"{t1}-{t2}"}) or []
    cleaned = []
    for m in data:
        try:
            gh = m.get("goals", {}).get("home")
            ga = m.get("goals", {}).get("away")
            st = m.get("fixture", {}).get("status", {}).get("short", "")
            if gh is not None and ga is not None and st == "FT":
                cleaned.append(m)
        except Exception:
            continue
    cache_set(key, cleaned)
    return cleaned[:6]


def is_priority(f):
    lid = f.get("league", {}).get("id")
    if lid in PRIORITY_IDS:
        return True
    name = (f.get("league", {}).get("name") or "").lower()
    keys = [
        "champions league", "europa league", "premier league", "la liga",
        "serie a", "bundesliga", "ligue 1", "conference league",
        "primeira", "eredivisie", "super lig",
    ]
    return any(k in name for k in keys)


def only_upcoming(fixtures):
    return [f for f in fixtures if f.get("fixture", {}).get("status", {}).get("short") in {"NS", "TBD", "NST"}]


def only_live(fixtures):
    return [
        f for f in fixtures
        if f.get("fixture", {}).get("status", {}).get("short") in {"1H", "2H", "HT", "ET", "P", "BT", "LIVE", "INT"}
    ]


def sort_priority(fixtures):
    prio, other = [], []
    for f in fixtures:
        (prio if is_priority(f) else other).append(f)
    prio.sort(key=lambda x: x.get("fixture", {}).get("date", ""))
    other.sort(key=lambda x: x.get("fixture", {}).get("date", ""))
    return prio + other


def safe(d, *keys, default=None):
    for k in keys:
        if isinstance(d, dict):
            d = d.get(k, default)
        else:
            return default
    return d


def parse_num(s):
    if s is None:
        return None
    m = re.search(r"(-?\d+\.?\d*)", str(s).replace(",", "."))
    if not m:
        return None
    try:
        return float(m.group(1))
    except Exception:
        return None


def parse_stat_int(val):
    if val is None:
        return 0
    if isinstance(val, (int, float)):
        return int(val)
    m = re.search(r"(\d+)", str(val))
    return int(m.group(1)) if m else 0


def extract_live_stats(stats_response):
    """
    stats_response = liste [{team, statistics: [{type, value}, ...]}, ...]
    Retourne dict agrégé home/away.
    """
    out = {
        "corners_h": 0, "corners_a": 0,
        "yellow_h": 0, "yellow_a": 0,
        "red_h": 0, "red_a": 0,
        "shots_h": 0, "shots_a": 0,
        "shots_on_h": 0, "shots_on_a": 0,
        "possession_h": 50, "possession_a": 50,
        "attacks_h": 0, "attacks_a": 0,
        "dangerous_h": 0, "dangerous_a": 0,
        "available": False,
    }
    if not stats_response or len(stats_response) < 1:
        return out

    def fill(side, statistics):
        for item in statistics or []:
            t = (item.get("type") or "").lower()
            v = item.get("value")
            if "corner" in t:
                out[f"corners_{side}"] = parse_stat_int(v)
            elif "yellow" in t:
                out[f"yellow_{side}"] = parse_stat_int(v)
            elif t == "red cards" or (t.startswith("red") and "card" in t):
                out[f"red_{side}"] = parse_stat_int(v)
            elif t == "total shots" or t == "shots total":
                out[f"shots_{side}"] = parse_stat_int(v)
            elif "shots on goal" in t or t == "shots on goal":
                out[f"shots_on_{side}"] = parse_stat_int(v)
            elif "ball possession" in t or "possession" in t:
                out[f"possession_{side}"] = parse_stat_int(v) or 50
            elif t == "attacks":
                out[f"attacks_{side}"] = parse_stat_int(v)
            elif "dangerous" in t:
                out[f"dangerous_{side}"] = parse_stat_int(v)

    # API renvoie souvent [home_team_stats, away_team_stats]
    try:
        if len(stats_response) >= 2:
            fill("h", stats_response[0].get("statistics"))
            fill("a", stats_response[1].get("statistics"))
            out["available"] = True
        elif len(stats_response) == 1:
            fill("h", stats_response[0].get("statistics"))
            out["available"] = True
    except Exception as e:
        logger.warning(f"stats parse: {e}")
    return out


def h2h_pairs(h2h, home_id):
    pairs = []
    for m in h2h or []:
        try:
            gh, ga = m["goals"]["home"], m["goals"]["away"]
            if m["teams"]["home"]["id"] == home_id:
                pairs.append((gh, ga))
            else:
                pairs.append((ga, gh))
        except Exception:
            continue
    return pairs


def to_goals(x):
    base = int(max(0, x))
    frac = x - base
    if frac >= 0.62:
        return base + 1
    return base


def build_prediction(pred, h2h_pairs_list=None, live=None):
    """
    live = {
      goals: (gh, ga), elapsed, status,
      stats: extract_live_stats result
    } or None for pre-match
    """
    r = {
        "ht": "0-0",
        "final": "1-0",
        "final_alt": None,
        "corners": "Over 8.5",
        "cards": "Over 3.5",
        "btts": "Non",
        "ou15": "Over 1.5",
        "ou25": "Under 2.5",
        "ou35": "Under 3.5",
        "winner": "N/A",
        "conf": "potentiel moyen",
        "xg": "1.10 - 1.00",
        "advice": "",
    }

    hp, ap, dp = 40, 30, 30
    att_h = att_a = def_h = def_a = form_h = form_a = 50
    total_eg = 2.2

    if pred:
        pct = safe(pred, "predictions", "percent", default={}) or {}
        try:
            hp = int(re.sub(r"[^\d]", "", str(pct.get("home", "40"))) or 40)
            ap = int(re.sub(r"[^\d]", "", str(pct.get("away", "30"))) or 30)
            dp = int(re.sub(r"[^\d]", "", str(pct.get("draw", "30"))) or 30)
        except Exception:
            pass
        uo = str(safe(pred, "predictions", "under_over", default="") or "")
        eg_h_api = parse_num(safe(pred, "predictions", "goals", "home"))
        eg_a_api = parse_num(safe(pred, "predictions", "goals", "away"))
        if eg_h_api is not None and 0 <= eg_h_api <= 5 and eg_a_api is not None and 0 <= eg_a_api <= 5:
            total_eg = eg_h_api + eg_a_api
        elif "Over" in uo:
            n = parse_num(uo)
            total_eg = (n + 0.35) if n else 2.6
        elif "Under" in uo:
            n = parse_num(uo)
            total_eg = max(0.8, (n - 0.35)) if n else 1.8
        w = safe(pred, "predictions", "winner", "name", default=None)
        if w:
            r["winner"] = w
        comp = safe(pred, "comparison", default={}) or {}

        def pct_val(side, key):
            v = safe(comp, key, side, default="50") or "50"
            try:
                return int(re.sub(r"[^\d]", "", str(v)) or 50)
            except Exception:
                return 50

        att_h, att_a = pct_val("home", "att"), pct_val("away", "att")
        def_h, def_a = pct_val("home", "def"), pct_val("away", "def")
        form_h, form_a = pct_val("home", "form"), pct_val("away", "form")

    # xG pré-match (forces, pas les cotes)
    eg_h = max(0.25, (att_h / 50.0) * ((100 - def_a) / 100.0) * 1.35 + (hp - ap) * 0.012)
    eg_a = max(0.25, (att_a / 50.0) * ((100 - def_h) / 100.0) * 1.25 + (ap - hp) * 0.012)
    eg_h *= 0.92 + form_h / 500.0
    eg_a *= 0.92 + form_a / 500.0

    if h2h_pairs_list:
        avg_h = sum(p[0] for p in h2h_pairs_list) / len(h2h_pairs_list)
        avg_a = sum(p[1] for p in h2h_pairs_list) / len(h2h_pairs_list)
        eg_h = eg_h * 0.65 + avg_h * 0.35
        eg_a = eg_a * 0.65 + avg_a * 0.35

    s = eg_h + eg_a
    if s > 0.2:
        scale = total_eg / s
        eg_h *= scale
        eg_a *= scale

    # ---------- LIVE : ajuster avec stats + score actuel ----------
    # La prédiction FINALE = score actuel + buts restants estimés (jamais confondre les deux)
    cur_h = cur_a = 0
    el = 0
    st = ""
    stats = None
    is_live = live is not None

    if is_live:
        cur_h, cur_a = live.get("goals") or (0, 0)
        cur_h = cur_h if cur_h is not None else 0
        cur_a = cur_a if cur_a is not None else 0
        el = live.get("elapsed") or 0
        st = live.get("status") or ""
        stats = live.get("stats")

        # Minutes restantes (approx)
        if st == "HT":
            remain = 45
        elif st in ("1H",) or el <= 45:
            remain = max(5, 90 - max(el, 1))
        else:
            remain = max(5, 90 - max(el, 45))

        # Rythme de buts observé
        played = max(el, 1) if st != "HT" else 45
        rate_h = cur_h / played
        rate_a = cur_a / played

        # Boost via stats live
        boost_h = boost_a = 1.0
        if stats and stats.get("available"):
            # Tirs cadrés / possession / corners → pression
            so_h, so_a = stats["shots_on_h"], stats["shots_on_a"]
            if so_h + so_a > 0:
                boost_h *= 0.85 + 0.3 * (so_h / max(1, so_h + so_a))
                boost_a *= 0.85 + 0.3 * (so_a / max(1, so_h + so_a))
            if stats["dangerous_h"] + stats["dangerous_a"] > 0:
                dh, da = stats["dangerous_h"], stats["dangerous_a"]
                boost_h *= 0.9 + 0.2 * (dh / max(1, dh + da))
                boost_a *= 0.9 + 0.2 * (da / max(1, dh + da))
            # Possession extrême
            if stats["possession_h"] >= 60:
                boost_h *= 1.08
            if stats["possession_a"] >= 60:
                boost_a *= 1.08

        # Buts restants estimés (mélange rythme live + xG pré-match)
        rest_h = (rate_h * 0.55 + (eg_h / 90) * 0.45) * remain * boost_h
        rest_a = (rate_a * 0.55 + (eg_a / 90) * 0.45) * remain * boost_a
        # plafonner
        rest_h = min(rest_h, 3.2)
        rest_a = min(rest_a, 3.2)

        pred_h = cur_h + to_goals(rest_h) if rest_h >= 0.55 else cur_h
        pred_a = cur_a + to_goals(rest_a) if rest_a >= 0.55 else cur_a
        # si fraction élevée, +1 possible
        if rest_h >= 0.55 and rest_h < 1 and (rest_h % 1) >= 0.55:
            pred_h = cur_h + 1
        if rest_a >= 0.55 and rest_a < 1 and (rest_a % 1) >= 0.55:
            pred_a = cur_a + 1
        if rest_h >= 1.5:
            pred_h = cur_h + to_goals(rest_h)
        if rest_a >= 1.5:
            pred_a = cur_a + to_goals(rest_a)

        r["final"] = f"{pred_h}-{pred_a}"
        if rest_h >= 0.4 or rest_a >= 0.4:
            alt_h = cur_h + (1 if rest_h >= 0.4 else 0)
            alt_a = cur_a + (1 if rest_a >= 0.4 else 0)
            alt = f"{alt_h}-{alt_a}"
            if alt != r["final"]:
                r["final_alt"] = alt

        r["xg"] = f"restes ~{rest_h:.2f}-{rest_a:.2f} | final visé {r['final']}"

        # Mi-temps
        if st == "HT":
            r["ht"] = f"{cur_h}-{cur_a} (réel)"
        elif st == "1H" or el < 45:
            # projection HT
            ht_remain = max(1, 45 - el)
            ht_add_h = 1 if rate_h * ht_remain * boost_h >= 0.55 else 0
            ht_add_a = 1 if rate_a * ht_remain * boost_a >= 0.55 else 0
            r["ht"] = f"{cur_h + ht_add_h}-{cur_a + ht_add_a}"
        else:
            # 2e mi-temps : HT déjà jouée — on n'a pas toujours le score HT
            r["ht"] = "déjà jouée"

        # Corners live → projection totale
        if stats and stats.get("available"):
            c_h, c_a = stats["corners_h"], stats["corners_a"]
            c_tot = c_h + c_a
            c_rate = c_tot / max(played, 1)
            c_final = c_tot + c_rate * remain
            if c_final >= 11.5:
                r["corners"] = f"Over 11.5 (live {c_tot})"
            elif c_final >= 10.5:
                r["corners"] = f"Over 10.5 (live {c_tot})"
            elif c_final >= 9.5:
                r["corners"] = f"Over 9.5 (live {c_tot})"
            elif c_final >= 8.5:
                r["corners"] = f"Over 8.5 (live {c_tot})"
            else:
                r["corners"] = f"Under 8.5 (live {c_tot})"

            y_tot = stats["yellow_h"] + stats["yellow_a"]
            y_final = y_tot + (y_tot / max(played, 1)) * remain
            if y_final >= 4.5:
                r["cards"] = f"Over 4.5 (live {y_tot})"
            elif y_final >= 3.5:
                r["cards"] = f"Over 3.5 (live {y_tot})"
            else:
                r["cards"] = f"Under 3.5 (live {y_tot})"
        else:
            # pas de stats détaillées : heuristique temps
            if el < 30:
                r["corners"] = "Over 9.5"
                r["cards"] = "Over 3.5"
            elif el < 60:
                r["corners"] = "Over 8.5"
                r["cards"] = "Over 3.5"
            else:
                r["corners"] = "Under 9.5"
                r["cards"] = "Under 4.5"

        # O/U / BTTS sur score FINAL prédit
        tot_pred = pred_h + pred_a
        r["ou15"] = "Over 1.5" if tot_pred >= 2 else "Under 1.5"
        r["ou25"] = "Over 2.5" if tot_pred >= 3 else "Under 2.5"
        r["ou35"] = "Over 3.5" if tot_pred >= 4 else "Under 3.5"
        if cur_h > 0 and cur_a > 0:
            r["btts"] = "Oui (déjà)"
        elif pred_h > 0 and pred_a > 0:
            r["btts"] = "Oui"
        else:
            r["btts"] = "Non"

        if abs(pred_h - pred_a) >= 2 or (el >= 70 and tot_pred == cur_h + cur_a):
            r["conf"] = "fort potentiel"
        elif abs(hp - ap) <= 8 and abs(pred_h - pred_a) <= 1:
            r["conf"] = "match serré"
        else:
            r["conf"] = "potentiel moyen"

    else:
        # ---------- PRÉ-MATCH ----------
        r["xg"] = f"{eg_h:.2f} - {eg_a:.2f}"
        sh, sa = to_goals(eg_h), to_goals(eg_a)
        if sh == 0 and sa == 0 and total_eg >= 2.0:
            sh, sa = (1, 0) if hp >= ap else (0, 1)
        r["final"] = f"{sh}-{sa}"
        if eg_h - sh >= 0.45:
            r["final_alt"] = f"{sh + 1}-{sa}"
        elif eg_a - sa >= 0.45:
            r["final_alt"] = f"{sh}-{sa + 1}"

        ht_h = 1 if eg_h * 0.45 >= 0.72 else 0
        ht_a = 1 if eg_a * 0.45 >= 0.72 else 0
        if total_eg < 1.75:
            ht_h = ht_a = 0
        r["ht"] = f"{ht_h}-{ht_a}"

        if total_eg >= 3.3:
            r["ou15"], r["ou25"], r["ou35"] = "Over 1.5", "Over 2.5", "Over 3.5"
        elif total_eg >= 2.65:
            r["ou15"], r["ou25"], r["ou35"] = "Over 1.5", "Over 2.5", "Under 3.5"
        elif total_eg >= 2.05:
            r["ou15"], r["ou25"], r["ou35"] = "Over 1.5", "Under 2.5", "Under 3.5"
        else:
            r["ou15"], r["ou25"], r["ou35"] = "Under 1.5", "Under 2.5", "Under 3.5"

        r["btts"] = "Oui" if (eg_h >= 0.95 and eg_a >= 0.95) or (total_eg >= 2.55 and abs(hp - ap) < 22) else "Non"

        attack_sum = att_h + att_a
        if attack_sum >= 130 or total_eg >= 3.2:
            r["corners"] = "Over 11.5"
        elif attack_sum >= 115 or total_eg >= 2.7:
            r["corners"] = "Over 10.5"
        elif attack_sum >= 100 or total_eg >= 2.3:
            r["corners"] = "Over 9.5"
        elif attack_sum >= 85:
            r["corners"] = "Over 8.5"
        else:
            r["corners"] = "Under 8.5"

        closeness = 100 - abs(hp - ap)
        if closeness >= 85 or (dp >= 30 and total_eg < 2.3):
            r["cards"] = "Over 4.5"
        elif closeness >= 70:
            r["cards"] = "Over 3.5"
        elif max(hp, ap) >= 65:
            r["cards"] = "Under 3.5"
        else:
            r["cards"] = "Over 3.5"

        if max(hp, ap) >= 58 and abs(hp - ap) >= 18:
            r["conf"] = "fort potentiel"
        elif abs(hp - ap) <= 7:
            r["conf"] = "match serré"
        else:
            r["conf"] = "potentiel moyen"

    # Conseil IA (sans cotes bookmakers)
    adv = []
    if r["conf"] == "fort potentiel":
        adv.append(f"Score final **{r['final']}** prioritaire")
    else:
        adv.append(f"Score final **{r['final']}**")
    if r["ht"] and "jouée" not in str(r["ht"]):
        adv.append(f"Mi-temps **{r['ht']}**")
    if r["ou25"].startswith("Over"):
        adv.append(r["ou25"])
    elif r["ou25"].startswith("Under"):
        adv.append(r["ou25"])
    if r["btts"] in ("Oui", "Oui (déjà)"):
        adv.append("BTTS Oui")
    adv.append(f"Corners {r['corners']}")
    adv.append(f"Cartons {r['cards']}")
    r["advice"] = " • ".join(adv)
    return r


def analyze(fixture):
    fid = fixture["fixture"]["id"]
    home = fixture["teams"]["home"]
    away = fixture["teams"]["away"]
    league = fixture["league"]["name"]
    status = fixture["fixture"]["status"]["short"]
    date = fixture["fixture"]["date"][:16].replace("T", " ")
    elapsed = fixture["fixture"]["status"].get("elapsed")
    gh = fixture.get("goals", {}).get("home")
    ga = fixture.get("goals", {}).get("away")

    pred = get_predictions(fid)
    h2h = get_h2h(home["id"], away["id"])
    pairs = h2h_pairs(h2h, home["id"])

    is_live = status in ("1H", "2H", "HT", "ET", "P", "LIVE", "INT", "BT")
    live_ctx = None
    stats_data = None

    if is_live:
        stats_data = extract_live_stats(get_statistics(fid))
        live_ctx = {
            "goals": (gh if gh is not None else 0, ga if ga is not None else 0),
            "elapsed": elapsed or 0,
            "status": status,
            "stats": stats_data,
        }

    m = build_prediction(pred, h2h_pairs_list=pairs, live=live_ctx)

    lines = [
        "🤖 **ANALYSE IA** (sans cotes bookmakers)",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🏆 {league}",
        f"📅 {date}",
        f"⚔️ **{home['name']}** vs **{away['name']}**",
        f"Statut : `{status}`",
        "",
    ]

    # ===== SCORE ACTUEL (séparé) =====
    if is_live:
        lines.append("📍 **SCORE ACTUEL** (réel — pas une prédiction)")
        lines.append(f"• **{home['name']} {gh if gh is not None else 0} - {ga if ga is not None else 0} {away['name']}**")
        lines.append(f"• Minute : **{elapsed or '?'}'** | État : `{status}`")
        lines.append("")
        if stats_data and stats_data.get("available"):
            lines.append("📊 **Stats en direct**")
            lines.append(
                f"• Corners : {stats_data['corners_h']} - {stats_data['corners_a']}"
            )
            lines.append(
                f"• Cartons jaunes : {stats_data['yellow_h']} - {stats_data['yellow_a']}"
            )
            if stats_data["red_h"] or stats_data["red_a"]:
                lines.append(f"• Rouges : {stats_data['red_h']} - {stats_data['red_a']}")
            lines.append(
                f"• Tirs (cadrés) : {stats_data['shots_h']} ({stats_data['shots_on_h']}) - {stats_data['shots_a']} ({stats_data['shots_on_a']})"
            )
            lines.append(
                f"• Possession : {stats_data['possession_h']}% - {stats_data['possession_a']}%"
            )
            if stats_data["dangerous_h"] or stats_data["dangerous_a"]:
                lines.append(
                    f"• Att. dangereuses : {stats_data['dangerous_h']} - {stats_data['dangerous_a']}"
                )
            lines.append("")
        else:
            lines.append("_Stats détaillées non dispo pour ce match (plan API)._")
            lines.append("")

    # ===== PRÉDICTIONS (séparées du score actuel) =====
    lines.append("🎯 **PRÉDICTIONS IA** (projection)")
    lines.append(f"• **Score mi-temps** : **{m['ht']}**")
    lines.append(f"• **Score final** : **{m['final']}**")
    if m.get("final_alt"):
        lines.append(f"• Alternative final : {m['final_alt']}")
    lines.append(f"• xG / reste estimé : {m['xg']}")
    lines.append(f"• Indice : **{m['conf']}**")
    if m["winner"] and m["winner"] != "N/A" and not is_live:
        lines.append(f"• Vainqueur probable : **{m['winner']}**")
    if pred and not is_live:
        pct = safe(pred, "predictions", "percent", default={}) or {}
        lines.append(
            f"• Prob. modèle : 🏠 {pct.get('home', '?')} | ⚖️ {pct.get('draw', '?')} | ✈️ {pct.get('away', '?')}"
        )
    lines.append("")

    lines.append("📦 **Corners & cartons**")
    lines.append(f"• **Corners** : **{m['corners']}**")
    lines.append(f"• **Cartons jaunes** : **{m['cards']}**")
    lines.append("")

    lines.append("📈 **Autres marchés**")
    lines.append(f"• BTTS : **{m['btts']}**")
    lines.append(f"• O/U 1.5 : {m['ou15']}")
    lines.append(f"• O/U 2.5 : **{m['ou25']}**")
    lines.append(f"• O/U 3.5 : {m['ou35']}")
    lines.append("")

    lines.append("💡 **Conseil de paris IA**")
    lines.append(f"_{m['advice']}_")
    lines.append("")

    if pred:
        comp = safe(pred, "comparison", default={}) or {}
        if comp:
            lines.append("⚖️ **Forces (pré-match)**")
            for key, label in [("att", "Attaque"), ("def", "Défense"), ("form", "Forme"), ("h2h", "H2H"), ("goals", "Buts")]:
                val = comp.get(key) or {}
                if val:
                    lines.append(f"• {label} : 🏠 {val.get('home', '?')} vs ✈️ {val.get('away', '?')}")
            lines.append("")

    if h2h:
        lines.append("🔄 **H2H (matchs terminés)**")
        for match in h2h[:5]:
            try:
                hn = match["teams"]["home"]["name"]
                an = match["teams"]["away"]["name"]
                sc = f"{match['goals']['home']}-{match['goals']['away']}"
                dt = match["fixture"]["date"][:10]
                lines.append(f"• {dt} : {hn} {sc} {an}")
            except Exception:
                pass
        lines.append("")

    lines += [
        "━━━━━━━━━━━━━━━━━━━━",
        "_Score actuel ≠ prédiction. Live = stats + rythme + H2H._",
        "_Pas de cotes bookmakers. Les paris comportent des risques._",
    ]
    return "\n".join(lines)


def format_match_line(f, live=False):
    home = f["teams"]["home"]["name"]
    away = f["teams"]["away"]["name"]
    status = f["fixture"]["status"]["short"]
    league = f["league"]["name"]
    t = f["fixture"]["date"][11:16]
    badge = "⭐ " if is_priority(f) else ""
    if live:
        elapsed = f["fixture"]["status"].get("elapsed") or "?"
        gh, ga = f["goals"].get("home"), f["goals"].get("away")
        score = f"{gh}-{ga}" if gh is not None else "?-?"
        return f"{badge}🔴 *{home}* {score} *{away}*\n🏟 {league} | {elapsed}' | `{status}`"
    return f"{badge}⚽ *{home}* vs *{away}*\n🏟 {league} | 🕐 {t} | `{status}`"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "🤖 **Bot Prédiction Football**\n\n"
        "• /matchs → À venir (championnats prioritaires)\n"
        "• /live → En cours uniquement\n"
        "• /ucl → Ligue des Champions\n"
        "• /alertes → Spots Over 2.5 / 3.5\n"
        "• /status → État API\n\n"
        "**Analyse :** mi-temps • final • corners • cartons • conseil IA\n"
        "Live = stats directes + H2H (score actuel séparé des prédictions)\n\n"
        "🔗 https://t.me/footballstats22bot"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = api_get("status")
    msg = "✅ API OK" if data is not None else "❌ API inaccessible"
    await update.message.reply_text(f"{msg}\nCache: {len(_cache)} entrées")


async def matchs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ Matchs à venir...")
    fixtures = sort_priority(only_upcoming(get_today()))[:MAX_MATCHES]
    if not fixtures:
        await update.message.reply_text("Aucun match à venir aujourd'hui.")
        return
    n = sum(1 for f in fixtures if is_priority(f))
    await update.message.reply_text(f"📋 **{len(fixtures)} à venir** ({n} prioritaires)")
    for f in fixtures:
        try:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Analyser", callback_data=f"a:{f['fixture']['id']}")]])
            await update.message.reply_text(format_match_line(f), reply_markup=kb, parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.warning(f"skip: {e}")


async def live_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ Matchs en direct...")
    fixtures = sort_priority(only_live(get_live()))[:MAX_MATCHES]
    if not fixtures:
        await update.message.reply_text("Aucun match en direct.")
        return
    await update.message.reply_text(f"🔴 **{len(fixtures)} en cours**")
    for f in fixtures:
        try:
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Analyser", callback_data=f"a:{f['fixture']['id']}")]])
            await update.message.reply_text(format_match_line(f, live=True), reply_markup=kb, parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.warning(f"live skip: {e}")


async def ucl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ Ligue des Champions...")
    fixtures, seen = [], set()
    for f in get_live() + get_today():
        lid = f.get("league", {}).get("id")
        name = (f.get("league", {}).get("name") or "").lower()
        if lid == 2 or ("champions league" in name and "youth" not in name and "afc" not in name):
            fid = f["fixture"]["id"]
            if fid not in seen:
                seen.add(fid)
                fixtures.append(f)
    if not fixtures:
        await update.message.reply_text("Aucun match UCL aujourd'hui.")
        return
    await update.message.reply_text(f"⭐ **UCL** — {len(fixtures)}")
    for f in fixtures:
        try:
            live = f["fixture"]["status"]["short"] in ("1H", "2H", "HT", "ET", "P", "LIVE")
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Analyser", callback_data=f"a:{f['fixture']['id']}")]])
            await update.message.reply_text(format_match_line(f, live=live), reply_markup=kb, parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.warning(f"ucl skip: {e}")


async def alertes(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ Spots Over...")
    spots_25, spots_35 = [], []
    for f in sort_priority(only_upcoming(get_today()))[:8]:
        try:
            pred = get_predictions(f["fixture"]["id"])
            h2h = get_h2h(f["teams"]["home"]["id"], f["teams"]["away"]["id"])
            m = build_prediction(pred, h2h_pairs_list=h2h_pairs(h2h, f["teams"]["home"]["id"]))
            line = (
                f"• {f['fixture']['date'][11:16]} | {f['teams']['home']['name']} vs {f['teams']['away']['name']}\n"
                f"  Final **{m['final']}** | HT **{m['ht']}** | {m['ou25']} | {m['conf']}"
            )
            if m["ou25"] == "Over 2.5":
                spots_25.append(line)
            if m["ou35"] == "Over 3.5":
                spots_35.append(line)
        except Exception as e:
            logger.warning(f"alerte: {e}")
    parts = ["🚨 **Alertes**\n"]
    if spots_35:
        parts.append("🔥 **Over 3.5**")
        parts.extend(spots_35[:5])
        parts.append("")
    if spots_25:
        parts.append("✅ **Over 2.5**")
        parts.extend(spots_25[:6])
    if not spots_25 and not spots_35:
        parts.append("Aucun spot fort détecté.")
    await update.message.reply_text("\n".join(parts), parse_mode=ParseMode.MARKDOWN)


async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        await query.answer()
    except Exception:
        pass
    data = query.data or ""
    if not data.startswith("a:"):
        return
    try:
        fid = int(data.split(":")[1])
    except Exception:
        return
    try:
        await query.edit_message_text("🤖 Analyse IA...\n_(stats live + H2H si match en cours)_")
    except Exception:
        pass
    try:
        fixture = get_fixture(fid)
        if not fixture:
            await query.edit_message_text("❌ Match introuvable.")
            return
        report = analyze(fixture)
        if len(report) > 4000:
            report = report[:3900] + "\n\n...(tronqué)"
        try:
            await query.edit_message_text(report, parse_mode=ParseMode.MARKDOWN)
        except Exception:
            await query.edit_message_text(
                report.replace("**", "").replace("*", "").replace("_", "").replace("`", "")
            )
    except Exception as e:
        logger.exception("analyze")
        try:
            await query.edit_message_text(f"⚠️ Erreur. Réessaie.\n({str(e)[:120]})")
        except Exception:
            pass


async def error_handler(update, context):
    logger.error("Error:", exc_info=context.error)


def main():
    app = Application.builder().token(TELEGRAM_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("matchs", matchs))
    app.add_handler(CommandHandler("live", live_cmd))
    app.add_handler(CommandHandler("ucl", ucl))
    app.add_handler(CommandHandler("alertes", alertes))
    app.add_handler(CallbackQueryHandler(button))
    app.add_error_handler(error_handler)
    print("🤖 Bot démarré")
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
