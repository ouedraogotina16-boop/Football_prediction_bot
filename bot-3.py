#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Predictor Foot - Bot Telegram
Données : API-Football v3
Les cotes des bookmakers ne sont jamais utilisées.

Variables d'environnement obligatoires :
  TELEGRAM_BOT_TOKEN
  API_FOOTBALL_KEY

Lancement :
  python bot.py
"""

import os
import math
import logging
import asyncio
from datetime import datetime, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    ContextTypes
)

# ---------------- CONFIGURATION ----------------

API_BASE = "https://v3.football.api-sports.io"
API_KEY = os.getenv("API_FOOTBALL_KEY", "").strip()
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TIMEZONE = os.getenv("TIMEZONE", "Africa/Abidjan")
HTTP_TIMEOUT = 20

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO
)
log = logging.getLogger("predictor-foot")

LIVE_STATUSES = {"1H", "HT", "2H", "ET", "BT", "P"}
FINISHED_STATUSES = {"FT", "AET", "PEN"}


# ---------------- API FOOTBALL ----------------

def api_get(endpoint: str, params: dict | None = None):
    """Appel API-Football. Les clés ne sont jamais affichées dans les logs."""
    if not API_KEY:
        raise RuntimeError("La variable API_FOOTBALL_KEY est absente.")
    query = urlencode(params or {})
    url = f"{API_BASE}/{endpoint}"
    if query:
        url += f"?{query}"

    req = Request(url, headers={
        "x-apisports-key": API_KEY,
        "Accept": "application/json",
        "User-Agent": "PredictorFootBot/1.0"
    })

    try:
        with urlopen(req, timeout=HTTP_TIMEOUT) as response:
            payload = response.read().decode("utf-8")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="ignore")[:300]
        raise RuntimeError(f"Erreur API HTTP {exc.code}: {detail}")
    except (URLError, TimeoutError) as exc:
        raise RuntimeError(f"Connexion API impossible : {exc}")

    import json
    data = json.loads(payload)
    errors = data.get("errors")
    if errors:
        raise RuntimeError(f"Erreur API-Football : {errors}")
    return data.get("response", [])


def get_fixture(fixture_id: int):
    rows = api_get("fixtures", {"id": fixture_id})
    return rows[0] if rows else None


def get_live_fixtures():
    return api_get("fixtures", {"live": "all"})


def get_today_fixtures():
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")
    return api_get("fixtures", {"date": today, "timezone": TIMEZONE})


def get_team_recent(team_id: int, count: int = 5):
    return api_get("fixtures", {"team": team_id, "last": count})


def get_h2h(home_id: int, away_id: int, count: int = 10):
    return api_get("fixtures/headtohead", {
        "h2h": f"{home_id}-{away_id}",
        "last": count
    })


def get_fixture_statistics(fixture_id: int):
    return api_get("fixtures/statistics", {"fixture": fixture_id})


# ---------------- OUTILS STATISTIQUES ----------------

def safe_int(value, default=0):
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def team_goals_for_against(fixtures, team_id):
    scored, conceded, played = [], [], 0
    for item in fixtures:
        teams = item.get("teams", {})
        goals = item.get("goals", {})
        if goals.get("home") is None or goals.get("away") is None:
            continue
        if teams.get("home", {}).get("id") == team_id:
            scored.append(safe_int(goals.get("home")))
            conceded.append(safe_int(goals.get("away")))
            played += 1
        elif teams.get("away", {}).get("id") == team_id:
            scored.append(safe_int(goals.get("away")))
            conceded.append(safe_int(goals.get("home")))
            played += 1
    if not played:
        return None
    return {
        "played": played,
        "scored": sum(scored) / played,
        "conceded": sum(conceded) / played
    }


def average(values, fallback=None):
    clean = [float(x) for x in values if x is not None]
    return sum(clean) / len(clean) if clean else fallback


def poisson_probability(k: int, lam: float):
    lam = max(0.05, min(float(lam), 5.0))
    return (math.exp(-lam) * (lam ** k)) / math.factorial(k)


def most_likely_score(home_lambda: float, away_lambda: float, max_goals=5):
    candidates = []
    for h in range(max_goals + 1):
        for a in range(max_goals + 1):
            p = poisson_probability(h, home_lambda) * poisson_probability(a, away_lambda)
            candidates.append((p, h, a))
    candidates.sort(reverse=True)
    return candidates[:3]


def outcome_probabilities(home_lambda: float, away_lambda: float):
    home, draw, away = 0.0, 0.0, 0.0
    for h in range(7):
        for a in range(7):
            p = poisson_probability(h, home_lambda) * poisson_probability(a, away_lambda)
            if h > a:
                home += p
            elif h == a:
                draw += p
            else:
                away += p
    total = home + draw + away or 1
    return home / total, draw / total, away / total


def stat_value(stat_list, label):
    for item in stat_list or []:
        if item.get("type", "").lower() == label.lower():
            value = item.get("value")
            if isinstance(value, str) and value.endswith("%"):
                try:
                    return float(value[:-1])
                except ValueError:
                    return None
            try:
                return float(value) if value is not None else None
            except (TypeError, ValueError):
                return None
    return None


def extract_live_stats(stat_rows, home_id, away_id):
    result = {}
    for row in stat_rows or []:
        tid = row.get("team", {}).get("id")
        if tid not in (home_id, away_id):
            continue
        side = "home" if tid == home_id else "away"
        stats = row.get("statistics", [])
        result[side] = {
            "corners": stat_value(stats, "Corner Kicks"),
            "yellow": stat_value(stats, "Yellow Cards"),
            "shots": stat_value(stats, "Total Shots"),
            "shots_on": stat_value(stats, "Shots on Goal"),
            "possession": stat_value(stats, "Ball Possession"),
            "fouls": stat_value(stats, "Fouls")
        }
    return result


def team_recent_event_averages(fixtures, team_id, limit=3):
    """Moyennes de corners/cartons sur quelques matchs récents terminés.
    Chaque rencontre peut nécessiter un appel API supplémentaire.
    """
    corners, yellows = [], []
    completed = [x for x in fixtures if x.get("fixture", {}).get("status", {}).get("short") in FINISHED_STATUSES]
    for item in completed[:limit]:
        fixture_id = item.get("fixture", {}).get("id")
        if not fixture_id:
            continue
        try:
            rows = get_fixture_statistics(fixture_id)
            for row in rows:
                if row.get("team", {}).get("id") == team_id:
                    stats = row.get("statistics", [])
                    c = stat_value(stats, "Corner Kicks")
                    y = stat_value(stats, "Yellow Cards")
                    if c is not None:
                        corners.append(c)
                    if y is not None:
                        yellows.append(y)
        except Exception as exc:
            log.warning("Statistiques historiques indisponibles pour fixture %s: %s", fixture_id, exc)
    return {"corners": average(corners), "yellow": average(yellows),
            "corner_samples": len(corners), "yellow_samples": len(yellows)}


def h2h_summary(rows):
    scores = []
    home_goals, away_goals = [], []
    for item in rows or []:
        goals = item.get("goals", {})
        if goals.get("home") is None or goals.get("away") is None:
            continue
        h, a = safe_int(goals["home"]), safe_int(goals["away"])
        home_goals.append(h)
        away_goals.append(a)
        teams = item.get("teams", {})
        hn = teams.get("home", {}).get("name", "Domicile")
        an = teams.get("away", {}).get("name", "Extérieur")
        scores.append(f"{hn} {h}-{a} {an}")
    return {
        "count": len(scores),
        "avg_total": average([a + b for a, b in zip(home_goals, away_goals)]),
        "scores": scores[:5]
    }


# ---------------- MOTEUR DE PRÉDICTION ----------------

def pre_match_model(fixture):
    teams = fixture["teams"]
    home_id = teams["home"]["id"]
    away_id = teams["away"]["id"]

    home_recent = get_team_recent(home_id, 5)
    away_recent = get_team_recent(away_id, 5)
    h2h_rows = get_h2h(home_id, away_id, 10)

    home_form = team_goals_for_against(home_recent, home_id)
    away_form = team_goals_for_against(away_recent, away_id)
    home_events = team_recent_event_averages(home_recent, home_id, 3)
    away_events = team_recent_event_averages(away_recent, away_id, 3)
    h2h = h2h_summary(h2h_rows)

    # Moyennes de buts des équipes ; repli neutre si l'historique est incomplet.
    h_scored = home_form["scored"] if home_form else 1.25
    h_conceded = home_form["conceded"] if home_form else 1.15
    a_scored = away_form["scored"] if away_form else 1.15
    a_conceded = away_form["conceded"] if away_form else 1.25

    home_lam = 0.60 * ((h_scored + a_conceded) / 2) + 0.40 * 1.30
    away_lam = 0.60 * ((a_scored + h_conceded) / 2) + 0.40 * 1.05

    if h2h["count"] >= 3 and h2h["avg_total"] is not None:
        current_total = home_lam + away_lam
        target = max(1.2, min(4.2, h2h["avg_total"]))
        factor = target / max(0.1, current_total)
        home_lam *= (0.80 + 0.20 * factor)
        away_lam *= (0.80 + 0.20 * factor)

    return {
        "home_lambda": max(0.15, min(home_lam, 3.5)),
        "away_lambda": max(0.15, min(away_lam, 3.5)),
        "home_form": home_form,
        "away_form": away_form,
        "home_events": home_events,
        "away_events": away_events,
        "h2h": h2h
    }


def live_model(fixture, stats):
    """Estime le score final à partir du score réel et des données LIVE."""
    status = fixture.get("fixture", {}).get("status", {})
    minute = safe_int(status.get("elapsed"), 0)
    goals = fixture.get("goals", {})
    current_home = safe_int(goals.get("home"))
    current_away = safe_int(goals.get("away"))

    base = pre_match_model(fixture)
    remaining = max(0, min(90 - minute, 90)) / 90.0

    # Ajustement de rythme avec tirs et possession ; aucune cote n'est lue.
    h_stats = stats.get("home", {})
    a_stats = stats.get("away", {})
    h_shots = h_stats.get("shots")
    a_shots = a_stats.get("shots")
    h_on = h_stats.get("shots_on")
    a_on = a_stats.get("shots_on")

    h_factor = 1.0
    a_factor = 1.0
    if h_shots is not None and minute > 5:
        h_factor = max(0.65, min(1.45, 0.75 + (h_shots / max(1, minute)) * 8))
    if a_shots is not None and minute > 5:
        a_factor = max(0.65, min(1.45, 0.75 + (a_shots / max(1, minute)) * 8))
    if h_on is not None and h_on >= 3:
        h_factor *= 1.08
    if a_on is not None and a_on >= 3:
        a_factor *= 1.08

    # Le score actuel est conservé tel quel ; seuls les buts RESTANTS sont estimés.
    add_home = base["home_lambda"] * remaining * h_factor
    add_away = base["away_lambda"] * remaining * a_factor

    return {
        **base,
        "minute": minute,
        "current_home": current_home,
        "current_away": current_away,
        "pred_home": current_home + add_home,
        "pred_away": current_away + add_away,
        "remaining_home": add_home,
        "remaining_away": add_away
    }


def confidence_label(probability):
    if probability >= 0.70:
        return "Élevé"
    if probability >= 0.55:
        return "Modéré"
    return "Faible"


# ---------------- FORMATS DES RAPPORTS ----------------

def match_header(fixture):
    f = fixture["fixture"]
    league = fixture.get("league", {}).get("name", "Compétition")
    home = fixture["teams"]["home"]["name"]
    away = fixture["teams"]["away"]["name"]
    status = f.get("status", {})
    return home, away, league, status


def make_pre_match_report(fixture):
    home, away, league, status = match_header(fixture)
    model = pre_match_model(fixture)
    hl, al = model["home_lambda"], model["away_lambda"]

    ht_scores = most_likely_score(hl * 0.45, al * 0.45)
    ft_scores = most_likely_score(hl, al)
    ph, pd, pa = outcome_probabilities(hl, al)

    ht_text = " / ".join(f"{h}-{a}" for _, h, a in ht_scores[:2])
    ft_text = " / ".join(f"{h}-{a}" for _, h, a in ft_scores[:2])

    h2h_text = "\n".join(f"• {s}" for s in model["h2h"]["scores"]) or "Historique H2H indisponible."

    lines = [
        f"⚽ {home} — {away}",
        f"🏆 {league}",
        "📌 STATUT : AVANT-MATCH",
        "",
        "🕒 PRÉDICTION MI-TEMPS (estimée)",
        f"Scores les plus probables : {ht_text}",
        "",
        "🏁 PRÉDICTION FIN DU MATCH (estimée)",
        f"Scores les plus probables : {ft_text}",
        f"1X2 : 1 {ph:.0%} | N {pd:.0%} | 2 {pa:.0%}",
        f"Total de buts attendu : {hl + al:.2f}",
        "",
        "🚩 PRÉDICTION CORNERS (moyennes des derniers matchs)",
        (f"{home} : {model['home_events']['corners']:.1f} | {away} : {model['away_events']['corners']:.1f}"
         if model['home_events']['corners'] is not None and model['away_events']['corners'] is not None
         else "Données historiques de corners insuffisantes pour une estimation fiable."),
        "",
        "🟨 PRÉDICTION CARTONS JAUNES (moyennes des derniers matchs)",
        (f"{home} : {model['home_events']['yellow']:.1f} | {away} : {model['away_events']['yellow']:.1f}"
         if model['home_events']['yellow'] is not None and model['away_events']['yellow'] is not None
         else "Données historiques de cartons insuffisantes pour une estimation fiable."),
        "",
        "🤝 CONFRONTATIONS DIRECTES (H2H)",
        f"Rencontres analysées : {model['h2h']['count']}",
        h2h_text,
        "",
        "🧠 CONSEIL STATISTIQUE",
        f"Option 1X2 la plus probable : {max([('1', ph), ('N', pd), ('2', pa)], key=lambda x: x[1])[0]} "
        f"({max(ph, pd, pa):.0%}) — confiance {confidence_label(max(ph, pd, pa))}.",
        "Ce résultat est une estimation statistique, pas une garantie.",
        "",
        "⚠️ Les cotes bookmakers ne sont pas utilisées."
    ]
    return "\n".join(lines)


def make_live_report(fixture):
    home, away, league, status = match_header(fixture)
    fixture_id = fixture["fixture"]["id"]
    live_stats_rows = get_fixture_statistics(fixture_id)
    stats = extract_live_stats(
        live_stats_rows,
        fixture["teams"]["home"]["id"],
        fixture["teams"]["away"]["id"]
    )
    model = live_model(fixture, stats)
    minute = model["minute"]
    ch, ca = model["current_home"], model["current_away"]
    predicted = most_likely_score(
        max(0.05, model["pred_home"]),
        max(0.05, model["pred_away"])
    )
    ph, pd, pa = outcome_probabilities(
        max(0.05, model["pred_home"]),
        max(0.05, model["pred_away"])
    )

    hs, aws = stats.get("home", {}), stats.get("away", {})
    corners_h, corners_a = hs.get("corners"), aws.get("corners")
    yellow_h, yellow_a = hs.get("yellow"), aws.get("yellow")

    if corners_h is not None and corners_a is not None and minute > 0:
        corners_total = corners_h + corners_a
        corners_projection = corners_total / minute * 90 if minute >= 10 else None
        corners_text = (
            f"Actuels : {home} {corners_h:.0f} — {corners_a:.0f} {away}\n"
            + (f"Projection sur 90 min : {corners_projection:.1f}" if corners_projection is not None
               else "Projection indisponible : trop peu de minutes jouées.")
        )
    else:
        corners_text = "Données de corners LIVE indisponibles pour cette compétition."

    if yellow_h is not None and yellow_a is not None and minute > 0:
        cards_total = yellow_h + yellow_a
        cards_projection = cards_total / minute * 90 if minute >= 10 else None
        cards_text = (
            f"Actuels : {home} {yellow_h:.0f} — {yellow_a:.0f} {away}\n"
            + (f"Projection sur 90 min : {cards_projection:.1f}" if cards_projection is not None
               else "Projection indisponible : trop peu de minutes jouées.")
        )
    else:
        cards_text = "Données de cartons LIVE indisponibles pour cette compétition."

    shots_text = (
        f"Tirs : {hs.get('shots', 'N/D')} — {aws.get('shots', 'N/D')}\n"
        f"Tirs cadrés : {hs.get('shots_on', 'N/D')} — {aws.get('shots_on', 'N/D')}\n"
        f"Possession : {hs.get('possession', 'N/D')}% — {aws.get('possession', 'N/D')}%"
    )

    # H2H distinct de l'état actuel du match.
    h2h = model["h2h"]
    h2h_text = "\n".join(f"• {s}" for s in h2h["scores"]) or "H2H indisponible."

    predicted_scores = " / ".join(f"{h}-{a}" for _, h, a in predicted[:2])
    live_ht_block = []
    if status.get("short") == "1H":
        elapsed_first_half = min(max(minute, 1), 45)
        left_first_half = max(0, 45 - elapsed_first_half) / 90.0
        ht_home = ch + model["home_lambda"] * left_first_half * 0.9
        ht_away = ca + model["away_lambda"] * left_first_half * 0.9
        ht_scores = most_likely_score(max(0.05, ht_home), max(0.05, ht_away))
        ht_text = " / ".join(f"{h}-{a}" for _, h, a in ht_scores[:2])
        live_ht_block = ["🔮 PRÉDICTION MI-TEMPS (ESTIMATION, distincte du score actuel)",
                         f"Scénarios : {ht_text}", ""]
    elif status.get("short") in {"HT", "2H", "ET", "FT", "AET", "PEN"}:
        halftime = fixture.get("score", {}).get("halftime", {})
        if halftime.get("home") is not None and halftime.get("away") is not None:
            live_ht_block = ["🕒 SCORE RÉEL À LA MI-TEMPS (pas une prédiction)",
                             f"{home} {halftime['home']} - {halftime['away']} {away}", ""]
    return "\n".join([
        f"🔴 LIVE : {home} — {away}",
        f"🏆 {league} | Minute : {minute}'",
        "",
        "📍 SCORE ACTUEL (RÉEL — PAS UNE PRÉDICTION)",
        f"{home} {ch} - {ca} {away}",
        "",
        "📊 STATISTIQUES LIVE",
        shots_text,
        "",
        "🚩 CORNERS EN DIRECT",
        corners_text,
        "",
        "🟨 CARTONS JAUNES EN DIRECT",
        cards_text,
        "",
        "🤝 H2H — CONFRONTATIONS ANTÉRIEURES",
        f"Rencontres analysées : {h2h['count']}",
        h2h_text,
        "",
        *live_ht_block,
        "🔮 PRÉDICTION DU SCORE FINAL (ESTIMATION, SCORE ACTUEL INCLUS)",
        f"Deux scénarios : {predicted_scores}",
        f"1X2 estimé : 1 {ph:.0%} | N {pd:.0%} | 2 {pa:.0%}",
        f"Buts supplémentaires estimés : {model['remaining_home']:.2f} - {model['remaining_away']:.2f}",
        "",
        "ℹ️ Le score réel et le score prédit sont affichés séparément.",
        "⚠️ Les données LIVE peuvent être retardées ou absentes selon la compétition.",
        "Les cotes bookmakers ne sont pas utilisées. Aucun pari n'est garanti."
    ])


# ---------------- COMMANDES TELEGRAM ----------------

HELP_TEXT = (
    "🤖 PREDICTOR FOOT\n\n"
    "/live - Voir les matchs en direct\n"
    "/today - Voir les matchs du jour\n"
    "/match ID - Analyser un match avec son identifiant API-Football\n"
    "/help - Afficher cette aide\n\n"
    "Le bot analyse les statistiques et les H2H. "
    "Il n'utilise pas les cotes des bookmakers."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Bienvenue sur Predictor Foot ⚽\n\n"
        "Analyse statistique des matchs, prédictions mi-temps/fin de match, "
        "corners, cartons et suivi LIVE.\n\n" + HELP_TEXT
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT)


async def live_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("🔎 Recherche des matchs en direct...")
    try:
        fixtures = await asyncio.to_thread(get_live_fixtures)
        if not fixtures:
            await msg.edit_text("Aucun match LIVE disponible actuellement.")
            return

        buttons = []
        for item in fixtures[:30]:
            f = item["fixture"]
            teams = item["teams"]
            goals = item.get("goals", {})
            status = f.get("status", {})
            label = (
                f"{teams['home']['name']} {goals.get('home', 0)}-"
                f"{goals.get('away', 0)} {teams['away']['name']} "
                f"({status.get('elapsed') or '?'}')"
            )
            buttons.append([InlineKeyboardButton(
                label[:60], callback_data=f"live:{f['id']}"
            )])

        await msg.edit_text(
            f"🔴 {len(fixtures)} match(s) LIVE trouvé(s).\nChoisis un match :",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
    except Exception as exc:
        log.exception("Erreur /live")
        await msg.edit_text(f"Erreur pendant la recherche LIVE : {exc}")


async def today_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = await update.message.reply_text("📅 Recherche des matchs du jour...")
    try:
        fixtures = await asyncio.to_thread(get_today_fixtures)
        fixtures = [
            x for x in fixtures
            if x.get("fixture", {}).get("status", {}).get("short") not in FINISHED_STATUSES
        ]
        if not fixtures:
            await msg.edit_text("Aucun match à venir trouvé aujourd'hui.")
            return

        buttons = []
        for item in fixtures[:30]:
            f = item["fixture"]
            teams = item["teams"]
            time_text = f.get("date", "")[11:16]
            label = f"{teams['home']['name']} - {teams['away']['name']} ({time_text})"
            buttons.append([InlineKeyboardButton(
                label[:60], callback_data=f"pre:{f['id']}"
            )])

        await msg.edit_text(
            "📅 Matchs du jour — sélectionne une rencontre :",
            reply_markup=InlineKeyboardMarkup(buttons)
        )
    except Exception as exc:
        log.exception("Erreur /today")
        await msg.edit_text(f"Erreur pendant la recherche : {exc}")


async def match_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text(
            "Utilisation : /match ID\nExemple : /match 123456"
        )
        return
    try:
        fixture_id = int(context.args[0])
        await analyse_fixture(update, fixture_id)
    except ValueError:
        await update.message.reply_text("L'identifiant du match doit être un nombre.")


async def analyse_fixture(update_or_query, fixture_id: int, live_hint=False):
    if isinstance(update_or_query, Update):
        message = await update_or_query.message.reply_text("🧠 Analyse des statistiques et des H2H...")
    else:
        message = update_or_query.message
        await message.reply_text("🧠 Analyse des statistiques et des H2H...")

    try:
        fixture = await asyncio.to_thread(get_fixture, fixture_id)
        if not fixture:
            await message.reply_text("Match introuvable. Vérifie l'identifiant API-Football.")
            return

        status = fixture.get("fixture", {}).get("status", {}).get("short", "")
        if status in LIVE_STATUSES or live_hint:
            report = await asyncio.to_thread(make_live_report, fixture)
        else:
            report = await asyncio.to_thread(make_pre_match_report, fixture)

        # Telegram limite un message à environ 4096 caractères.
        for start_index in range(0, len(report), 3900):
            await message.reply_text(report[start_index:start_index + 3900])
    except Exception as exc:
        log.exception("Erreur analyse match")
        await message.reply_text(f"Impossible de terminer l'analyse : {exc}")


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    try:
        mode, raw_id = query.data.split(":", 1)
        fixture_id = int(raw_id)
        await analyse_fixture(query, fixture_id, live_hint=(mode == "live"))
    except Exception as exc:
        log.exception("Erreur bouton")
        await query.message.reply_text(f"Erreur : {exc}")


async def post_init(application: Application):
    log.info("Predictor Foot est démarré.")


def main():
    if not BOT_TOKEN:
        raise SystemExit("ERREUR : ajoute TELEGRAM_BOT_TOKEN dans les variables d'environnement.")
    if not API_KEY:
        raise SystemExit("ERREUR : ajoute API_FOOTBALL_KEY dans les variables d'environnement.")

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("live", live_command))
    app.add_handler(CommandHandler("today", today_command))
    app.add_handler(CommandHandler("match", match_command))
    app.add_handler(CallbackQueryHandler(button_callback))

    log.info("Démarrage du bot Telegram...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
