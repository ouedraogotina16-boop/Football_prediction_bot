"""
Bot Telegram Prédiction Football
Score exact final + mi-temps (stats + H2H + forces)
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
    c = cache_get(f"fix:{fid}", 120)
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


def get_h2h(t1, t2):
    key = f"h2h:{min(t1, t2)}-{max(t1, t2)}"
    c = cache_get(key, 43200)
    if c is not None:
        return c[:5]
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
    return cleaned[:5]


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
    return [f for f in fixtures if f.get("fixture", {}).get("status", {}).get("short") in {"1H", "2H", "HT", "ET", "P", "BT", "LIVE", "INT"}]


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


def h2h_goal_pairs(h2h, home_id):
    """Retourne liste (buts_équipe_actuelle_home, buts_adversaire) orientée."""
    pairs = []
    for m in h2h or []:
        try:
            gh = m["goals"]["home"]
            ga = m["goals"]["away"]
            hid = m["teams"]["home"]["id"]
            if hid == home_id:
                pairs.append((gh, ga))
            else:
                pairs.append((ga, gh))
        except Exception:
            continue
    return pairs


def estimate_markets(pred, h2h_pairs=None, live_goals=None, elapsed=None, status=None):
    r = {
        "ht": "0-0",
        "score": "1-0",
        "score_alt": None,
        "corners": "Over 8.5",
        "cards": "Over 3.5",
        "btts": "Non",
        "ou15": "Over 1.5",
        "ou25": "Under 2.5",
        "ou35": "Under 3.5",
        "winner": "N/A",
        "conf": "potentiel moyen",
        "xg": "1.1 - 1.1",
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
        if eg_h_api is not None and (eg_h_api < 0 or eg_h_api > 5):
            eg_h_api = None
        if eg_a_api is not None and (eg_a_api < 0 or eg_a_api > 5):
            eg_a_api = None

        if eg_h_api is not None and eg_a_api is not None:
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

    # xG maison via attaque vs défense adverse
    eg_h = max(0.25, (att_h / 50.0) * ((100 - def_a) / 100.0) * 1.35 + (hp - ap) * 0.012)
    eg_a = max(0.25, (att_a / 50.0) * ((100 - def_h) / 100.0) * 1.25 + (ap - hp) * 0.012)
    # forme
    eg_h *= 0.92 + (form_h / 500.0)
    eg_a *= 0.92 + (form_a / 500.0)

    # mélange H2H
    if h2h_pairs:
        avg_h = sum(p[0] for p in h2h_pairs) / len(h2h_pairs)
        avg_a = sum(p[1] for p in h2h_pairs) / len(h2h_pairs)
        eg_h = eg_h * 0.65 + avg_h * 0.35
        eg_a = eg_a * 0.65 + avg_a * 0.35

    # caler sur total attendu
    s = eg_h + eg_a
    if s > 0.2:
        scale = total_eg / s
        eg_h *= scale
        eg_a *= scale

    r["xg"] = f"{eg_h:.2f} - {eg_a:.2f}"

    def to_goals(x):
        base = int(x)
        frac = x - base
        if frac >= 0.62:
            return base + 1
        return base

    sh, sa = to_goals(eg_h), to_goals(eg_a)
    if sh == 0 and sa == 0 and total_eg >= 2.0:
        if hp >= ap:
            sh = 1
        else:
            sa = 1
    r["score"] = f"{sh}-{sa}"

    # alternative proche
    if eg_h - sh >= 0.45:
        r["score_alt"] = f"{sh + 1}-{sa}"
    elif eg_a - sa >= 0.45:
        r["score_alt"] = f"{sh}-{sa + 1}"
    elif abs(eg_h - eg_a) < 0.35 and sh != sa:
        r["score_alt"] = f"{max(sh, sa)}-{max(sh, sa)}"

    # Mi-temps (\~42% des buts)
    ht_h = 1 if eg_h * 0.45 >= 0.72 else 0
    ht_a = 1 if eg_a * 0.45 >= 0.72 else 0
    if eg_h >= 1.85:
        ht_h = max(ht_h, 1)
    if eg_a >= 1.85:
        ht_a = max(ht_a, 1)
    if total_eg < 1.75:
        ht_h = ht_a = 0
    r["ht"] = f"{ht_h}-{ht_a}"

    # O/U + BTTS
    if total_eg >= 3.3:
        r["ou15"], r["ou25"], r["ou35"] = "Over 1.5", "Over 2.5", "Over 3.5"
    elif total_eg >= 2.65:
        r["ou15"], r["ou25"], r["ou35"] = "Over 1.5", "Over 2.5", "Under 3.5"
    elif total_eg >= 2.05:
        r["ou15"], r["ou25"], r["ou35"] = "Over 1.5", "Under 2.5", "Under 3.5"
    else:
        r["ou15"], r["ou25"], r["ou35"] = "Under 1.5", "Under 2.5", "Under 3.5"

    if eg_h >= 0.95 and eg_a >= 0.95:
        r["btts"] = "Oui"
    elif total_eg >= 2.55 and abs(hp - ap) < 22:
        r["btts"] = "Oui"
    else:
        r["btts"] = "Non"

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

    # Live
    if live_goals is not None:
        gh, ga = live_goals
        if gh is not None and ga is not None:
            total = gh + ga
            st = status or ""
            el = elapsed or 0
            if st == "HT":
                r["ht"] = f"{gh}-{ga}"
            if st in ("1H", "HT") or el <= 50:
                if total >= 3:
                    r["ou15"] = r["ou25"] = r["ou35"] = f"Over (déjà {total} buts)"
                elif total >= 2:
                    r["ou15"] = f"Over 1.5 (déjà {total})"
                    r["ou25"] = "Over 2.5 probable"
                if el >= 35 and ga == 0 and gh >= 1:
                    r["ht"] = f"{gh}-0"
                elif el >= 35 and gh == 0 and ga >= 1:
                    r["ht"] = f"0-{ga}"
            if st in ("2H", "ET") or el > 50:
                if total >= 3:
                    r["ou25"] = f"Over 2.5 (déjà {total})"
                if total >= 4:
                    r["ou35"] = f"Over 3.5 (déjà {total})"
                if total == 0 and el >= 70:
                    r["ou15"] = r["ou25"] = "Under (0-0 tardif)"
                    r["btts"] = "Non"
                if gh > 0 and ga > 0:
                    r["btts"] = "Oui (déjà)"
            r["score"] = f"{gh}-{ga} (en cours)"
            r["score_alt"] = None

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
    pairs = h2h_goal_pairs(h2h, home["id"])

    live_goals = None
    if status in ("1H", "2H", "HT", "ET", "P", "LIVE") and gh is not None:
        live_goals = (gh, ga)

    m = estimate_markets(pred, h2h_pairs=pairs, live_goals=live_goals, elapsed=elapsed, status=status)

    lines = [
        "🤖 **ANALYSE IA**",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🏆 {league}",
        f"📅 {date}",
        f"⚔️ **{home['name']}** vs **{away['name']}**",
        f"Statut : `{status}`",
        "",
    ]
    if live_goals is not None:
        lines += [f"🔴 **EN DIRECT** {elapsed or '?'}' → **{gh} - {ga}**", ""]

    lines.append("📊 **Prédiction score (IA)**")
    if m["winner"] and m["winner"] != "N/A":
        lines.append(f"• Vainqueur probable : **{m['winner']}**")
    if pred:
        pct = safe(pred, "predictions", "percent", default={}) or {}
        lines.append(
            f"• Probabilités : 🏠 {pct.get('home', '?')} | ⚖️ {pct.get('draw', '?')} | ✈️ {pct.get('away', '?')}"
        )
    lines.append(f"• **Score exact final** : **{m['score']}**")
    if m.get("score_alt"):
        lines.append(f"• Alternative : {m['score_alt']}")
    lines.append(f"• **Score mi-temps** : **{m['ht']}**")
    lines.append(f"• xG estimés : {m['xg']}")
    lines.append(f"• Indice : **{m['conf']}**")
    lines.append("")

    if pred:
        comp = safe(pred, "comparison", default={}) or {}
        if comp:
            lines.append("⚖️ **Forces comparées**")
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
        "🎯 **Marchés**",
        f"• **Mi-temps** : **{m['ht']}**",
        f"• **BTTS** : **{m['btts']}**",
        f"• **O/U 1.5** : {m['ou15']}",
        f"• **O/U 2.5** : **{m['ou25']}**",
        f"• **O/U 3.5** : {m['ou35']}",
        f"• **Corners** : {m['corners']}",
        f"• **Cartons** : {m['cards']}",
        "",
        "━━━━━━━━━━━━━━━━━━━━",
        "_Score IA = attaque/défense + forme + H2H + probabilités_",
        "_Les paris comportent des risques._",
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
        "🤖 **Bot de Prédiction Football**\n\n"
        "• /matchs → À venir (championnats prioritaires)\n"
        "• /live → En cours uniquement\n"
        "• /ucl → Ligue des Champions\n"
        "• /alertes → Spots Over 2.5 / 3.5\n"
        "• /status → État API\n\n"
        "Analyse : **score exact** + **mi-temps** + marchés\n"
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
    await update.message.reply_text("⏳ Spots Over 2.5 / 3.5...")
    spots_25, spots_35 = [], []
    for f in sort_priority(only_upcoming(get_today()))[:8]:
        try:
            pred = get_predictions(f["fixture"]["id"])
            h2h = get_h2h(f["teams"]["home"]["id"], f["teams"]["away"]["id"])
            pairs = h2h_goal_pairs(h2h, f["teams"]["home"]["id"])
            m = estimate_markets(pred, h2h_pairs=pairs)
            line = (
                f"• {f['fixture']['date'][11:16]} | {f['teams']['home']['name']} vs {f['teams']['away']['name']}\n"
                f"  {f['league']['name']}\n"
                f"  Score **{m['score']}** | HT **{m['ht']}** | {m['ou25']} | {m['conf']}"
            )
            if m["ou25"] == "Over 2.5":
                spots_25.append(line)
            if m["ou35"] == "Over 3.5":
                spots_35.append(line)
        except Exception as e:
            logger.warning(f"alerte: {e}")
    parts = ["🚨 **Alertes du jour**\n"]
    if spots_35:
        parts.append("🔥 **Over 3.5**")
        parts.extend(spots_35[:5])
        parts.append("")
    if spots_25:
        parts.append("✅ **Over 2.5**")
        parts.extend(spots_25[:6])
        parts.append("")
    if not spots_25 and not spots_35:
        parts.append("Aucun spot Over fort sur les matchs prioritaires.")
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
        await query.edit_message_text("🤖 Analyse IA (score + mi-temps)...")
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
            await query.edit_message_text(f"⚠️ Erreur. Réessaie.\n({str(e)[:100]})")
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
