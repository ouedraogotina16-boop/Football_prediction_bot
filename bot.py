"""
Predictor Foot 225 — Telegram bot de prédictions football
Python 3.10+
Configuration Railway / GitHub :
  BOT_TOKEN          = token du bot Telegram
  API_FOOTBALL_KEY   = clé API-Football v3

Commandes Telegram :
  /start
  /today [YYYY-MM-DD]
  /search Équipe A vs Équipe B
  /predict FIXTURE_ID
  /help

Important : les prédictions sont probabilistes et non garanties.
"""

import os
import re
import math
import logging
from datetime import datetime, date
from typing import Any, Dict, List, Optional, Tuple

import requests
from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# -------------------- CONFIGURATION --------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_KEY = os.getenv("API_FOOTBALL_KEY", "").strip()
API_BASE = "https://v3.football.api-sports.io"
TIMEZONE = os.getenv("TIMEZONE", "Africa/Abidjan")
RECENT_MATCHES = int(os.getenv("RECENT_MATCHES", "8"))
H2H_MATCHES = int(os.getenv("H2H_MATCHES", "10"))
STAT_MATCH_LIMIT = int(os.getenv("STAT_MATCH_LIMIT", "5"))
REQUEST_TIMEOUT = 25

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger("predictor-foot")

session = requests.Session()
session.headers.update({"x-apisports-key": API_KEY})

# Cache en mémoire simple pour limiter les appels répétitifs.
CACHE: Dict[str, Tuple[float, Any]] = {}
CACHE_SECONDS = 300


# -------------------- API FOOTBALL --------------------

class FootballAPIError(Exception):
    pass


