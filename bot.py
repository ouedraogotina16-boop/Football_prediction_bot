"""
Bot Telegram Prédiction Football - Prédictions dynamiques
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
    c = cache_get("live", 45)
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
    c = cache_get(f"fix:{fid}", 180)
    if c is not None:
        return c
    data = api_get("fixtures", {"id": fid})
    result = data[0] if data else None
    if result:
        cache_set(f"fix:{fid}", result)
    return result

def get_predictions(fid):
    c = cache_get(f"pred:{fid}", 1200)
    if c is not None:
        return c
    data = api_get("predictions", {"fixture": fid})
    result = data[0] if data else None
    if result:
        cache_set(f"pred:{fid}", result)
    return result

def get_h2h(t1, t2):
    key = f"h2h:{min(t1,t2)}-{max(t1,t2)}"
    c = cache_get(key, 43200)
    if c is not None:
        return c[:5]
    data = api_get("fixtures/headtohead", {"h2h": f"{t1}-{t2}"}) or []
    cache_set(key, data)
    return data[:5]

PRIORITY_IDS = {2, 3, 39, 140, 135, 78, 61, 94, 88, 848}

def is_priority(f):
    lid = f.get("league", {}).get("id")
    if lid in PRIORITY_IDS:
        return True
    name = (f.get("league", {}).get("name") or "").lower()
    return any(x in name for x in ["champions league", "premier league", "la liga", "serie a", "bundesliga", "ligue 1"])

def sort_fixtures(fixtures):
    live_st = {"1H", "2H", "HT", "ET", "P", "LIVE"}
    live, prio, other = [], [], []
    for f in fixtures:
        st = f.get("fixture", {}).get("status", {}).get("short", "")
        if st in live_st:
            live.append(f)
        elif is_priority(f):
            prio.append(f)
        else:
            other.append(f)
    prio.sort(key=lambda x: x.get("fixture", {}).get("date", ""))
    return live + prio + other

def safe(d, *keys, default=None):
    for k in keys:
        if isinstance(d, dict):
            d = d.get(k, default)
        else:
            return default
    return d

def estimate_markets(pred):
    """Prédictions dynamiques selon stats du match"""
    r = {
        "ht": "0-0",
        "corners": "Over 8.5",
        "cards": "Over 3.5",
        "btts": "Non",
        "ou15": "Over 1.5",
        "ou25": "Over 2.5",
        "ou35": "Under 3.5",
    }
    if not pred:
        return r

    pct = safe(pred, "predictions", "percent", default={}) or {}
    try:
        hp = int(re.sub(r"[^\d]", "", str(pct.get("home", "40"))) or 40)
        ap = int(re.sub(r"[^\d]", "", str(pct.get("away", "30"))) or 30)
        dp = int(re.sub(r"[^\d]", "", str(pct.get("draw", "30"))) or 30)
    except Exception:
        hp, ap, dp = 40, 30, 30

    gh_raw = str(safe(pred, "predictions", "goals", "home", default="") or "")
    ga_raw = str(safe(pred, "predictions", "goals", "away", default="") or "")
    uo = str(safe(pred, "predictions", "under_over", default="") or "")

    def parse_goals(s):
        s = s.replace(",", ".")
        m = re.search(r"(\d+\.?\d*)", s)
        return float(m.group(1)) if m else None

    eg_h = parse_goals(gh_raw)
    eg_a = parse_goals(ga_raw)
    if eg_h is not None and eg_h > 5:
        eg_h = None
    if eg_a is not None and eg_a > 5:
        eg_a = None

    total_eg = None
    if eg_h is not None and eg_a is not None:
        total_eg = abs(eg_h) + abs(eg_a)
    elif "Over" in uo:
        m = re.search(r"([\d.]+)", uo)
        if m:
            total_eg = float(m.group(1)) + 0.3
    elif "Under" in uo:
        m = re.search(r"([\d.]+)", uo)
        if m:
            total_eg = max(0.5, float(m.group(1)) - 0.3)

    if total_eg is None:
        total_eg = 2.2 + (max(hp, ap) - 40) * 0.02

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

    # Mi-temps
    if total_eg < 1.8:
        r["ht"] = "0-0"
    elif hp >= 58 and total_eg >= 2.3:
        r["ht"] = "1-0"
    elif ap >= 58 and total_eg >= 2.3:
        r["ht"] = "0-1"
    elif abs(hp - ap) <= 6 and total_eg >= 2.5:
        r["ht"] = "1-1"
    elif abs(hp - ap) <= 8:
        r["ht"] = "0-0"
    elif hp > ap:
        r["ht"] = "1-0"
    else:
        r["ht"] = "0-1"

    # Over/Under buts
    if total_eg >= 3.4:
        r["ou15"], r["ou25"], r["ou35"] = "Over 1.5", "Over 2.5", "Over 3.5"
    elif total_eg >= 2.7:
        r["ou15"], r["ou25"], r["ou35"] = "Over 1.5", "Over 2.5", "Under 3.5"
    elif total_eg >= 2.1:
        r["ou15"], r["ou25"], r["ou35"] = "Over 1.5", "Under 2.5", "Under 3.5"
    else:
        r["ou15"], r["ou25"], r["ou35"] = "Under 1.5", "Under 2.5", "Under 3.5"

    if "Over" in uo and "2.5" in uo:
        r["ou25"] = "Over 2.5"
    if "Under" in uo and "2.5" in uo:
        r["ou25"] = "Under 2.5"
    if "Over" in uo and "3.5" in uo:
        r["ou35"] = "Over 3.5"

    # BTTS
    if eg_h is not None and eg_a is not None and abs(eg_h) >= 0.9 and abs(eg_a) >= 0.9:
        r["btts"] = "Oui"
    elif total_eg >= 2.6 and abs(hp - ap) < 20:
        r["btts"] = "Oui"
    elif min(att_h, att_a) >= 55 and max(def_h, def_a) <= 50:
        r["btts"] = "Oui"
    else:
        r["btts"] = "Non"

    # Corners (selon attaque + buts attendus)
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

    # Cartons (match serré = plus de fautes)
    closeness = 100 - abs(hp - ap)
    if closeness >= 85 or (dp >= 30 and total_eg < 2.4):
        r["cards"] = "Over 4.5"
    elif closeness >= 70:
        r["cards"] = "Over 3.5"
    elif max(hp, ap) >= 65:
        r["cards"] = "Under 3.5"
    else:
        r["cards"] = "Over 3.5"

    return r

def analyze(fixture):
    fid = fixture["fixture"]["id"]
    home = fixture["teams"]["home"]
    away = fixture["teams"]["away"]
    league = fixture["league"]["name"]
    status = fixture["fixture"]["status"]["short"]
    date = fixture["fixture"]["date"][:16].replace("T", " ")
    pred = get_predictions(fid)
    h2h = get_h2h(home["id"], away["id"])
    m = estimate_markets(pred)
    lines = [
        "🤖 **ANALYSE IA**",
        "━━━━━━━━━━━━━━━━━━━━",
        f"🏆 {league}",
        f"📅 {date}",
        f"⚔️  **{home['name']}** vs **{away['name']}**",
        f"Statut : `{status}`",
        "",
    ]
    if status in ("1H", "2H", "HT", "ET", "P"):
        gh, ga = fixture["goals"].get("home"), fixture["goals"].get("away")
        elapsed = fixture["fixture"]["status"].get("elapsed") or "?"
        if gh is not None and ga is not None:
            lines += [f"🔴 **EN DIRECT** {elapsed}' → **{gh} - {ga}**", ""]
    if pred:
        winner = safe(pred, "predictions", "winner", "name", default="N/A")
        advice = safe(pred, "predictions", "advice", default="") or ""
        pct = safe(pred, "predictions", "percent", default={}) or {}
        gh = safe(pred, "predictions", "goals", "home", default="?")
        ga = safe(pred, "predictions", "goals", "away", default="?")
        uo = safe(pred, "predictions", "under_over", default="") or ""
        lines += [
            "📊 **Prédiction principale**",
            f"• Vainqueur : **{winner}**",
            f"• Probabilités : 🏠 {pct.get('home','?')} | ⚖️ {pct.get('draw','?')} | ✈️ {pct.get('away','?')}",
            f"• Score attendu : **{gh} - {ga}**",
        ]
        if uo:
            lines.append(f"• Over/Under officiel : {uo}")
        if advice:
            lines.append(f"• Conseil : _{advice}_")
        lines.append("")
        comp = safe(pred, "comparison", default={}) or {}
        if comp:
            lines.append("⚖️ **Comparaison des forces**")
            for key, label in [("att", "Attaque"), ("def", "Défense"), ("form", "Forme"), ("h2h", "H2H"), ("goals", "Buts")]:
                val = comp.get(key) or {}
                if val:
                    lines.append(f"• {label} : 🏠 {val.get('home','?')} vs ✈️ {val.get('away','?')}")
            lines.append("")
    else:
        lines += ["⚠️ Prédiction non disponible.", ""]
    if h2h:
        lines.append("🔄 **Confrontations directes**")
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
        "🎯 **Marchés (IA dynamique)**",
        f"• **Mi-temps** : {m['ht']}",
        f"• **BTTS** : **{m['btts']}**",
        f"• **Over/Under 1.5** : {m['ou15']}",
        f"• **Over/Under 2.5** : **{m['ou25']}**",
        f"• **Over/Under 3.5** : {m['ou35']}",
        f"• **Corners** : {m['corners']}",
        f"• **Cartons jaunes** : {m['cards']}",
        "",
        "━━━━━━━━━━━━━━━━━━━━",
        "_Analyse IA + API-Football • Cache activé_",
        "_Les paris comportent des risques._",
    ]
    return "\n".join(lines)

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (
        "🤖 **Bot de Prédiction Football**\n\n"
        "• /matchs → Matchs du jour (UCL en premier)\n"
        "• /ucl → Ligue des Champions\n"
        "• /live → Matchs en cours\n"
        "• /status → État API\n\n"
        "Clique **🔍 Analyser** pour l'analyse IA.\n\n"
        "🔗 https://t.me/footballstats22bot"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    data = api_get("status")
    ok = data is not None
    msg = "✅ API OK" if ok else "❌ API inaccessible"
    await update.message.reply_text(f"{msg}\nCache: {len(_cache)} entrées")

async def matchs(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ Chargement...")
    live, today = get_live(), get_today()
    seen, fixtures = set(), []
    for f in live + today:
        fid = f["fixture"]["id"]
        if fid not in seen:
            seen.add(fid)
            fixtures.append(f)
    if not fixtures:
        await update.message.reply_text("Aucun match trouvé.")
        return
    fixtures = sort_fixtures(fixtures)[:MAX_MATCHES]
    await update.message.reply_text(f"📋 {len(fixtures)} matchs (UCL + tops ligues prioritaires)")
    for f in fixtures:
        try:
            home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
            status = f["fixture"]["status"]["short"]
            league = f["league"]["name"]
            t = f["fixture"]["date"][11:16]
            score = ""
            if status in ("1H", "2H", "HT", "ET", "P", "FT", "AET", "PEN"):
                gh, ga = f["goals"].get("home"), f["goals"].get("away")
                if gh is not None and ga is not None:
                    score = f" {gh}-{ga}"
            badge = "⭐ " if is_priority(f) else ""
            text = f"{badge}⚽ *{home}* vs *{away}*{score}\n🏟 {league} | 🕐 {t} | `{status}`"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Analyser", callback_data=f"a:{f['fixture']['id']}")]])
            await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.warning(f"skip: {e}")

async def live_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ Matchs en direct...")
    fixtures = sort_fixtures(get_live())[:MAX_MATCHES]
    if not fixtures:
        await update.message.reply_text("Aucun match en direct.")
        return
    for f in fixtures:
        try:
            home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
            status = f["fixture"]["status"]["short"]
            elapsed = f["fixture"]["status"].get("elapsed") or "?"
            league = f["league"]["name"]
            gh, ga = f["goals"].get("home"), f["goals"].get("away")
            score = f"{gh}-{ga}" if gh is not None and ga is not None else "?-?"
            badge = "⭐ " if is_priority(f) else ""
            text = f"{badge}🔴 *{home}* {score} *{away}*\n🏟 {league} | {elapsed}' | `{status}`"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Analyser", callback_data=f"a:{f['fixture']['id']}")]])
            await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.warning(f"live skip: {e}")

async def ucl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("⏳ Ligue des Champions...")
    allf = get_live() + get_today()
    fixtures, seen = [], set()
    for f in allf:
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
    await update.message.reply_text(f"⭐ **Ligue des Champions** — {len(fixtures)} match(s)")
    for f in sort_fixtures(fixtures):
        try:
            home, away = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
            status = f["fixture"]["status"]["short"]
            t = f["fixture"]["date"][11:16]
            score = ""
            if status in ("1H", "2H", "HT", "ET", "P", "FT", "AET", "PEN"):
                gh, ga = f["goals"].get("home"), f["goals"].get("away")
                if gh is not None and ga is not None:
                    score = f" {gh}-{ga}"
            text = f"⭐ ⚽ *{home}* vs *{away}*{score}\n🕐 {t} | `{status}`"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Analyser", callback_data=f"a:{f['fixture']['id']}")]])
            await update.message.reply_text(text, reply_markup=kb, parse_mode=ParseMode.MARKDOWN)
        except Exception as e:
            logger.warning(f"ucl skip: {e}")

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
        await query.edit_message_text("🤖 Analyse IA en cours...")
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
            plain = report.replace("**", "").replace("*", "").replace("_", "").replace("`", "")
            await query.edit_message_text(plain)
    except Exception as e:
        logger.exception("analyze error")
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
    app.add_handler(CallbackQueryHandler(button))
    app.add_error_handler(error_handler)
    print("🤖 Bot démarré")
    app.run_polling(drop_pending_updates=False)

if __name__ == "__main__":
    main()
