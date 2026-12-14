import functions_framework
import pandas as pd
import joblib
import requests
import tempfile
from google.cloud import storage
from firebase_admin import firestore, initialize_app
import firebase_admin
from datetime import datetime, timedelta
from nba_api.stats.endpoints import leaguegamefinder
from nba_api.stats.static import teams as nba_teams_static
from google.cloud import secretmanager
from openai import OpenAI
import time
import hashlib
import re
from concurrent.futures import ThreadPoolExecutor, as_completed

if not firebase_admin._apps:
    firebase_admin.initialize_app()

db = firestore.client()
BUCKET_NAME = "statistiq-models"

def get_openai_key():
    client = secretmanager.SecretManagerServiceClient()
    name = "projects/statistiq-5158d/secrets/openai_api_key/versions/latest"
    response = client.access_secret_version(name=name)
    return response.payload.data.decode("UTF-8")

def load_from_gcs(filename):
    client = storage.Client()
    bucket = client.bucket(BUCKET_NAME)
    blob = bucket.blob(filename)
    tmp = tempfile.NamedTemporaryFile(delete=False)
    blob.download_to_filename(tmp.name)
    return joblib.load(tmp.name)

models = {
    "win_prob": load_from_gcs("models/win_probability_model.pkl"),
    
    "home_q25": load_from_gcs("models/home_points_q25.pkl"),
    "home_q50": load_from_gcs("models/home_points_q50.pkl"),
    "home_q75": load_from_gcs("models/home_points_q75.pkl"),
    "away_q25": load_from_gcs("models/away_points_q25.pkl"),
    "away_q50": load_from_gcs("models/away_points_q50.pkl"),
    "away_q75": load_from_gcs("models/away_points_q75.pkl"),
    
    "margin": load_from_gcs("models/expected_margin_model.pkl"),
    
    "ot": load_from_gcs("models/overtime_model_gb.pkl"),
}

scalers = {
    "win_prob": load_from_gcs("scalers/win_probability_scaler.pkl"),
    "points_range": load_from_gcs("scalers/points_scaler.pkl"),
    "ot": load_from_gcs("scalers/overtime_scaler.pkl"),
    "margin": load_from_gcs("scalers/expected_margin_scaler.pkl")
}

TEAM_MAPPING = None #cache

def load_team_mapping():
    """
    Loads Firebase team IDs from GCS file data/team_ids.csv
    and maps them to NBA official TEAM_ID using TEAM_NAME.
    """
    client = storage.Client()
    bucket = client.bucket(BUCKET_NAME)
    blob = bucket.blob("data/team_ids.csv")

    tmp = tempfile.NamedTemporaryFile(delete=False)
    blob.download_to_filename(tmp.name)

    df = pd.read_csv(tmp.name)  # columns: Team, ID
    df["Team"] = df["Team"].str.strip()

    # NBA teams metadata
    nba_list = nba_teams_static.get_teams()
    nba_by_name = {t["full_name"]: t["id"] for t in nba_list}

    mapping = {}
    for _, row in df.iterrows():
        team_name = row["Team"]
        firebase_id = int(row["ID"])
        nba_id = nba_by_name.get(team_name)

        if nba_id is None:
            print(f"WARNING: Team '{team_name}' not found in nba_api.")
            continue

        mapping[firebase_id] = {
            "name": team_name,
            "nba_id": nba_id
        }

    print(f"Loaded team mapping: {len(mapping)} teams.")
    return mapping

def get_team_mapping():
    global TEAM_MAPPING
    if TEAM_MAPPING is None:
        TEAM_MAPPING = load_team_mapping()
    return TEAM_MAPPING

SEASON_STR = "2026-27"
SEASON_DF = None  # cache
SEASON_DF_LOADED_AT = None