def api_get(endpoint: str, params: Optional[dict] = None, cache_seconds: int = CACHE_SECONDS) -> dict:
    """Appel API-Football avec cache et messages d'erreur explicites."""
    params = params or {}
    cache_key = endpoint + "?" + "&".join(
        f"{k}={v}" for k, v in sorted(params.items())
    )
    now = datetime.now().timestamp()

    if cache_key in CACHE:
        saved_at, saved_data = CACHE[cache_key]
        if now - saved_at < cache_seconds:
            return saved_data

    try:
        response = session.get(
            f"{API_BASE}/{endpoint.lstrip('/')}",
            params=params,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
    except requests.RequestException as exc:
        raise FootballAPIError(f"Erreur réseau API-Football : {exc}") from exc
    except ValueError as exc:
        raise FootballAPIError("Réponse API-Football invalide.") from exc

    errors = data.get("errors")
    if errors:
        raise FootballAPIError(f"API-Football : {errors}")

    CACHE[cache_key] = (now, data)
    return data


def api_results(endpoint: str, params: Optional[dict] = None) -> List[dict]:
    return api_get(endpoint, params).get("response", []) or []


def search_team(name: str) -> List[dict]:
    return api_results("teams", {"search": name})


def get_fixtures_for_date(day: str) -> List[dict]:
    return api_results("fixtures", {"date": day, "timezone": TIMEZONE})


def get_fixture(fixture_id: int) -> Optional[dict]:
    rows = api_results("fixtures", {"id": fixture_id})
    return rows[0] if rows else None


def get_recent(team_id: int, count: int = RECENT_MATCHES) -> List[dict]:
    rows = api_results("fixtures", {
        "team": team_id,
        "last": count,
        "timezone": TIMEZONE,
    })
    return [x for x in rows if x.get("fixture", {}).get("status", {}).get("short") in
            ("FT", "AET", "PEN")]


def get_h2h(team1_id: int, team2_id: int, count: int = H2H_MATCHES) -> List[dict]:
    rows = api_results("fixtures/headtohead", {
        "h2h": f"{team1_id}-{team2_id}",
        "last": count,
        "timezone": TIMEZONE,
    })
    return [x for x in rows if x.get("fixture", {}).get("status", {}).get("short") in
            ("FT", "AET", "PEN")]


def get_fixture_statistics(fixture_id: int) -> List[dict]:
    return api_results("fixtures/statistics", {"fixture": fixture_id})


# -------------------- STATISTIQUES --------------------

def safe_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def match_goals(match: dict, team_id: int) -> Tuple[int, int]:
    teams = match.get("teams", {})
    goals = match.get("goals", {})
    home_id = teams.get("home", {}).get("id")
    home_goals = safe_int(goals.get("home")) or 0
    away_goals = safe_int(goals.get("away")) or 0
    if home_id == team_id:
        return home_goals, away_goals
    return away_goals, home_goals


def match_ht_goals(match: dict, team_id: int) -> Tuple[Optional[int], Optional[int]]:
    teams = match.get("teams", {})
    score = match.get("score", {}).get("halftime", {})
    home_id = teams.get("home", {}).get("id")
    hg = safe_int(score.get("home"))
    ag = safe_int(score.get("away"))
    if hg is None or ag is None:
        return None, None
    return (hg, ag) if home_id == team_id else (ag, hg)


def form_summary(matches: List[dict], team_id: int) -> dict:
    played = wins = draws = losses = goals_for = goals_against = 0
    for match in matches:
        gf, ga = match_goals(match, team_id)
        played += 1
        goals_for += gf
        goals_against += ga
        if gf > ga:
            wins += 1
        elif gf == ga:
            draws += 1
        else:
            losses += 1
    return {
        "played": played,
        "wins": wins,
        "draws": draws,
        "losses": losses,
        "gf": goals_for,
        "ga": goals_against,
        "avg_gf": goals_for / played if played else 1.2,
        "avg_ga": goals_against / played if played else 1.2,
        "points": wins * 3 + draws,
    }


def stat_value(statistics: List[dict], team_id: int, stat_name: str) -> Optional[float]:
    """Récupère une statistique d'un match pour une équipe."""
    for team_block in statistics:
        if team_block.get("team", {}).get("id") != team_id:
            continue
        for item in team_block.get("statistics", []) or []:
            if str(item.get("type", "")).lower() == stat_name.lower():
                value = item.get("value")
                if value is None:
                    return None
                try:
                    return float(str(value).replace("%", ""))
                except (TypeError, ValueError):
                    return None
    return None


def collect_cards_corners(matches: List[dict], team_id: int) -> dict:
    """
    Lit les cartons jaunes et corners dans les statistiques des derniers matchs.
    Limite les appels aux STAT_MATCH_LIMIT rencontres récentes.
    """
    yellow_values: List[float] = []
    corner_values: List[float] = []
    fouls_values: List[float] = []

    for match in matches[:STAT_MATCH_LIMIT]:
        fixture_id = match.get("fixture", {}).get("id")
        if not fixture_id:
            continue
        try:
            stats = get_fixture_statistics(fixture_id)
        except FootballAPIError as exc:
            logger.warning("Stats fixture %s indisponibles: %s", fixture_id, exc)
            continue

        yellow = stat_value(stats, team_id, "Yellow Cards")
        corners = stat_value(stats, team_id, "Corner Kicks")
        fouls = stat_value(stats, team_id, "Fouls")
        if yellow is not None:
            yellow_values.append(yellow)
        if corners is not None:
            corner_values.append(corners)
        if fouls is not None:
            fouls_values.append(fouls)

    return {
        "yellow_avg": sum(yellow_values) / len(yellow_values) if yellow_values else None,
        "corner_avg": sum(corner_values) / len(corner_values) if corner_values else None,
        "foul_avg": sum(fouls_values) / len(fouls_values) if fouls_values else None,
        "yellow_n": len(yellow_values),
        "corner_n": len(corner_values),
    }


def h2h_summary(matches: List[dict], team1_id: int, team2_id: int) -> dict:
    t1_wins = draws = t2_wins = g1 = g2 = 0
    for match in matches:
        home_id = match.get("teams", {}).get("home", {}).get("id")
        home_g = safe_int(match.get("goals", {}).get("home")) or 0
        away_g = safe_int(match.get("goals", {}).get("away")) or 0
        if home_id == team1_id:
            a, b = home_g, away_g
        else:
            a, b = away_g, home_g
        g1 += a
        g2 += b
        if a > b:
            t1_wins += 1
        elif a == b:
            draws += 1
        else:
            t2_wins += 1
    return {
        "played": len(matches),
        "team1_wins": t1_wins,
        "draws": draws,
        "team2_wins": t2_wins,
        "team1_goals": g1,
        "team2_goals": g2,
        "avg_goals": (g1 + g2) / len(matches) if matches else None,
    }


# -------------------- MODÈLE DE PRÉDICTION --------------------

def poisson_probability(lam: float, k: int) -> float:
    lam = max(0.05, min(float(lam), 5.0))
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def score_probabilities(home_lambda: float, away_lambda: float, max_goals: int = 7) -> List[Tuple[int, int, float]]:
    scores = []
    for home_goals in range(max_goals + 1):
        for away_goals in range(max_goals + 1):
            probability = (
                poisson_probability(home_lambda, home_goals)
                * poisson_probability(away_lambda, away_goals)
            )
            scores.append((home_goals, away_goals, probability))
    scores.sort(key=lambda x: x[2], reverse=True)
    return scores


def result_probabilities(home_lambda: float, away_lambda: float) -> dict:
    p_home = p_draw = p_away = 0.0
    for hg in range(9):
        for ag in range(9):
            p = poisson_probability(home_lambda, hg) * poisson_probability(away_lambda, ag)
            if hg > ag:
                p_home += p
            elif hg == ag:
                p_draw += p
            else:
                p_away += p
    total = p_home + p_draw + p_away
    return {
        "home": p_home / total,
        "draw": p_draw / total,
        "away": p_away / total,
    }


def expected_goals(home_form: dict, away_form: dict, h2h: dict) -> Tuple[float, float]:
    # Attaque d'une équipe contre la défense adverse, avec avantage domicile.
    home_attack = (home_form["avg_gf"] + away_form["avg_ga"]) / 2
    away_attack = (away_form["avg_gf"] + home_form["avg_ga"]) / 2
    home_lambda = home_attack * 1.08
    away_lambda = away_attack * 0.94

    # Le H2H influence légèrement la moyenne seulement si les données existent.
    if h2h["played"] and h2h["avg_goals"] is not None:
        historical_total = h2h["avg_goals"]
        current_total = home_lambda + away_lambda
        adjustment = max(0.85, min(1.15, historical_total / max(current_total, 0.1)))
        home_lambda *= adjustment
        away_lambda *= adjustment

    return max(0.15, min(home_lambda, 4.0)), max(0.15, min(away_lambda, 4.0))


def halftime_score_candidates(matches: List[dict], team_id: int) -> List[Tuple[int, int, float]]:
    """Classe les scores HT observés récemment; fallback Poisson si non disponibles."""
    counts: Dict[Tuple[int, int], int] = {}
    total = 0
    for match in matches:
        a, b = match_ht_goals(match, team_id)
        if a is None or b is None:
            continue
        counts[(a, b)] = counts.get((a, b), 0) + 1
        total += 1
    if not total:
        return []
    return sorted(
        [(a, b, count / total) for (a, b), count in counts.items()],
        key=lambda x: x[2],
        reverse=True,
    )


def estimate_cards_corners(home_stats: dict, away_stats: dict) -> dict:
    # Si l'API n'a pas de statistiques, afficher indisponible plutôt que fabriquer des données.
    yh = home_stats.get("yellow_avg")
    ya = away_stats.get("yellow_avg")
    ch = home_stats.get("corner_avg")
    ca = away_stats.get("corner_avg")

    return {
        "yellow_home": yh,
        "yellow_away": ya,
        "yellow_total": yh + ya if yh is not None and ya is not None else None,
        "corners_home": ch,
        "corners_away": ca,
        "corners_total": ch + ca if ch is not None and ca is not None else None,
    }


# -------------------- FORMATAGE DU RAPPORT --------------------

def pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def score_text(score: Tuple[int, int, float]) -> str:
    return f"{score[0]}–{score[1]} ({pct(score[2])})"


def match_date(match: dict) -> str:
    raw = match.get("fixture", {}).get("date", "")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.strftime("%d/%m/%Y %H:%M")
    except Exception:
        return raw or "date inconnue"


def report_match(fixture: dict) -> str:
    fixture_info = fixture.get("fixture", {})
    teams = fixture.get("teams", {})
    league = fixture.get("league", {})
    home = teams.get("home", {})
    away = teams.get("away", {})
    home_id = home.get("id")
    away_id = away.get("id")
    home_name = home.get("name", "Domicile")
    away_name = away.get("name", "Extérieur")
    fixture_id = fixture_info.get("id")

    if not home_id or not away_id:
        return "Impossible de lire les équipes de ce match."

    logger.info("Analyse fixture=%s %s - %s", fixture_id, home_name, away_name)

    home_recent = get_recent(home_id)
    away_recent = get_recent(away_id)
    h2h_matches = get_h2h(home_id, away_id)

    home_form = form_summary(home_recent, home_id)
    away_form = form_summary(away_recent, away_id)
    h2h = h2h_summary(h2h_matches, home_id, away_id)

    home_lambda, away_lambda = expected_goals(home_form, away_form, h2h)
    score_probs = score_probabilities(home_lambda, away_lambda)
    result_probs = result_probabilities(home_lambda, away_lambda)

    home_stats = collect_cards_corners(home_recent, home_id)
    away_stats = collect_cards_corners(away_recent, away_id)
    cards_corners = estimate_cards_corners(home_stats, away_stats)

    ht_home_lambda = max(0.05, home_lambda * 0.44)
    ht_away_lambda = max(0.05, away_lambda * 0.44)
    ht_scores = score_probabilities(ht_home_lambda, ht_away_lambda, max_goals=4)

    ht_recent_home = halftime_score_candidates(home_recent, home_id)
    ht_recent_away = halftime_score_candidates(away_recent, away_id)

    winner = max(result_probs, key=result_probs.get)
    winner_name = {"home": home_name, "draw": "Match nul", "away": away_name}[winner]

    def fmt_avg(value: Optional[float]) -> str:
        return f"{value:.1f}" if value is not None else "Données indisponibles"

    def recent_form_line(name: str, form: dict) -> str:
        return (
            f"{name} : {form['wins']}V-{form['draws']}N-{form['losses']}D, "
            f"{form['gf']} buts marqués / {form['ga']} encaissés "
            f"(moy. {form['avg_gf']:.2f} marqués, {form['avg_ga']:.2f} encaissés)"
        )

    h2h_line = (
        f"{h2h['played']} match(s) : {home_name} {h2h['team1_wins']} victoire(s), "
        f"{h2h['draws']} nul(s), {away_name} {h2h['team2_wins']} victoire(s). "
        f"Buts H2H : {home_name} {h2h['team1_goals']} – {h2h['team2_goals']} {away_name}."
        if h2h["played"] else "Aucune confrontation directe récente disponible."
    )

    home_recent_lines = []
    for m in home_recent[:5]:
        gf, ga = match_goals(m, home_id)
        opponent = m.get("teams", {}).get("away", {}).get("name") if m.get("teams", {}).get("home", {}).get("id") == home_id else m.get("teams", {}).get("home", {}).get("name")
        home_recent_lines.append(f"• {match_date(m)} : {gf}-{ga} vs {opponent}")

    away_recent_lines = []
    for m in away_recent[:5]:
        gf, ga = match_goals(m, away_id)
        opponent = m.get("teams", {}).get("away", {}).get("name") if m.get("teams", {}).get("home", {}).get("id") == away_id else m.get("teams", {}).get("home", {}).get("name")
        away_recent_lines.append(f"• {match_date(m)} : {gf}-{ga} vs {opponent}")

    cards_text = (
        f"🟨 Cartons jaunes estimés : {home_name} {fmt_avg(cards_corners['yellow_home'])}, "
        f"{away_name} {fmt_avg(cards_corners['yellow_away'])}, "
        f"total {fmt_avg(cards_corners['yellow_total'])}"
    )
    corners_text = (
        f"🚩 Corners estimés : {home_name} {fmt_avg(cards_corners['corners_home'])}, "
        f"{away_name} {fmt_avg(cards_corners['corners_away'])}, "
        f"total {fmt_avg(cards_corners['corners_total'])}"
    )

    ht_top = ht_scores[:2]
    ft_top = score_probs[:2]

    return (
        f"⚽ ANALYSE PREDICTOR FOOT 225\n\n"
        f"🏆 {home_name} vs {away_name}\n"
        f"🏟️ {league.get('name', 'Compétition')} | {match_date(fixture)}\n"
        f"🆔 Fixture ID : {fixture_id}\n\n"
        f"📊 PRÉDICTION 1X2\n"
        f"• {home_name} : {pct(result_probs['home'])}\n"
        f"• Match nul : {pct(result_probs['draw'])}\n"
        f"• {away_name} : {pct(result_probs['away'])}\n"
        f"➡️ Issue la plus probable : {winner_name}\n\n"
        f"⏱️ 2 SCORES EXACTS MI-TEMPS (modèle)\n"
        f"1) {score_text(ht_top[0])}\n"
        f"2) {score_text(ht_top[1])}\n\n"
        f"🎯 2 SCORES EXACTS FIN DU MATCH\n"
        f"1) {score_text(ft_top[0])}\n"
        f"2) {score_text(ft_top[1])}\n"
        f"⚽ Buts attendus : {home_lambda + away_lambda:.2f}\n\n"
        f"{cards_text}\n"
        f"{corners_text}\n\n"
        f"📈 FORME RÉCENTE (jusqu'à {RECENT_MATCHES} matchs)\n"
        f"{recent_form_line(home_name, home_form)}\n"
        f"{recent_form_line(away_name, away_form)}\n\n"
        f"🤝 CONFRONTATIONS DIRECTES\n{h2h_line}\n\n"
        f"📝 DERNIERS MATCHS — {home_name}\n"
        f"{chr(10).join(home_recent_lines) if home_recent_lines else 'Données indisponibles'}\n\n"
        f"📝 DERNIERS MATCHS — {away_name}\n"
        f"{chr(10).join(away_recent_lines) if away_recent_lines else 'Données indisponibles'}\n\n"
        f"ℹ️ Les statistiques de cartons et corners sont calculées à partir des matchs récents "
        f"où l'API fournit ces données. Échantillon : {home_stats['yellow_n']} match(s) "
        f"cartons pour domicile, {away_stats['yellow_n']} pour extérieur; "
        f"{home_stats['corner_n']} et {away_stats['corner_n']} match(s) pour les corners.\n\n"
        f"⚠️ Prédictions statistiques, jamais garanties. Les deux scores exacts sont les "
        f"deux combinaisons les mieux classées par le modèle de Poisson."
    )


# -------------------- COMMANDES TELEGRAM --------------------

HELP_TEXT = (
    "🤖 Predictor Foot 225 — Aide\n\n"
    "/today — matchs du jour\n"
    "/today YYYY-MM-DD — matchs d'une date\n"
    "/search Équipe A vs Équipe B — chercher une rencontre\n"
    "/predict FIXTURE_ID — analyser un match\n"
    "/help — afficher l'aide\n\n"
    "Exemple : /search Real Madrid vs Barcelona\n"
    "Puis : /predict 1234567\n\n"
    "Le bot utilise API-Football. Les statistiques dépendent de la couverture "
    "de la compétition et de ton abonnement API."
)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Bienvenue sur Predictor Foot 225 ⚽\n\n"
        "Je peux analyser les matchs, les confrontations directes, la forme récente, "
        "les scores HT/FT, les cartons jaunes et les corners.\n\n"
        "Tape /help pour commencer."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(HELP_TEXT)


async def today_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    day = context.args[0] if context.args else date.today().isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        await update.message.reply_text("Format date incorrect. Exemple : /today 2026-11-28")
        return

    await update.message.reply_text(f"Recherche des matchs du {day}…")
    try:
        matches = get_fixtures_for_date(day)
    except FootballAPIError as exc:
        await update.message.reply_text(str(exc))
        return

    if not matches:
        await update.message.reply_text("Aucun match trouvé pour cette date.")
        return

    lines = [f"📅 Matchs du {day} (heure {TIMEZONE})\n"]
    for match in matches[:35]:
        fixture = match.get("fixture", {})
        teams = match.get("teams", {})
        league = match.get("league", {})
        fid = fixture.get("id")
        status = fixture.get("status", {}).get("short", "")
        try:
            dt = datetime.fromisoformat(fixture.get("date", "").replace("Z", "+00:00"))
            time_text = dt.strftime("%H:%M")
        except Exception:
            time_text = "--:--"
        lines.append(
            f"• {time_text} | {league.get('name', '')}\n"
            f"{teams.get('home', {}).get('name')} – {teams.get('away', {}).get('name')}\n"
            f"ID: {fid} | {status}\n"
        )

    text = "\n".join(lines)
    # Telegram limite un message à environ 4096 caractères.
    for start_index in range(0, len(text), 3900):
        await update.message.reply_text(text[start_index:start_index + 3900])


async def search_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = " ".join(context.args).strip()
    if not query:
        await update.message.reply_text("Utilisation : /search Équipe A vs Équipe B")
        return

    parts = re.split(r"\s+(?:vs\.?|v\.?|contre)\s+", query, maxsplit=1, flags=re.IGNORECASE)
    if len(parts) != 2:
        await update.message.reply_text("Écris les deux équipes, par exemple : /search Arsenal vs Chelsea")
        return

    team_a_name, team_b_name = parts[0].strip(), parts[1].strip()
    await update.message.reply_text("Recherche des équipes et de leurs prochains matchs…")

    try:
        teams_a = search_team(team_a_name)
        teams_b = search_team(team_b_name)
    except FootballAPIError as exc:
        await update.message.reply_text(str(exc))
        return

    if not teams_a or not teams_b:
        await update.message.reply_text(
            "Une équipe n'a pas été trouvée. Vérifie l'orthographe ou utilise son nom officiel."
        )
        return

    team_a = teams_a[0].get("team", {})
    team_b = teams_b[0].get("team", {})
    a_id, b_id = team_a.get("id"), team_b.get("id")

    try:
        upcoming_a = api_results("fixtures", {
            "team": a_id, "next": 20, "timezone": TIMEZONE
        })
        upcoming_b = api_results("fixtures", {
            "team": b_id, "next": 20, "timezone": TIMEZONE
        })
    except FootballAPIError as exc:
        await update.message.reply_text(str(exc))
        return

    candidates = {}
    for item in upcoming_a + upcoming_b:
        teams = item.get("teams", {})
        ids = {teams.get("home", {}).get("id"), teams.get("away", {}).get("id")}
        if ids == {a_id, b_id}:
            candidates[item.get("fixture", {}).get("id")] = item

    if not candidates:
        await update.message.reply_text(
            f"Équipes trouvées : {team_a.get('name')} (ID {a_id}) et "
            f"{team_b.get('name')} (ID {b_id}), mais aucun match programmé "
            f"entre elles n'a été trouvé dans les prochains matchs retournés par l'API."
        )
        return

    lines = [f"🔎 Match(s) trouvé(s) : {team_a.get('name')} vs {team_b.get('name')}\n"]
    for item in sorted(candidates.values(), key=lambda x: x.get("fixture", {}).get("date", "")):
        fid = item.get("fixture", {}).get("id")
        lines.append(
            f"• {match_date(item)} | {item.get('league', {}).get('name')}\n"
            f"ID du match : {fid}\n"
            f"Pour analyser : /predict {fid}\n"
        )
    await update.message.reply_text("\n".join(lines))


async def predict_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args:
        await update.message.reply_text("Utilisation : /predict FIXTURE_ID")
        return
    try:
        fixture_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("L'ID du match doit être un nombre.")
        return

    await update.message.reply_text(
        "🔍 Analyse en cours…\n"
        "Je consulte les derniers matchs, les H2H, les scores HT/FT, "
        "les cartons jaunes et les corners. Cela peut prendre un moment."
    )
    try:
        fixture = get_fixture(fixture_id)
        if not fixture:
            await update.message.reply_text(
                "Match introuvable. Vérifie l'ID avec /today ou /search."
            )
            return
        report = report_match(fixture)
    except FootballAPIError as exc:
        await update.message.reply_text(
            f"Impossible de terminer l'analyse.\n{exc}\n\n"
            "Vérifie ta clé API-Football et le quota de requêtes."
        )
        return
    except Exception:
        logger.exception("Erreur inattendue pendant la prédiction")
        await update.message.reply_text(
            "Une erreur inattendue est survenue. Consulte les logs Railway."
        )
        return

    # Découpage pour respecter la limite Telegram.
    for start_index in range(0, len(report), 3900):
        await update.message.reply_text(report[start_index:start_index + 3900])


async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Pour rechercher un match, utilise la commande :\n"
        "/search Équipe A vs Équipe B\n\n"
        "Pour analyser un match : /predict ID\n"
        "Tape /help pour voir toutes les commandes."
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Erreur Telegram : %s", context.error)


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("Variable BOT_TOKEN absente. Ajoute-la dans Railway/GitHub Secrets.")
    if not API_KEY:
        raise RuntimeError("Variable API_FOOTBALL_KEY absente. Ajoute-la dans Railway Variables.")

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("today", today_command))
    app.add_handler(CommandHandler("search", search_command))
    app.add_handler(CommandHandler("predict", predict_command))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_handler))
    app.add_error_handler(error_handler)

    logger.info("Predictor Foot 225 démarré.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