def load_season_df_from_firestore(season: str = SEASON_STR):
    """Build the nba_api-shaped dataset from our canonical Firestore history."""
    start_year = int(season.split("-")[0])
    season_start = f"{start_year}-10-01"
    mapping = get_team_mapping()

    nba_list = nba_teams_static.get_teams()
    nba_meta = {int(t["id"]): t for t in nba_list}
    firebase_meta = {
        int(firebase_id): nba_meta.get(int(team["nba_id"]), {})
        for firebase_id, team in mapping.items()
    }

    docs = (
        db.collection("games_played")
        .where("game_date", ">=", season_start)
        .stream()
    )
    rows = []

    for doc in docs:
        game = doc.to_dict()
        try:
            home_fb = int(game["team_id_home"])
            away_fb = int(game["team_id_away"])
            home = firebase_meta[home_fb]
            away = firebase_meta[away_fb]
            game_date = pd.to_datetime(game["game_date"])
        except (KeyError, TypeError, ValueError):
            continue

        game_id = str(game.get("game_id") or doc.id)
        season_type = game.get("season_type", "Regular Season")

        def row(side, opponent, location):
            suffix = "home" if location == "home" else "away"
            matchup = (
                f'{side["abbreviation"]} vs. {opponent["abbreviation"]}'
                if location == "home"
                else f'{side["abbreviation"]} @ {opponent["abbreviation"]}'
            )
            return {
                "GAME_ID": game_id,
                "GAME_DATE": game_date,
                "SEASON_TYPE": season_type,
                "TEAM_ID": int(side["id"]),
                "TEAM_ABBREVIATION": side["abbreviation"],
                "MATCHUP": matchup,
                "WL": game.get(f"wl_{suffix}"),
                "PTS": game.get(f"pts_{suffix}", 0),
                "FGM": game.get(f"fgm_{suffix}", 0),
                "FGA": game.get(f"fga_{suffix}", 0),
                "FG3M": game.get(f"fg3m_{suffix}", 0),
                "FTA": game.get(f"fta_{suffix}", 0),
                "OREB": game.get(f"oreb_{suffix}", 0),
                "DREB": game.get(f"dreb_{suffix}", 0),
                "TOV": game.get(f"tov_{suffix}", 0),
            }

        rows.append(row(home, away, "home"))
        rows.append(row(away, home, "away"))

    if not rows:
        raise RuntimeError(f"No games_played data found for {season}")

    result = pd.DataFrame(rows).sort_values("GAME_DATE")
    team_count = result["TEAM_ID"].nunique()
    if team_count < 30:
        raise RuntimeError(
            f"games_played covers only {team_count}/30 teams for {season}"
        )

    # Seeing all 30 teams is not enough: a partial daily import can contain
    # one or two games per team and produce records such as 0-1 in December.
    # Require a reasonable median number of games for the point in the season;
    # otherwise load the complete ESPN season history below.
    season_tipoff = datetime(start_year, 10, 20).date()
    elapsed_days = max(0, (datetime.utcnow().date() - season_tipoff).days)
    minimum_median_games = min(10, max(1, elapsed_days // 7))
    games_per_team = result.groupby("TEAM_ID")["GAME_ID"].nunique()
    median_games = float(games_per_team.median())
    if median_games < minimum_median_games:
        raise RuntimeError(
            "games_played history is incomplete: "
            f"median={median_games:.1f}, required={minimum_median_games}"
        )
    print(f"Loaded {len(result) // 2} games for {season} from Firestore.")
    return result


def load_season_df_from_espn(season: str = SEASON_STR):
    """Current-season fallback when games_played has not been backfilled yet."""
    start_year = int(season.split("-")[0])
    start = datetime(start_year, 10, 1)
    end = datetime.utcnow()
    nba_by_name = {t["full_name"]: t for t in nba_teams_static.get_teams()}
    aliases = {"LA Clippers": "Los Angeles Clippers"}
    rows = []

    days = [
        start + timedelta(days=offset)
        for offset in range((end.date() - start.date()).days + 1)
    ]

    def fetch_day(day):
        response = requests.get(
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
            params={"dates": day.strftime("%Y%m%d"), "limit": 100},
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=20,
        )
        response.raise_for_status()
        return day, response.json().get("events", [])

    daily_events = []
    with ThreadPoolExecutor(max_workers=12) as executor:
        futures = [executor.submit(fetch_day, day) for day in days]
        for future in as_completed(futures):
            day, events = future.result()
            daily_events.append((day, events))

    for _, events in sorted(daily_events, key=lambda item: item[0]):
        for event in events:
            status = (event.get("status") or {}).get("type") or {}
            if not status.get("completed"):
                continue
            competition = (event.get("competitions") or [{}])[0]
            competitors = competition.get("competitors") or []
            home = next((x for x in competitors if x.get("homeAway") == "home"), None)
            away = next((x for x in competitors if x.get("homeAway") == "away"), None)
            if not home or not away:
                continue

            def meta(competitor):
                name = competitor["team"]["displayName"]
                return nba_by_name.get(aliases.get(name, name))

            home_meta, away_meta = meta(home), meta(away)
            if not home_meta or not away_meta:
                continue

            def stats(competitor):
                values = {
                    item["name"]: float(item.get("value", item.get("displayValue", 0)) or 0)
                    for item in competitor.get("statistics", [])
                    if str(item.get("displayValue", "")).replace(".", "", 1).isdigit()
                }
                rebounds = values.get("rebounds", 0)
                return {
                    "PTS": float(competitor.get("score") or values.get("points", 0)),
                    "FGM": values.get("fieldGoalsMade", 0),
                    "FGA": values.get("fieldGoalsAttempted", 0),
                    "FG3M": values.get("threePointFieldGoalsMade", 0),
                    "FTA": values.get("freeThrowsAttempted", 0),
                    # The scoreboard omits the split; this approximation is only
                    # used until games_played is backfilled from full box scores.
                    "OREB": rebounds * 0.25,
                    "DREB": rebounds * 0.75,
                    "TOV": values.get("turnovers", 12),
                }

            game_date = pd.to_datetime(event["date"])
            game_id = str(event["id"])

            def row(side, opponent, side_meta, opponent_meta, location):
                result = {
                    "GAME_ID": game_id,
                    "GAME_DATE": game_date,
                    "SEASON_TYPE": "Regular Season",
                    "TEAM_ID": int(side_meta["id"]),
                    "TEAM_ABBREVIATION": side_meta["abbreviation"],
                    "MATCHUP": (
                        f'{side_meta["abbreviation"]} vs. {opponent_meta["abbreviation"]}'
                        if location == "home"
                        else f'{side_meta["abbreviation"]} @ {opponent_meta["abbreviation"]}'
                    ),
                    "WL": "W" if float(side.get("score") or 0) > float(opponent.get("score") or 0) else "L",
                }
                result.update(stats(side))
                return result

            rows.append(row(home, away, home_meta, away_meta, "home"))
            rows.append(row(away, home, away_meta, home_meta, "away"))

    if not rows:
        raise RuntimeError(f"No completed ESPN games found for {season}")
    result = pd.DataFrame(rows).sort_values("GAME_DATE")
    print(f"Loaded {len(result) // 2} games for {season} from ESPN.")
    return result


def load_season_df(season: str = SEASON_STR, retries=3):
    try:
        return load_season_df_from_firestore(season)
    except Exception as exc:
        print(f"Firestore season data unavailable: {exc}")

    try:
        return load_season_df_from_espn(season)
    except Exception as exc:
        print(f"ESPN season data unavailable, falling back to NBA API: {exc}")

    for attempt in range(retries):
        try:
            df = leaguegamefinder.LeagueGameFinder(
                season_nullable=season,
                season_type_nullable="Regular Season",
                timeout=60  # zvýšit timeout
            ).get_data_frames()[0]
            df["GAME_DATE"] = pd.to_datetime(df["GAME_DATE"])
            return df[df["GAME_DATE"] < datetime.utcnow()]
        except Exception as e:
            print(f"Attempt {attempt+1} failed: {e}")
            time.sleep(5 * (attempt + 1))  # exponential backoff
    raise RuntimeError("Failed to load season data after retries")

def get_season_df(max_age_seconds=900):
    global SEASON_DF, SEASON_DF_LOADED_AT
    cache_expired = (
        SEASON_DF_LOADED_AT is None
        or (datetime.utcnow() - SEASON_DF_LOADED_AT).total_seconds() >= max_age_seconds
    )
    if SEASON_DF is None or cache_expired:
        SEASON_DF = load_season_df(SEASON_STR)
        SEASON_DF_LOADED_AT = datetime.utcnow()
    return SEASON_DF

def get_team_record(df, team_id):
    if "SEASON_TYPE" in df.columns:
        df_regular = df[df["SEASON_TYPE"] == "Regular Season"]
    else:
        df_regular = df
    
    team_games = df_regular[df_regular["TEAM_ID"] == team_id]

    if team_games.empty:
        return {"wins": 0, "losses": 0, "games": 0}

    wins = (team_games["WL"] == "W").sum()
    losses = (team_games["WL"] == "L").sum()
    total = wins + losses

    return {
        "wins": int(wins),
        "losses": int(losses),
        "games": int(total)
    }


def compute_team_features(df, team_id, opponent_id=None):
    team_games = df[df["TEAM_ID"] == team_id]
    if team_games.empty:
        print(f"No games for team {team_id}, using defaults.")
        return {
            "avg_points": 150.0,
            "season_win_pct": 0.5,
            "last5_win_pct": 0.5,
            "h2h_avg_points": 110.0,
        }

    avg_points = team_games["PTS"].mean()
    season_win_pct = (team_games["WL"] == "W").mean()

    last5 = team_games.sort_values("GAME_DATE").tail(5)
    last5_win_pct = (last5["WL"] == "W").mean()

    # Simple H2H: use ABBREVIATION
    if opponent_id is not None:
        opp_games = df[df["TEAM_ID"] == opponent_id]
        opp_abbrevs = opp_games["TEAM_ABBREVIATION"].unique()
        h2h = (
            team_games[team_games["MATCHUP"].str.contains(opp_abbrevs[0])]
            if len(opp_abbrevs)
            else pd.DataFrame()
        )
        h2h_avg_points = h2h["PTS"].mean() if not h2h.empty else avg_points
    else:
        h2h_avg_points = avg_points

    return {
        "avg_points": float(avg_points),
        "season_win_pct": float(season_win_pct),
        "last5_win_pct": float(last5_win_pct),
        "h2h_avg_points": float(h2h_avg_points),
    }


def build_feature_payload(df, home_id, away_id):
    home = compute_team_features(df, home_id, away_id)
    away = compute_team_features(df, away_id, home_id)

    return {
        "home_avg_points": home["avg_points"],
        "away_avg_points": away["avg_points"],
        "home_head_to_head_avg_points": home["h2h_avg_points"],
        "away_head_to_head_avg_points": away["h2h_avg_points"],
        "home_last_5_win_percentage": home["last5_win_pct"],
        "away_last_5_win_percentage": away["last5_win_pct"],
        "home_season_win_percentage": home["season_win_pct"],
        "away_season_win_percentage": away["season_win_pct"],
        "home_advantage": 1,
        "points_avg_diff": home["avg_points"] - away["avg_points"],
        "winrate_diff": home["season_win_pct"] - away["season_win_pct"],
    }

FEATURE_MEDIANS = None

def get_feature_medians():
    global FEATURE_MEDIANS
    if FEATURE_MEDIANS is None:
        FEATURE_MEDIANS = load_from_gcs("data/feature_medians.pkl")
    return FEATURE_MEDIANS

def apply_training_imputation(base_features: dict) -> dict:
    medians = get_feature_medians()
    for k, median in medians.items():
        v = base_features.get(k)
        if v is None or pd.isna(v):
            base_features[k] = float(median)
        else:
            base_features[k] = float(v)
    return base_features

def build_winning_percentage_payload(df, home_id, away_id):
    df = df.sort_values("GAME_DATE").copy()

    # Home / Away slices
    home_df = df[df["TEAM_ID"] == home_id].copy()
    away_df = df[df["TEAM_ID"] == away_id].copy()

    # =========================
    # AVG POINTS (expanding, shift)
    # =========================
    home_avg_points = home_df["PTS"].shift(1).expanding().mean().iloc[-1]
    away_avg_points = away_df["PTS"].shift(1).expanding().mean().iloc[-1]

    # =========================
    # LAST 5 WIN %
    # =========================
    home_last_5_win_percentage = (
        (home_df["WL"] == "W").astype(int).shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    )
    away_last_5_win_percentage = (
        (away_df["WL"] == "W").astype(int).shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    )

    # =========================
    # POSSESSIONS
    # =========================
    home_poss = home_df["FGA"] + 0.44 * home_df["FTA"] + home_df["TOV"]
    away_poss = away_df["FGA"] + 0.44 * away_df["FTA"] + away_df["TOV"]

    # =========================
    # OFF EFF L10
    # =========================
    home_off_eff = home_df["PTS"] / home_poss.replace(0, pd.NA)
    away_off_eff = away_df["PTS"] / away_poss.replace(0, pd.NA)

    home_off_eff_L10 = home_off_eff.shift(1).rolling(10, min_periods=1).mean().iloc[-1]
    away_off_eff_L10 = away_off_eff.shift(1).rolling(10, min_periods=1).mean().iloc[-1]

    # =========================
    # DEF EFF (points allowed, L5)
    # =========================
    home_def_efficiency = (
        away_df["PTS"].shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    )

    # =========================
    # TRUE SHOOTING L5
    # =========================
    home_TS = home_df["PTS"] / (2 * (home_df["FGA"] + 0.44 * home_df["FTA"])).replace(0, pd.NA)
    away_TS = away_df["PTS"] / (2 * (away_df["FGA"] + 0.44 * away_df["FTA"])).replace(0, pd.NA)

    home_TS_L5 = home_TS.shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    away_TS_L5 = away_TS.shift(1).rolling(5, min_periods=1).mean().iloc[-1]

    # =========================
    # eFG% L10
    # =========================
    home_eFG = (home_df["FGM"] + 0.5 * home_df["FG3M"]) / home_df["FGA"].replace(0, pd.NA)
    away_eFG = (away_df["FGM"] + 0.5 * away_df["FG3M"]) / away_df["FGA"].replace(0, pd.NA)

    home_eFG_L10 = home_eFG.shift(1).rolling(10, min_periods=1).mean().iloc[-1]
    away_eFG_L10 = away_eFG.shift(1).rolling(10, min_periods=1).mean().iloc[-1]

    # =========================
    # TOV RATE L5
    # =========================
    home_tov_rate_L5 = (home_df["TOV"] / home_poss).shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    away_tov_rate_L5 = (away_df["TOV"] / away_poss).shift(1).rolling(5, min_periods=1).mean().iloc[-1]

    # =========================
    # HEAD TO HEAD AVG POINTS
    # =========================
    away_abbrev = away_df["TEAM_ABBREVIATION"].iloc[-1]
    h2h = home_df[home_df["MATCHUP"].str.contains(away_abbrev, na=False)]

    home_head_to_head_avg_points = (
        h2h["PTS"].shift(1).expanding().mean().iloc[-1]
        if not h2h.empty
        else home_avg_points
    )
    
    home_abbrev = home_df["TEAM_ABBREVIATION"].iloc[-1]
    h2h_away = away_df[away_df["MATCHUP"].str.contains(home_abbrev, na=False)]

    away_head_to_head_avg_points = (
        h2h_away["PTS"].shift(1).expanding().mean().iloc[-1]
        if not h2h_away.empty
        else away_avg_points
    )
    
    home_season_win_percentage = (
    (home_df["WL"] == "W").astype(int).shift(1).expanding().mean().iloc[-1]
    )
    away_season_win_percentage = (
        (away_df["WL"] == "W").astype(int).shift(1).expanding().mean().iloc[-1]
    )

    # ===================================
    # ELO (recomputed inline, same logic)
    # ===================================

    game_df = df.copy()
    game_df = game_df.sort_values("GAME_DATE")

    home_games = game_df[game_df["MATCHUP"].str.contains("vs.")].copy()
    away_games = game_df[game_df["MATCHUP"].str.contains("@")].copy()

    home_games["game_id"] = home_games["GAME_ID"]
    away_games["game_id"] = away_games["GAME_ID"]

    games = home_games.merge(
        away_games,
        on="game_id",
        suffixes=("_home", "_away")
    )

    games = games.rename(columns={
        "TEAM_ID_home": "home_teamId",
        "TEAM_ID_away": "away_teamId",
        "WL_home": "home_WL",
        "GAME_DATE_home": "gameDate"
    })

    games["home_win"] = (games["home_WL"] == "W").astype(int)
    games = games.sort_values("gameDate").reset_index(drop=True)

    base_elo = 1500
    k = 20
    elo = {}

    games["home_elo"] = 0.0
    games["away_elo"] = 0.0

    for i, row in games.iterrows():
        h = row["home_teamId"]
        a = row["away_teamId"]

        elo.setdefault(h, base_elo)
        elo.setdefault(a, base_elo)

        # PRE-GAME ELO (important)
        games.at[i, "home_elo"] = elo[h]
        games.at[i, "away_elo"] = elo[a]

        expected_home = 1 / (1 + 10 ** ((elo[a] - elo[h]) / 400))
        actual_home = row["home_win"]

        elo[h] += k * (actual_home - expected_home)
        elo[a] -= k * (actual_home - expected_home)
    
    home_elo = elo.get(home_id, base_elo)
    away_elo = elo.get(away_id, base_elo)

    elo_diff = home_elo - away_elo

    # =========================
    # RETURN BASE FEATURES
    # =========================
    return {
        "elo_diff": elo_diff,
        "home_off_eff_L10": home_off_eff_L10,
        "away_off_eff_L10": away_off_eff_L10,
        "home_def_efficiency": home_def_efficiency,
        "home_TS_L5": home_TS_L5,
        "home_last_5_win_percentage": home_last_5_win_percentage,
        "away_TS_L5": away_TS_L5,
        "home_tov_rate_L5": home_tov_rate_L5,
        "home_eFG_L10": home_eFG_L10,
        "home_avg_points": home_avg_points,
        "away_eFG_L10": away_eFG_L10,
        "away_tov_rate_L5": away_tov_rate_L5,
        "home_head_to_head_avg_points": home_head_to_head_avg_points,
    }
    
def build_points_prediction_payload(df, home_id, away_id):
    """
    Build features for the points prediction model.
    Based on the features used in the quantile regression training.
    """
    df = df.sort_values("GAME_DATE").copy()
    
    # Home / Away slices
    home_df = df[df["TEAM_ID"] == home_id].copy()
    away_df = df[df["TEAM_ID"] == away_id].copy()
    
    # =========================
    # POSSESSIONS
    # =========================
    home_poss = home_df["FGA"] + 0.44 * home_df["FTA"] + home_df["TOV"]
    away_poss = away_df["FGA"] + 0.44 * away_df["FTA"] + away_df["TOV"]
    
    # =========================
    # PACE
    # =========================
    home_pace = home_df["FGA"] + home_df["TOV"] + 0.44 * home_df["FTA"]
    away_pace = away_df["FGA"] + away_df["TOV"] + 0.44 * away_df["FTA"]
    
    home_pace_avg = home_pace.shift(1).expanding().mean().iloc[-1]
    away_pace_avg = away_pace.shift(1).expanding().mean().iloc[-1]
    
    pace_sum = home_pace_avg + away_pace_avg
    
    home_pace_L5 = home_pace.shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    away_pace_L5 = away_pace.shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    
    pace_differential = home_pace_L5 - away_pace_L5
    
    # =========================
    # POINTS L3
    # =========================
    home_pts_L3 = home_df["PTS"].shift(1).rolling(3, min_periods=1).mean().iloc[-1]
    away_pts_L3 = away_df["PTS"].shift(1).rolling(3, min_periods=1).mean().iloc[-1]
    
    # =========================
    # ELO (same logic as in build_winning_percentage_payload)
    # =========================
    game_df = df.copy()
    game_df = game_df.sort_values("GAME_DATE")
    
    home_games = game_df[game_df["MATCHUP"].str.contains("vs.")].copy()
    away_games = game_df[game_df["MATCHUP"].str.contains("@")].copy()
    
    home_games["game_id"] = home_games["GAME_ID"]
    away_games["game_id"] = away_games["GAME_ID"]
    
    games = home_games.merge(away_games, on="game_id", suffixes=("_home", "_away"))
    games = games.rename(columns={
        "TEAM_ID_home": "home_teamId",
        "TEAM_ID_away": "away_teamId",
        "WL_home": "home_WL",
        "GAME_DATE_home": "gameDate"
    })
    
    games["home_win"] = (games["home_WL"] == "W").astype(int)
    games = games.sort_values("gameDate").reset_index(drop=True)
    
    base_elo = 1500
    k = 20
    elo = {}
    
    for i, row in games.iterrows():
        h, a = row["home_teamId"], row["away_teamId"]
        elo.setdefault(h, base_elo)
        elo.setdefault(a, base_elo)
        
        expected_home = 1 / (1 + 10 ** ((elo[a] - elo[h]) / 400))
        actual_home = row["home_win"]
        
        elo[h] += k * (actual_home - expected_home)
        elo[a] -= k * (actual_home - expected_home)
    
    home_elo = elo.get(home_id, base_elo)
    away_elo = elo.get(away_id, base_elo)
    
    # =========================
    # OFFENSIVE EFFICIENCY L10
    # =========================
    home_off_eff = home_df["PTS"] / home_poss.replace(0, pd.NA)
    away_off_eff = away_df["PTS"] / away_poss.replace(0, pd.NA)
    
    home_off_eff_L10 = home_off_eff.shift(1).rolling(10, min_periods=1).mean().iloc[-1]
    away_off_eff_L10 = away_off_eff.shift(1).rolling(10, min_periods=1).mean().iloc[-1]
    
    # =========================
    # TRUE SHOOTING L5
    # =========================
    home_TS = home_df["PTS"] / (2 * (home_df["FGA"] + 0.44 * home_df["FTA"])).replace(0, pd.NA)
    away_TS = away_df["PTS"] / (2 * (away_df["FGA"] + 0.44 * away_df["FTA"])).replace(0, pd.NA)
    
    home_TS_L5 = home_TS.shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    away_TS_L5 = away_TS.shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    
    # =========================
    # HEAD TO HEAD AVG POINTS
    # =========================
    away_abbrev = away_df["TEAM_ABBREVIATION"].iloc[-1]
    h2h = home_df[home_df["MATCHUP"].str.contains(away_abbrev, na=False)]
    
    home_avg_points = home_df["PTS"].shift(1).expanding().mean().iloc[-1]
    
    home_head_to_head_avg_points = (
        h2h["PTS"].shift(1).expanding().mean().iloc[-1]
        if not h2h.empty
        else home_avg_points
    )
    
    # =========================
    # MOMENTUM (last 3 games trend)
    # =========================
    home_momentum = (
        home_df["PTS"].shift(1).rolling(3, min_periods=2).apply(
            lambda vals: vals.iloc[-1] - vals.iloc[0] if len(vals) >= 2 else 0
        ).iloc[-1]
    )
    away_momentum = (
        away_df["PTS"].shift(1).rolling(3, min_periods=2).apply(
            lambda vals: vals.iloc[-1] - vals.iloc[0] if len(vals) >= 2 else 0
        ).iloc[-1]
    )
    
    # =========================
    # OFFENSIVE REBOUND RATE L5
    # =========================
    home_oreb_rate = home_df["OREB"] / (home_df["OREB"] + away_df["DREB"]).replace(0, pd.NA)
    away_oreb_rate = away_df["OREB"] / (away_df["OREB"] + home_df["DREB"]).replace(0, pd.NA)
    
    home_oreb_rate_L5 = home_oreb_rate.shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    away_oreb_rate_L5 = away_oreb_rate.shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    
    # =========================
    # TURNOVER RATE L5
    # =========================
    home_tov_rate = home_df["TOV"] / home_poss.replace(0, pd.NA)
    away_tov_rate = away_df["TOV"] / away_poss.replace(0, pd.NA)
    
    home_tov_rate_L5 = home_tov_rate.shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    away_tov_rate_L5 = away_tov_rate.shift(1).rolling(5, min_periods=1).mean().iloc[-1]
    
    # =========================
    # RETURN FEATURES
    # =========================
    return {
        "pace_sum": pace_sum,
        "home_pts_L3": home_pts_L3,
        "away_pts_L3": away_pts_L3,
        "home_elo": home_elo,
        "away_elo": away_elo,
        "home_off_eff_L10": home_off_eff_L10,
        "away_off_eff_L10": away_off_eff_L10,
        "home_TS_L5": home_TS_L5,
        "away_TS_L5": away_TS_L5,
        "home_head_to_head_avg_points": home_head_to_head_avg_points,
        "home_pace_L5": home_pace_L5,
        "away_pace_L5": away_pace_L5,
        "pace_differential": pace_differential,
        "home_momentum": home_momentum,
        "away_momentum": away_momentum,
        "home_oreb_rate_L5": home_oreb_rate_L5,
        "away_oreb_rate_L5": away_oreb_rate_L5,
        "home_tov_rate_L5": home_tov_rate_L5,
        "away_tov_rate_L5": away_tov_rate_L5,
    }

    
def get_recent_form_text(df, team_id, n=5):
    games = (
        df[df["TEAM_ID"] == team_id]
        .sort_values("GAME_DATE")
        .tail(n)
    )

    if games.empty:
        return None

    game_count = len(games)
    wins = int((games["WL"] == "W").sum())
    losses = int((games["WL"] == "L").sum())

    if wins == game_count and game_count >= 2:
        return f"are riding a {game_count}-game winning streak"
    if losses == game_count and game_count >= 2:
        return f"have dropped their last {game_count} games"

    if game_count >= 4 and wins >= game_count - 1:
        return f"have been in strong form recently ({wins}-{losses} in their last {game_count})"
    if game_count >= 4 and wins <= 1:
        return f"have struggled lately ({wins}-{losses} in their last {game_count})"

    return f"have gone {wins}-{losses} over their last {game_count} games"

def get_last_game_summary(df, team_id):
    games = (
        df[df["TEAM_ID"] == team_id]
        .sort_values("GAME_DATE")
    )

    if games.empty:
        return None

    last = games.iloc[-1]

    opponent = last["MATCHUP"].replace("vs.", "").replace("@", "").strip()
    wl = last["WL"]

    if wl == "W":
        return f"won their latest completed game against {opponent}"
    else:
        return f"lost their latest completed game to {opponent}"


def completed_games_before(df, start_time):
    """Keep summaries and features anchored to results known before this game."""
    if not isinstance(start_time, datetime):
        return df

    cutoff = pd.Timestamp(start_time).tz_localize(None).normalize()
    game_dates = pd.to_datetime(df["GAME_DATE"], errors="coerce").dt.tz_localize(None)
    return df[game_dates < cutoff]


def build_injury_context(injuries, side, limit=1):
    if not isinstance(injuries, dict) or not injuries.get("available"):
        return None

    players = injuries.get(side, [])
    if not players:
        return None

    status_priority = {"out": 0, "doubtful": 1, "questionable": 2, "probable": 3}
    useful_players = []
    for player in players:
        reason = str(player.get("reason") or "").strip()
        compact_reason = re.sub(r"[^a-z]", "", reason.lower())
        if "gleague" in compact_reason and (
            "assignment" in compact_reason or "twoway" in compact_reason
        ):
            continue
        # The main preview should only call out a genuinely important absence,
        # currently defined as the first player at a position on the live ESPN
        # depth chart. The full injury card still shows every verified player.
        if player.get("isKeyPlayer") is not True:
            continue
        useful_players.append(player)

    useful_players.sort(
        key=lambda player: status_priority.get(
            str(player.get("status") or "").strip().lower(), 99
        )
    )

    items = []
    for player in useful_players[:limit]:
        name = str(player.get("playerName") or "").strip()
        status = str(player.get("status") or "").strip()
        reason = str(player.get("reason") or "").strip()
        if not name or not status:
            continue
        detail = f"{name}: {status}"
        if reason:
            detail += f" ({reason})"
        items.append(detail)

    return "; ".join(items) or None


def clean_generated_summary(text):
    text = str(text or "").strip()
    text = re.sub(r"^```(?:text)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    text = text.strip()

    quote_pairs = [("\"", "\""), ("“", "”"), ("'", "'")]
    changed = True
    while changed and len(text) >= 2:
        changed = False
        for opening, closing in quote_pairs:
            if text.startswith(opening) and text.endswith(closing):
                text = text[len(opening):-len(closing)].strip()
                changed = True
                break

    text = text.replace('""', '"')
    return re.sub(r"\s+", " ", text).strip()


def unsupported_summary_reason(
    text, is_playoff, has_injury_context, injury_contexts=None
):
    lowered = text.lower()
    if not is_playoff and (
        any(word in lowered for word in ("playoff", "postseason", "elimination"))
        or re.search(r"\bgame\s+[1-7]\b", lowered)
    ):
        return "The game is regular season, but the draft added playoff language."

    if not has_injury_context and any(
        word in lowered
        for word in (
            "injur", "sidelined", "absence", "absent", "unavailable",
            "availability", "healthy", "health status",
        )
    ):
        return "No injury data was supplied, but the draft added an availability claim."

    mentioned_players = []
    for context in injury_contexts or []:
        for item in str(context or "").split(";"):
            match = re.match(r"\s*([^:]+):\s*([A-Za-z]+)", item)
            if not match:
                continue
            player_name, status = match.groups()
            if player_name.lower() not in lowered:
                continue
            mentioned_players.append(player_name.strip())
            if not re.search(rf"\b{re.escape(status.lower())}\b", lowered):
                return (
                    f"The draft named {player_name.strip()} without the exact "
                    f"reported status {status}."
                )

    if len(mentioned_players) > 2:
        return "The draft named more than two injured players; keep only the most relevant one or two."

    return None


def preview_style_for_game(game_id):
    styles = [
        "Start with a simple matchup observation, then add the sharpest recent-form contrast.",
        "Lead with the most interesting recent trend and work the home team into the sentence naturally.",
        "Lead with one concrete latest-result or availability note when it genuinely matters.",
        "Briefly contrast where the two teams are right now, without hype or a rhetorical question.",
        "Describe how the game might feel, then back that up with one relevant team fact.",
    ]
    digest = hashlib.sha256(str(game_id).encode("utf-8")).digest()
    return styles[digest[0] % len(styles)]


def casual_team_name(full_name):
    special_names = {
        "Golden State Warriors": "Warriors",
        "Los Angeles Clippers": "Clippers",
        "LA Clippers": "Clippers",
        "Los Angeles Lakers": "Lakers",
        "New York Knicks": "Knicks",
        "Oklahoma City Thunder": "Thunder",
        "Portland Trail Blazers": "Trail Blazers",
        "San Antonio Spurs": "Spurs",
        "Philadelphia 76ers": "Sixers",
    }
    return special_names.get(full_name, str(full_name).split()[-1])

def classify_match_context(win_home_pct, margin, ot_pct):
    # Favorite strength
    if win_home_pct >= 72:
        favorite = "clear"
    elif win_home_pct >= 60:
        favorite = "moderate"
    elif win_home_pct >= 52:
        favorite = "slight"
    else:
        favorite = "uncertain"

    # Game type
    if abs(margin) <= 3:
        game_type = "very tight"
    elif abs(margin) <= 7:
        game_type = "competitive"
    else:
        game_type = "potentially one-sided"

    # OT likelihood
    if ot_pct >= 18:
        ot_note = "with a real chance of overtime"
    elif ot_pct >= 10:
        ot_note = "where overtime is not out of the question"
    else:
        ot_note = "unlikely to require overtime"

    return favorite, game_type, ot_note

# TODO v budoucnosti to u playoff delat tak ze se pro playoff zobrazi summary az po tom co se dohraje nejnovejsi zapas. Napr kdyz se hraje jeste Game 2 a v appce je uz zobrazen Game 3 tak jeste nezobrazcovat ten game 3
def generate_prediction_summary(
    api_key,
    home_name,
    away_name,
    win_home,
    win_away,
    margin,
    home_min,
    home_max,
    away_min,
    away_max,
    ot_prob,
    home_form=None,
    away_form=None,
    home_last_game=None,
    away_last_game=None,
    playoff_round=None,
    series_text=None,
    is_playoff=False,
    home_injuries=None,
    away_injuries=None,
    game_id=None,
    recent_previews=None,
):
    client = OpenAI(api_key=api_key)

    favorite, game_type, ot_note = classify_match_context(
        win_home, margin, ot_prob
    )

    if is_playoff and series_text:
        playoff_context = f"{playoff_round}, {series_text}"
    elif is_playoff:
        playoff_context = f"{playoff_round}"
    else:
        playoff_context = ""

    style_direction = preview_style_for_game(game_id)
    home_short = casual_team_name(home_name)
    away_short = casual_team_name(away_name)
    recent_preview_context = "\n".join(
        f"- {preview}" for preview in (recent_previews or [])[-4:]
    ) or "- none"

    prompt = f"""
Write a natural, relaxed NBA game preview in 2–3 short sentences.

Tone:
- Sound like a knowledgeable basketball fan giving a quick, calm preview to a friend.
- Keep it conversational and easy to read, not like a press release, betting article, or dramatic TV promo.
- Use natural basketball language and contractions where they fit.
- Prefer the short team names supplied below after identifying the matchup. Full franchise names do not need to be repeated.
- Avoid generic hype and empty phrases.
- Vary sentence structure and wording; do not fall back to a fixed preview template.
- Do not reuse the opening structure or conspicuous phrases from the recent previews listed below.
- Avoid stock preview language such as: looking to, aim to, seeking to, bounce back, build momentum, find their footing, what promises to be, expect a, and riding high.
- Do not mention AI, models, probabilities, percentages, or predictions.
- Do not mention the date or words like tonight.
- Do not use these phrases: gear up, you can bet, intriguing clash, nail-biter, stakes, meanwhile, crucial victory, test of resolve, spirited contest, battle on the hardwood.
- Do not wrap the answer in quotation marks and do not use markdown.

Important accuracy rules:
- Never invent playoff context.
- This game is a playoff game only when "Is playoff game" is true.
- If "Is playoff game" is false, never use playoff, postseason, series, elimination, or Game-number language.
- If playoff context is provided, use it exactly and do not infer anything beyond it.
- Do not say Game 1 unless the playoff context says Game 1.
- Treat injury information as a reported status, not a medical conclusion.
- The supplied injury fields contain starters/key players only. Mention at most one such player per team, and only when that absence materially changes the matchup. Explicitly write the exact reported status (for example, "Cameron Boozer is Out").
- Mention injuries only when a listed status creates a useful basketball storyline; prioritize Out, Doubtful, then Questionable.
- When both reported-injury fields say "none supplied", do not mention injuries, health, availability, absences, depth, or players being sidelined.
- Never invent a player, status, result, streak, or score.
- Allowed numbers: playoff series record, game number, and recent form record only.
- Do not include score ranges, exact win probabilities, or model outputs.

Content selection:
- If this is a playoff game, the first sentence must include: "{playoff_context}".
- Mention who hosts whom.
- Use only the two or three strongest supporting facts. Do not mechanically mention every field.
- It is enough to discuss one team's latest result when that is the stronger storyline.
- Translate the supplied edge and game-flow classifications into natural basketball language.
- {style_direction}

Data:
Home team: {home_name}
Away team: {away_name}
Preferred home name: {home_short}
Preferred away name: {away_short}
Is playoff game: {is_playoff}
Playoff context: {playoff_context}
Home edge: {favorite}
Game type: {game_type}
Overtime note: {ot_note}
Home recent form: {home_form or "have shown mixed recent form"}
Away recent form: {away_form or "have shown mixed recent form"}
Home last game: {home_last_game or "looking to build momentum"}
Away last game: {away_last_game or "aiming to respond after their previous outing"}
Home reported injuries: {home_injuries or "none supplied"}
Away reported injuries: {away_injuries or "none supplied"}

Recent previews for other games (use only as a do-not-copy list):
{recent_preview_context}

Return only the preview text.
"""

    messages = [
        {
            "role": "system",
            "content": (
                "You write accurate, varied, concise NBA app previews from supplied facts only. "
                "Regular-season games must never be described as playoff games."
            ),
        },
        {"role": "user", "content": prompt},
    ]

    for attempt in range(2):
        result = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=messages,
            max_tokens=140,
            temperature=0.9 if attempt == 0 else 0.6,
        )
        summary = clean_generated_summary(result.choices[0].message.content)
        reason = unsupported_summary_reason(
            summary,
            is_playoff=is_playoff,
            has_injury_context=bool(home_injuries or away_injuries),
            injury_contexts=(home_injuries, away_injuries),
        )
        if not reason:
            return summary

        messages.extend([
            {"role": "assistant", "content": summary},
            {
                "role": "user",
                "content": f"Rewrite the preview. {reason} Use only the supplied facts.",
            },
        ])

    return summary

def boosted_confidence(win_prob: float, floor: float = 0.12, gamma: float = 0.60) -> float:
    p = max(win_prob, 1.0 - win_prob)          # 0.5..1.0
    base = (p - 0.5) / 0.5                     # 0..1
    boosted = base ** gamma                    # boost pro malé base, když gamma < 1
    return min(1.0, max(0.0, floor + (1.0 - floor) * boosted))


@functions_framework.http
def predict_games(request):
    today = datetime.utcnow()
    two_days_ahead = today + timedelta(days=2)

    # Always start an invocation with the latest completed games. Cloud
    # instances can stay warm across schedule updates, so a process-level cache
    # must not make the written preview lag behind the real latest result.
    season_df = get_season_df(max_age_seconds=0)

    team_mapping = get_team_mapping()

    games = (
        db.collection("games_schedule")
        .where("startTime", ">=", today)
        .where("startTime", "<=", two_days_ahead)
        .stream()
    )

    recent_previews = []

    for doc in games:
        game = doc.to_dict()
        game_id = str(game.get("gameId") or doc.id)

        try:
            home_firebase_id = int(game["teams"]["homeId"])
            away_firebase_id = int(game["teams"]["awayId"])
        except Exception:
            print(f"Invalid team data in game {game_id}, skipping.")
            continue

        if home_firebase_id not in team_mapping or away_firebase_id not in team_mapping:
            print(f"Missing mapping for teams in game {game_id}, skipping.")
            continue

        # convert to NBA TEAM_ID
        home_id = team_mapping[home_firebase_id]["nba_id"]
        away_id = team_mapping[away_firebase_id]["nba_id"]

        game_history = completed_games_before(season_df, game.get("startTime"))

        home_form = get_recent_form_text(game_history, home_id, n=5)
        away_form = get_recent_form_text(game_history, away_id, n=5)

        home_last_game = get_last_game_summary(game_history, home_id)
        away_last_game = get_last_game_summary(game_history, away_id)
        
        home_record = get_team_record(season_df, home_id)
        away_record = get_team_record(season_df, away_id)

        # features from NBA API
        base_features = build_feature_payload(season_df, home_id, away_id)
        
        build_winning_percentage_features = build_winning_percentage_payload(season_df, home_id, away_id)
        build_winning_percentage_features = apply_training_imputation(build_winning_percentage_features)
        
        build_points_features = build_points_prediction_payload(season_df, home_id, away_id)
        build_points_features = apply_training_imputation(build_points_features)
        
        # build model inputs
        features_winprob = pd.DataFrame([{
            k: build_winning_percentage_features[k] for k in [
                'elo_diff',
                'home_off_eff_L10',
                'away_off_eff_L10', 
                'home_def_efficiency',
                'home_TS_L5',
                'home_last_5_win_percentage',
                'away_TS_L5',
                'home_tov_rate_L5',
                'home_eFG_L10',
                'home_avg_points',
                'away_eFG_L10',
                'away_tov_rate_L5',
                'home_head_to_head_avg_points'
            ]
        }])

        features_points = pd.DataFrame([{
            k: build_points_features[k] for k in [
                'pace_sum',
                'home_pts_L3',
                'away_pts_L3',
                'home_elo',
                'away_elo',
                'home_off_eff_L10',
                'away_off_eff_L10',
                'home_TS_L5',
                'away_TS_L5',
                'home_head_to_head_avg_points',
                'home_pace_L5',
                'away_pace_L5',
                'pace_differential',
                'home_momentum',
                'away_momentum',
                'home_oreb_rate_L5',
                'away_oreb_rate_L5',
                'home_tov_rate_L5',
                'away_tov_rate_L5',
            ]
        }])

        features_margin = pd.DataFrame([{
            k: base_features[k] for k in [
                "home_avg_points",
                "away_avg_points",
                "points_avg_diff",
                "winrate_diff",
                "home_head_to_head_avg_points",
                "away_head_to_head_avg_points",
                "home_last_5_win_percentage",
                "away_last_5_win_percentage",
                "home_season_win_percentage",
                "away_season_win_percentage",
                "home_advantage",
            ]
        }])

        features_ot = pd.DataFrame([{
            k: base_features[k] for k in [
                "home_avg_points",
                "away_avg_points",
                "home_head_to_head_avg_points",
                "away_head_to_head_avg_points",
                "home_last_5_win_percentage",
                "away_last_5_win_percentage",
                "home_advantage",
            ]
        }])

        # predictions
        win_prob = models["win_prob"].predict_proba(features_winprob)[0, 1]

        features_points_scaled = scalers["points_range"].transform(features_points)
        
        home_min = models["home_q25"].predict(features_points_scaled)[0]
        home_median = models["home_q50"].predict(features_points_scaled)[0]
        home_max = models["home_q75"].predict(features_points_scaled)[0]
        
        away_min = models["away_q25"].predict(features_points_scaled)[0]
        away_median = models["away_q50"].predict(features_points_scaled)[0]
        away_max = models["away_q75"].predict(features_points_scaled)[0]

        # Calculate margin as difference between median predictions
        # margin = home_median - away_median

        margin = models["margin"].predict(
            scalers["margin"].transform(features_margin)
        )[0]

        ot_prob = models["ot"].predict_proba(
            scalers["ot"].transform(features_ot)
        )[0, 1]
                
        fav_is_home = win_prob >= 0.5
        fav_team_id = home_firebase_id if fav_is_home else away_firebase_id

        margin_raw = float(margin)
        margin_value = abs(margin_raw)
        
        api_key = get_openai_key()

        # Required names
        home_name = team_mapping[home_firebase_id]["name"]
        away_name = team_mapping[away_firebase_id]["name"]

        # Convert predictions to percentages
        win_home_pct = win_prob * 100
        win_away_pct = (1 - win_prob) * 100
        ot_pct = ot_prob * 100
        
        confidence_raw = max(win_prob, 1 - win_prob)  # 0.5..1.0
        confidence = (((confidence_raw - 0.5) / 0.5) + 0.20) # 0.0..1.0
        
        
        if fav_is_home:
            # zajisti home_median > away_median
            if away_median >= home_median:
                adj = (away_median - home_median) + 2
                home_min += adj; home_median += adj; home_max += adj

            # zajisti home_max > away_max (pokud chceš)
            if away_max >= home_max:
                adj = (away_max - home_max) + 2
                home_min += adj; home_median += adj; home_max += adj
        else:
            if home_median >= away_median:
                adj = (home_median - away_median) + 2
                away_min += adj; away_median += adj; away_max += adj

            if home_max >= away_max:
                adj = (home_max - away_max) + 2
                away_min += adj; away_median += adj; away_max += adj

        is_playoff = game.get("seasonType") == "Playoffs"
        playoff_round = game.get("playoffRound") if is_playoff else None
        series = game.get("series")
        series_str = None

        if is_playoff and playoff_round and series:
            hw = int(series.get("homeWins", 0) or 0)
            aw = int(series.get("awayWins", 0) or 0)
            gn = int(series.get("gameNumber", 0) or 0)
            current_game = gn + 1

            if hw == 0 and aw == 0 and current_game == 1:
                series_str = f"Game {current_game}"
            elif hw == aw:
                series_str = f"Series tied {hw}-{aw}, Game {current_game}"
            elif hw > aw:
                series_str = f"{home_name} lead {hw}-{aw}, Game {current_game}"
            else:
                series_str = f"{away_name} lead {aw}-{hw}, Game {current_game}"

        injury_payload = game.get("injuries") or {}
        home_injury_context = build_injury_context(injury_payload, "home")
        away_injury_context = build_injury_context(injury_payload, "away")

        prediction_summary = generate_prediction_summary(
            api_key,
            home_name,
            away_name,
            win_home_pct,
            win_away_pct,
            margin,
            home_min,
            home_max,
            away_min,
            away_max,
            ot_pct,
            home_form=home_form,
            away_form=away_form,
            home_last_game=home_last_game,
            away_last_game=away_last_game,
            playoff_round=playoff_round,
            series_text=series_str,
            is_playoff=is_playoff,
            home_injuries=home_injury_context,
            away_injuries=away_injury_context,
            game_id=game_id,
            recent_previews=recent_previews,
        )
        recent_previews.append(prediction_summary)

        # form_summary = generate_form_summary(
        #     api_key,
        #     home_name, away_name,
        #     home_record, away_record
        # )

        # save back to Firestore
        
        db.collection("games_schedule").document(game_id).set({
            "predictions": {
                "winProbability": {"home": float(win_prob), "away": float(1 - win_prob)},
                "confidence": float(confidence),
                "pointsRange": {
                    "home": {"min": float(home_min), "max": float(home_max)},
                    "away": {"min": float(away_min), "max": float(away_max)},
                },
                "expectedMargin": {
                    "teamId": fav_team_id,
                    "value": abs(margin_value)
                },
                "overtimeProbability": float(ot_prob),
            },
            "summary": {
                "prediction": prediction_summary
                # "currentForm": form_summary
            },
            "home_record": home_record,
            "away_record": away_record,
            "updatedAt": firestore.SERVER_TIMESTAMP
        }, merge=True)
        
        print(f"Updated predictions for game {game_id}")

    return ("Predictions updated successfully!", 200)
