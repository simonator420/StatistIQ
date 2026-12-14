"""
Cloud Functions: update_games + update_schedule
Používá NBA CDN (cdn.nba.com) místo stats.nba.com — CDN neblokuje GCP IP.
"""

import functions_framework
import pandas as pd
import requests
import os
import time
from datetime import datetime, timedelta, timezone
import firebase_admin
from firebase_admin import firestore
import re
import io
import pdfplumber
from bs4 import BeautifulSoup
from urllib.parse import urljoin

# ── Firebase init ──────────────────────────────────────────────────────────────
if not firebase_admin._apps:
    # Cloud Functions supplies Application Default Credentials through its
    # runtime service account. Local runs can use GOOGLE_APPLICATION_CREDENTIALS.
    firebase_admin.initialize_app()
db = firestore.client()

# ── Team mapping z CSV ─────────────────────────────────────────────────────────
base_dir = os.path.dirname(__file__)
team_ids_path = os.path.join(base_dir, "team_ids.csv")
team_ids_df = pd.read_csv(team_ids_path)
TEAM_IDS = dict(zip(team_ids_df["Team"], team_ids_df["ID"]))  # name → firebase_id
FIREBASE_ID_TO_TEAM = {int(v): k for k, v in TEAM_IDS.items()}  # firebase_id → name

# NBA team ID → firebase_id (pro schedule)
# Budeme buildovat lazy při prvním použití
_NBA_TO_FIREBASE = None

CDN_BASE = "https://cdn.nba.com/static/json"
LOOKAHEAD_DAYS = 14

NBA_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nba.com/",
    "Origin": "https://www.nba.com",
    "Connection": "keep-alive",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
}

# ── HTTP helper ────────────────────────────────────────────────────────────────

def cdn_get(url: str, retries: int = 3) -> dict | None:
    for attempt in range(retries):
        try:
            resp = requests.get(url, headers=NBA_HEADERS, timeout=30)
            print(f"CDN status={resp.status_code}, url={url}")

            if resp.status_code != 200:
                print(f"CDN response preview: {resp.text[:500]}")

            resp.raise_for_status()
            return resp.json()

        except Exception as exc:
            print(f"  Pokus {attempt + 1} selhal ({url}): {exc}")
            if attempt < retries - 1:
                time.sleep(3 * (attempt + 1))

    return None

# ── Schedule helper (sdílený oběma funkcemi) ───────────────────────────────────

_SCHEDULE_CACHE = None

ESPN_SCOREBOARD_URL = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
)
ESPN_TEAMS_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams"
_ESPN_TEAM_IDS = None
_ESPN_ROSTER_HEADSHOTS = {}
_ESPN_TEAM_KEY_PLAYERS = {}


def player_name_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def get_player_headshot(team_name: str, player_name: str) -> str | None:
    """Resolve the current roster photo returned by ESPN's NBA roster feed."""
    global _ESPN_TEAM_IDS
    if _ESPN_TEAM_IDS is None:
        try:
            data = requests.get(
                ESPN_TEAMS_URL, params={"limit": 100},
                headers={"User-Agent": NBA_HEADERS["User-Agent"]}, timeout=20,
            ).json()
            entries = data["sports"][0]["leagues"][0]["teams"]
            _ESPN_TEAM_IDS = {
                entry["team"]["displayName"]: entry["team"]["id"] for entry in entries
            }
        except Exception as exc:
            print(f"Headshot team directory selhal: {exc}")
            _ESPN_TEAM_IDS = {}

    if team_name not in _ESPN_ROSTER_HEADSHOTS:
        roster = {}
        key_players = set()
        salaries = []
        team_id = _ESPN_TEAM_IDS.get(team_name)
        if team_id:
            try:
                url = f"{ESPN_TEAMS_URL}/{team_id}/roster"
                data = requests.get(
                    url, headers={"User-Agent": NBA_HEADERS["User-Agent"]}, timeout=20
                ).json()
                for athlete in data.get("athletes", []):
                    name = player_name_key(athlete.get("fullName"))
                    photo = (athlete.get("headshot") or {}).get("href")
                    if name and photo:
                        roster[name] = photo
                    salary = int((athlete.get("contract") or {}).get("salary") or 0)
                    if name and salary > 0:
                        salaries.append((salary, name))
            except Exception as exc:
                print(f"Headshot roster selhal pro {team_name}: {exc}")

            try:
                depth_url = f"{ESPN_TEAMS_URL}/{team_id}/depthcharts"
                depth_data = requests.get(
                    depth_url,
                    headers={"User-Agent": NBA_HEADERS["User-Agent"]},
                    timeout=20,
                ).json()
                for chart in depth_data.get("depthchart", []):
                    for position in (chart.get("positions") or {}).values():
                        athletes = position.get("athletes") or []
                        if athletes:
                            starter_name = player_name_key(
                                athletes[0].get("displayName")
                            )
                            if starter_name:
                                key_players.add(starter_name)
            except Exception as exc:
                print(f"Depth chart selhal pro {team_name}: {exc}")
        # Injured stars are sometimes moved to the bottom of the live depth
        # chart. Include the five largest current contracts so a cornerstone
        # player is still treated as important while unavailable.
        key_players.update(name for _, name in sorted(salaries, reverse=True)[:5])
        _ESPN_ROSTER_HEADSHOTS[team_name] = roster
        _ESPN_TEAM_KEY_PLAYERS[team_name] = key_players

    return _ESPN_ROSTER_HEADSHOTS[team_name].get(player_name_key(player_name))


def is_key_player(team_name: str, player_name: str) -> bool:
    # Ensures roster, contract and depth-chart caches are populated.
    get_player_headshot(team_name, player_name)
    return player_name_key(player_name) in _ESPN_TEAM_KEY_PLAYERS.get(team_name, set())


def get_espn_schedule() -> list:
    """Fallback schedule used when the NBA CDN blocks the runtime IP."""
    from nba_api.stats.static import teams as nba_teams_static

    nba_by_name = {t["full_name"]: int(t["id"]) for t in nba_teams_static.get_teams()}
    name_aliases = {"LA Clippers": "Los Angeles Clippers"}
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=LOOKBACK_DAYS)
    end = today + timedelta(days=LOOKAHEAD_DAYS)
    games = []

    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        try:
            response = requests.get(
                ESPN_SCOREBOARD_URL,
                params={"dates": day.strftime("%Y%m%d"), "limit": 100},
                headers={"User-Agent": NBA_HEADERS["User-Agent"]},
                timeout=20,
            )
            response.raise_for_status()
            events = response.json().get("events", [])
        except Exception as exc:
            print(f"  ESPN fallback selhal pro {day}: {exc}")
            continue

        for event in events:
            competition = (event.get("competitions") or [{}])[0]
            competitors = competition.get("competitors") or []
            home = next((x for x in competitors if x.get("homeAway") == "home"), None)
            away = next((x for x in competitors if x.get("homeAway") == "away"), None)
            if not home or not away:
                continue

            home_name = name_aliases.get(home["team"]["displayName"], home["team"]["displayName"])
            away_name = name_aliases.get(away["team"]["displayName"], away["team"]["displayName"])
            home_id = nba_by_name.get(home_name)
            away_id = nba_by_name.get(away_name)
            if not home_id or not away_id:
                print(f"  ESPN: chybí NBA ID pro {away_name} @ {home_name}")
                continue

            status = (event.get("status") or {}).get("type") or {}
            state = status.get("state")
            venue = competition.get("venue") or {}
            address = venue.get("address") or {}
            start_time = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))

            games.append({
                "gameId": str(event["id"]),
                "gameDate": start_time.date().isoformat(),
                "startTimeUTC": start_time,
                "homeTeamId": home_id,
                "awayTeamId": away_id,
                "homeScore": int(home.get("score") or 0),
                "awayScore": int(away.get("score") or 0),
                "gameStatus": 3 if status.get("completed") else (2 if state == "in" else 1),
                "venue": venue.get("fullName", ""),
                "venueCity": address.get("city", ""),
            })

    print(f"ESPN fallback načten: {len(games)} zápasů.")
    return games

def get_season_schedule() -> list:
    """
    Stáhne celý rozvrh sezóny z CDN (jeden request).
    Vrátí list { gameId, gameDate (YYYY-MM-DD), startTimeUTC,
                 homeTeamId (NBA), awayTeamId (NBA), gameStatus }
    """
    global _SCHEDULE_CACHE
    if _SCHEDULE_CACHE is not None:
        return _SCHEDULE_CACHE

    data = cdn_get(f"{CDN_BASE}/staticData/scheduleLeagueV2.json")
    if not data:
        print("NBA CDN schedule není dostupný, používám ESPN fallback.")
        games = get_espn_schedule()
        _SCHEDULE_CACHE = games
        return games

    games = []
    for date_block in data.get("leagueSchedule", {}).get("gameDates", []):
        raw_date = date_block.get("gameDate", "")
        # formát je "04/12/2026 00:00:00" nebo "2026-04-12"
        try:
            if "/" in raw_date:
                date_str = datetime.strptime(raw_date[:10], "%m/%d/%Y").strftime("%Y-%m-%d")
            else:
                date_str = raw_date[:10]
        except Exception:
            continue

        for g in date_block.get("games", []):
            game_id = str(g.get("gameId") or g.get("game_id", ""))
            if not game_id:
                continue

            # Start time
            iso = g.get("gameDateTimeUTC", "") or g.get("gameDateTimeEst", "")
            try:
                start_utc = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            except Exception:
                start_utc = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)

            home_team = g.get("homeTeam", {}) or {}
            away_team = g.get("awayTeam", {}) or {}

            games.append({
                "gameId":       str(game_id).zfill(10),
                "gameDate":     date_str,
                "startTimeUTC": start_utc,

                "homeTeamId":   int(home_team.get("teamId", 0) or 0),
                "awayTeamId":   int(away_team.get("teamId", 0) or 0),

                "homeScore":    int(home_team.get("score", 0) or 0),
                "awayScore":    int(away_team.get("score", 0) or 0),

                "gameStatus":   int(g.get("gameStatus", 1) or 1),
                "venue":        g.get("arenaName", ""),
                "venueCity":    g.get("arenaCity", ""),
            })

    _SCHEDULE_CACHE = games
    print(f"Schedule načten: {len(games)} zápasů.")
    return games


def get_nba_to_firebase() -> dict:
    """
    Vrátí slovník {nba_team_id (int): firebase_id (int)}
    sestavený z TEAM_IDS (name→firebase) + schedule dat (name→nba_id).
    Protože CDN schedule používá NBA teamId přímo, potřebujeme mapping
    nba_id → firebase_id. Sestavíme ho přes nba_api static (pouze static,
    to neblokuje GCP) — nebo jednoduše přes schedule + TEAM_IDS.
    Použijeme nba_api.stats.static — to načítá lokální JSON, ne HTTP.
    """
    global _NBA_TO_FIREBASE
    if _NBA_TO_FIREBASE is not None:
        return _NBA_TO_FIREBASE

    from nba_api.stats.static import teams as nba_teams_static
    nba_list = nba_teams_static.get_teams()
    nba_by_name = {t["full_name"]: t["id"] for t in nba_list}

    mapping = {}
    for team_name, firebase_id in TEAM_IDS.items():
        nba_id = nba_by_name.get(team_name)
        if nba_id:
            mapping[int(nba_id)] = int(firebase_id)
        else:
            print(f"WARNING: '{team_name}' nenalezen v nba_api static.")

    _NBA_TO_FIREBASE = mapping
    print(f"NBA→Firebase mapping: {len(mapping)} týmů.")
    return mapping


def get_season_type_label(game_id: str) -> str:
    padded = game_id.zfill(10)
    return {
        "1": "Pre-Season",
        "2": "Regular Season",
        "3": "All-Star",
        "4": "Playoffs",
        "5": "Play-In",
    }.get(padded[2], "Regular Season")


def get_playoff_round_label(game_id: str) -> str | None:
    padded = game_id.zfill(10)
    if padded[2] != "4":
        return None
    return {
        "1": "First Round",
        "2": "Conference Semifinals",
        "3": "Conference Finals",
        "4": "NBA Finals",
    }.get(padded[7], None)
    
OFFICIAL_INJURY_PAGE = "https://official.nba.com/nba-injury-report-2026-27-season/"

INJURY_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://official.nba.com/",
    "Connection": "keep-alive",
}

TEAM_COMPACT_TO_FULL = {
    "AtlantaHawks": "Atlanta Hawks",
    "BostonCeltics": "Boston Celtics",
    "BrooklynNets": "Brooklyn Nets",
    "CharlotteHornets": "Charlotte Hornets",
    "ChicagoBulls": "Chicago Bulls",
    "ClevelandCavaliers": "Cleveland Cavaliers",
    "DallasMavericks": "Dallas Mavericks",
    "DenverNuggets": "Denver Nuggets",
    "DetroitPistons": "Detroit Pistons",
    "GoldenStateWarriors": "Golden State Warriors",
    "HoustonRockets": "Houston Rockets",
    "IndianaPacers": "Indiana Pacers",
    "LAClippers": "LA Clippers",
    "LosAngelesClippers": "LA Clippers",
    "LosAngelesLakers": "Los Angeles Lakers",
    "MemphisGrizzlies": "Memphis Grizzlies",
    "MiamiHeat": "Miami Heat",
    "MilwaukeeBucks": "Milwaukee Bucks",
    "MinnesotaTimberwolves": "Minnesota Timberwolves",
    "NewOrleansPelicans": "New Orleans Pelicans",
    "NewYorkKnicks": "New York Knicks",
    "OklahomaCityThunder": "Oklahoma City Thunder",
    "OrlandoMagic": "Orlando Magic",
    "Philadelphia76ers": "Philadelphia 76ers",
    "PhoenixSuns": "Phoenix Suns",
    "PortlandTrailBlazers": "Portland Trail Blazers",
    "SacramentoKings": "Sacramento Kings",
    "SanAntonioSpurs": "San Antonio Spurs",
    "TorontoRaptors": "Toronto Raptors",
    "UtahJazz": "Utah Jazz",
    "WashingtonWizards": "Washington Wizards",
}


def clean_injury_reason(reason: str) -> str:
    reason = str(reason or "")
    reason = reason.replace("Injury/Illness-", "")
    reason = reason.replace(";", " ")
    reason = re.sub(r"([a-z])([A-Z])", r"\1 \2", reason)
    reason = re.sub(r"(Right|Left)([A-Z])", r"\1 \2", reason)
    reason = re.sub(r"\s+", " ", reason).strip()
    return reason


def normalize_player_name(name: str) -> str:
    name = str(name or "").strip()

    if "," in name:
        last, first = name.split(",", 1)
        return f"{first.strip()} {last.strip()}"

    return name


def is_valid_injury_player_name(name: str) -> bool:
    """Reject PDF column/header fragments masquerading as player names."""
    name = str(name or "").strip()
    if not name or len(name) > 60:
        return False
    if re.search(r"\d|@|\(ET\)|\b(?:AM|PM)\b", name, re.IGNORECASE):
        return False
    if any(compact in name.replace(" ", "") for compact in TEAM_COMPACT_TO_FULL):
        return False
    return bool(re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ.'’\- ]+", name))


def is_administrative_injury_entry(reason: str) -> bool:
    compact = re.sub(r"[^a-z]", "", str(reason or "").lower())
    return "gleague" in compact and any(
        marker in compact for marker in ("assignment", "twoway")
    )


def compact_team_to_full(compact: str) -> str:
    return TEAM_COMPACT_TO_FULL.get(compact, compact)


def official_date_to_iso(date_str: str) -> str:
    try:
        return datetime.strptime(date_str, "%m/%d/%Y").strftime("%Y-%m-%d")
    except Exception:
        return ""


def get_response(url: str, label: str = "request"):
    try:
        print(f"Stahuji {label}: {url}")
        resp = requests.get(url, headers=INJURY_HEADERS, timeout=45)
        print(f"{label} status={resp.status_code}, size={len(resp.content)} bytes")

        if resp.status_code != 200:
            print(f"{label} response preview: {resp.text[:500]}")
            return None

        return resp

    except Exception as exc:
        print(f"Chyba při stahování {label}: {exc}")
        return None


def find_latest_injury_report_pdf() -> dict | None:
    resp = get_response(OFFICIAL_INJURY_PAGE, label="official injury page")
    if not resp:
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    pdf_links = []

    for a in soup.find_all("a", href=True):
        href = a["href"]
        text = a.get_text(" ", strip=True)

        if ".pdf" in href.lower() and "injury-report" in href.lower():
            pdf_links.append({
                "text": text,
                "url": urljoin(OFFICIAL_INJURY_PAGE, href),
            })

    if not pdf_links:
        print("Nenalezen žádný NBA injury report PDF.")
        return None

    latest = pdf_links[-1]

    print(f"Nejnovější injury report: {latest['text']} | {latest['url']}")
    return latest


def extract_pdf_text(pdf_bytes: bytes) -> str:
    pages_text = []

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        print(f"Injury PDF pages: {len(pdf.pages)}")

        for page in pdf.pages:
            pages_text.append(page.extract_text() or "")

    return "\n".join(pages_text)


def parse_official_injury_raw_text(raw_text: str) -> pd.DataFrame:
    lines = []

    for line in raw_text.splitlines():
        line = re.sub(r"\s+", " ", line).strip()

        if not line:
            continue
        if line.startswith("Injury Report:"):
            continue
        if line.startswith("GameDate GameTime"):
            continue
        if line.startswith("Page"):
            continue

        lines.append(line)

    rows = []

    current_game_date = ""
    current_game_time = ""
    current_matchup = ""
    current_team = ""
    pending_reason = ""
    last_row_idx = None

    status_regex = r"(Out|Doubtful|Questionable|Probable|Available)"

    for line in lines:
        if (
            line.startswith("Injury/Illness")
            or line.startswith("Return to Competition")
            or line.startswith("G League")
        ):
            pending_reason = line
            continue

        # pdfplumber can join the end of one row with the next game header at
        # a page/column break. Anchor on the embedded header and discard the
        # stale prefix so subsequent players inherit the correct team.
        embedded_header = re.search(
            r"(?:(\d{2}/\d{2}/\d{4})\s+)?(\d{2}:\d{2}\(ET\))\s+"
            r"([A-Z]{2,3}@[A-Z]{2,3})\s+([A-Za-z0-9]+)\s+(.+)$",
            line,
        )
        if embedded_header and embedded_header.start() > 0:
            if embedded_header.group(1):
                current_game_date = embedded_header.group(1)
            current_game_time = embedded_header.group(2)
            current_matchup = embedded_header.group(3)
            current_team = compact_team_to_full(embedded_header.group(4))
            line = f"{embedded_header.group(4)} {embedded_header.group(5)}"
            pending_reason = ""

        # Full row: date + time + matchup + team + player + status
        m = re.match(
            rf"^(\d{{2}}/\d{{2}}/\d{{4}})\s+(\d{{2}}:\d{{2}}\(ET\))\s+([A-Z]{{2,3}}@[A-Z]{{2,3}})\s+([A-Za-z0-9]+)\s+(.+?,.+?)\s+{status_regex}\s*(.*)$",
            line,
        )

        if m:
            current_game_date = m.group(1)
            current_game_time = m.group(2)
            current_matchup = m.group(3)
            current_team = compact_team_to_full(m.group(4))

            player = normalize_player_name(m.group(5))
            status = m.group(6)
            rest_reason = m.group(7).strip()

            reason_parts = []
            if pending_reason:
                reason_parts.append(pending_reason)
            if rest_reason:
                reason_parts.append(rest_reason)

            if not is_valid_injury_player_name(player):
                print(f"Injury parser odmítl neplatné jméno: {player}")
                pending_reason = ""
                continue

            rows.append({
                "gameDate": official_date_to_iso(current_game_date),
                "gameTime": current_game_time,
                "matchup": current_matchup,
                "team": current_team,
                "playerName": player,
                "status": status,
                "reason": clean_injury_reason(" ".join(reason_parts)),
            })

            last_row_idx = len(rows) - 1
            pending_reason = ""
            continue

        # New team without repeated date/time
        team_match = None

        for compact_team in sorted(TEAM_COMPACT_TO_FULL.keys(), key=len, reverse=True):
            if line.startswith(compact_team + " "):
                team_match = compact_team
                break

        if team_match:
            rest = line[len(team_match):].strip()
            m2 = re.match(rf"^(.+?,.+?)\s+{status_regex}\s*(.*)$", rest)

            if m2:
                current_team = compact_team_to_full(team_match)

                player = normalize_player_name(m2.group(1))
                status = m2.group(2)
                rest_reason = m2.group(3).strip()

                reason_parts = []
                if pending_reason:
                    reason_parts.append(pending_reason)
                if rest_reason:
                    reason_parts.append(rest_reason)

                if not is_valid_injury_player_name(player):
                    print(f"Injury parser odmítl neplatné jméno: {player}")
                    pending_reason = ""
                    continue

                rows.append({
                    "gameDate": official_date_to_iso(current_game_date),
                    "gameTime": current_game_time,
                    "matchup": current_matchup,
                    "team": current_team,
                    "playerName": player,
                    "status": status,
                    "reason": clean_injury_reason(" ".join(reason_parts)),
                })

                last_row_idx = len(rows) - 1
                pending_reason = ""
                continue

        # Same team, player/status only
        m3 = re.match(rf"^(.+?,.+?)\s+{status_regex}\s*(.*)$", line)

        if m3 and current_team:
            player = normalize_player_name(m3.group(1))
            status = m3.group(2)
            rest_reason = m3.group(3).strip()

            reason_parts = []
            if pending_reason:
                reason_parts.append(pending_reason)
            if rest_reason:
                reason_parts.append(rest_reason)

            if not is_valid_injury_player_name(player):
                print(f"Injury parser odmítl neplatné jméno: {player}")
                pending_reason = ""
                continue

            rows.append({
                "gameDate": official_date_to_iso(current_game_date),
                "gameTime": current_game_time,
                "matchup": current_matchup,
                "team": current_team,
                "playerName": player,
                "status": status,
                "reason": clean_injury_reason(" ".join(reason_parts)),
            })

            last_row_idx = len(rows) - 1
            pending_reason = ""
            continue

        # Continuation line for previous reason
        if last_row_idx is not None:
            old_reason = rows[last_row_idx]["reason"]
            rows[last_row_idx]["reason"] = clean_injury_reason(f"{old_reason} {line}")
        else:
            print(f"Injury parser nepřečetl řádek: {line}")

    df = pd.DataFrame(rows)

    if not df.empty:
        for col in ["gameDate", "gameTime", "matchup", "team", "playerName", "status", "reason"]:
            df[col] = df[col].astype(str).str.replace(r"\s+", " ", regex=True).str.strip()

    return df


def get_latest_official_injury_report() -> dict | None:
    latest_pdf = find_latest_injury_report_pdf()

    if not latest_pdf:
        return None

    pdf_resp = get_response(latest_pdf["url"], label="official injury PDF")

    if not pdf_resp:
        return None

    raw_text = extract_pdf_text(pdf_resp.content)
    df_report = parse_official_injury_raw_text(raw_text)

    print(f"Injury report parsed rows: {len(df_report)}")

    return {
        "label": latest_pdf["text"],
        "url": latest_pdf["url"],
        "df": df_report,
    }


def injury_rows_for_team_game(
    df_report: pd.DataFrame,
    team_name: str,
    game_date: str,
) -> list[dict]:
    if df_report is None or df_report.empty:
        return []

    sub = df_report[
        (df_report["team"].str.lower() == str(team_name).lower())
        & (df_report["gameDate"] == str(game_date))
    ].copy()

    if sub.empty:
        return []

    # Available nebereme jako injury problém pro zobrazení.
    sub = sub[
        ~sub["status"].str.contains("Available", case=False, na=False)
    ].copy()
    sub = sub[
        ~sub["reason"].apply(is_administrative_injury_entry)
    ].copy()

    status_priority = {
        "Out": 1,
        "Doubtful": 2,
        "Questionable": 3,
        "Probable": 4,
        "Available": 5,
    }

    def priority(status):
        for key, value in status_priority.items():
            if key.lower() in str(status).lower():
                return value
        return 99

    sub["priority"] = sub["status"].apply(priority)
    sub = sub.sort_values(["priority", "playerName"])

    injuries = []

    for _, r in sub.iterrows():
        photo_url = get_player_headshot(r["team"], r["playerName"])
        if not photo_url:
            print(
                f"Injury bez ověřené roster fotky přeskočena: "
                f"{r['team']} / {r['playerName']}"
            )
            continue
        injuries.append({
            "playerName": r["playerName"],
            "photoUrl": photo_url,
            "isKeyPlayer": is_key_player(r["team"], r["playerName"]),
            "status": r["status"],
            "reason": r["reason"],
            "team": r["team"],
            "gameDate": r["gameDate"],
            "gameTime": r["gameTime"],
            "matchup": r["matchup"],
        })

    return injuries


def summarize_injuries(team_name: str, injuries: list[dict], report_available: bool) -> str:
    if not report_available:
        return f"{team_name}: official injury report is not available yet for this game."

    if not injuries:
        return f"{team_name}: no major official injuries listed."

    parts = []

    for item in injuries[:5]:
        player = item.get("playerName", "")
        status = item.get("status", "")
        reason = item.get("reason", "")

        if reason:
            parts.append(f"{player} is listed as {status} ({reason}).")
        else:
            parts.append(f"{player} is listed as {status}.")

    return f"{team_name}: " + " ".join(parts)


def build_game_injury_payload(
    game_date: str,
    home_team_name: str,
    away_team_name: str,
    injury_report: dict | None,
) -> dict:
    if not injury_report or injury_report.get("df") is None:
        return {
            "available": False,
            "source": "official_nba_injury_report",
            "reportLabel": None,
            "reportUrl": None,
            "home": [],
            "away": [],
            "homeSummary": f"{home_team_name}: official injury report unavailable.",
            "awaySummary": f"{away_team_name}: official injury report unavailable.",
            "updatedAt": firestore.SERVER_TIMESTAMP,
        }

    df_report = injury_report["df"]

    report_has_this_date = (
        not df_report.empty
        and str(game_date) in set(df_report["gameDate"].astype(str))
    )

    home_injuries = injury_rows_for_team_game(df_report, home_team_name, game_date)
    away_injuries = injury_rows_for_team_game(df_report, away_team_name, game_date)

    return {
        "available": bool(report_has_this_date),
        "source": "official_nba_injury_report",
        "reportLabel": injury_report.get("label"),
        "reportUrl": injury_report.get("url"),
        "home": home_injuries,
        "away": away_injuries,
        "homeSummary": summarize_injuries(home_team_name, home_injuries, report_has_this_date),
        "awaySummary": summarize_injuries(away_team_name, away_injuries, report_has_this_date),
        "updatedAt": firestore.SERVER_TIMESTAMP,
    }

# ══════════════════════════════════════════════════════════════════════════════
# CLOUD FUNCTION 1: update_games
# Spouštěj každý den v ~09:00 UTC (po skončení nočních zápasů)
# ══════════════════════════════════════════════════════════════════════════════

def fetch_boxscore(game_id: str) -> dict | None:
    """
    Stáhne box score zápasu z CDN.
    https://cdn.nba.com/static/json/liveData/boxscore/boxscore_{gameId}.json
    """
    game_id_text = str(game_id)
    if len(game_id_text) == 10 and game_id_text.startswith("00"):
        url = f"{CDN_BASE}/liveData/boxscore/boxscore_{game_id_text}.json"
        result = cdn_get(url)
        if result:
            return result

    # ESPN event IDs are used by the schedule fallback. Convert ESPN's summary
    # payload to the small NBA-CDN shape consumed by the rest of this module.
    try:
        response = requests.get(
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary",
            params={"event": str(game_id)},
            headers={"User-Agent": NBA_HEADERS["User-Agent"]},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
        header = payload.get("header") or {}
        competition = (header.get("competitions") or [{}])[0]
        competitors = competition.get("competitors") or []
        score_by_team = {
            str(x.get("team", {}).get("id")): int(float(x.get("score") or 0))
            for x in competitors
        }
        side_by_team = {
            str(x.get("team", {}).get("id")): x.get("homeAway")
            for x in competitors
        }
        from nba_api.stats.static import teams as nba_teams_static
        nba_by_name = {
            t["full_name"]: int(t["id"])
            for t in nba_teams_static.get_teams()
        }
        aliases = {"LA Clippers": "Los Angeles Clippers"}

        def converted(team_block):
            team = team_block.get("team") or {}
            name = aliases.get(team.get("displayName"), team.get("displayName"))
            values = {
                item.get("name"): item.get("displayValue", "0")
                for item in team_block.get("statistics", [])
            }

            def pair(name):
                raw = str(values.get(name, "0-0"))
                left, _, right = raw.partition("-")
                return int(left or 0), int(right or 0)

            fgm, fga = pair("fieldGoalsMade-fieldGoalsAttempted")
            fg3m, fg3a = pair("threePointFieldGoalsMade-threePointFieldGoalsAttempted")
            ftm, fta = pair("freeThrowsMade-freeThrowsAttempted")
            team_key = str(team.get("id"))
            return {
                "teamId": nba_by_name.get(name, 0),
                "teamName": name,
                "statistics": {
                    "points": score_by_team.get(team_key, 0),
                    "fieldGoalsMade": fgm,
                    "fieldGoalsAttempted": fga,
                    "fieldGoalsPercentage": float(values.get("fieldGoalPct", 0) or 0),
                    "threePointersMade": fg3m,
                    "threePointersAttempted": fg3a,
                    "threePointersPercentage": float(values.get("threePointFieldGoalPct", 0) or 0),
                    "freeThrowsMade": ftm,
                    "freeThrowsAttempted": fta,
                    "freeThrowsPercentage": float(values.get("freeThrowPct", 0) or 0),
                    "reboundsOffensive": int(values.get("offensiveRebounds", 0) or 0),
                    "reboundsDefensive": int(values.get("defensiveRebounds", 0) or 0),
                    "reboundsTotal": int(values.get("totalRebounds", 0) or 0),
                    "assists": int(values.get("assists", 0) or 0),
                    "steals": int(values.get("steals", 0) or 0),
                    "blocks": int(values.get("blocks", 0) or 0),
                    "turnovers": int(values.get("totalTurnovers", values.get("turnovers", 0)) or 0),
                    "foulsPersonal": int(values.get("fouls", 0) or 0),
                    "plusMinusPoints": 0,
                },
                "side": side_by_team.get(team_key),
            }

        converted_teams = [converted(x) for x in (payload.get("boxscore") or {}).get("teams", [])]
        home = next((x for x in converted_teams if x.get("side") == "home"), None)
        away = next((x for x in converted_teams if x.get("side") == "away"), None)
        completed = ((header.get("competitions") or [{}])[0].get("status") or {}).get("type", {}).get("completed")
        if not home or not away:
            return None
        home.pop("side", None)
        away.pop("side", None)
        return {"game": {"gameStatus": 3 if completed else 1, "homeTeam": home, "awayTeam": away}}
    except Exception as exc:
        print(f"  ESPN boxscore pro {game_id} selhal: {exc}")
        return None

def get_playoff_winner_from_cdn(
    game_id: str,
    nba_to_firebase: dict,
) -> int | None:
    """
    Vrátí Firebase ID vítěze daného playoff zápasu přímo z NBA CDN boxscore.
    Nečte games_played.
    """
    gid = str(game_id).zfill(10)

    boxscore = fetch_boxscore(gid)
    if not boxscore:
        print(f"  Série {gid}: boxscore z CDN není dostupný.")
        return None

    game_data = boxscore.get("game", {}) or {}

    game_status = int(game_data.get("gameStatus", 0) or 0)
    if game_status != 3:
        print(f"  Série {gid}: zápas není dokončený, gameStatus={game_status}.")
        return None

    home = game_data.get("homeTeam", {}) or {}
    away = game_data.get("awayTeam", {}) or {}

    home_nba = int(home.get("teamId", 0) or 0)
    away_nba = int(away.get("teamId", 0) or 0)

    home_fb = nba_to_firebase.get(home_nba)
    away_fb = nba_to_firebase.get(away_nba)

    if home_fb is None or away_fb is None:
        print(
            f"  Série {gid}: chybí mapping "
            f"home_nba={home_nba}, away_nba={away_nba}"
        )
        return None

    home_stats = home.get("statistics", {}) or {}
    away_stats = away.get("statistics", {}) or {}

    home_pts = int(home_stats.get("points", 0) or 0)
    away_pts = int(away_stats.get("points", 0) or 0)

    if home_pts == 0 and away_pts == 0:
        print(f"  Série {gid}: skóre je 0-0, zápas pravděpodobně není validně dostupný.")
        return None

    winner_fb = int(home_fb) if home_pts > away_pts else int(away_fb)

    print(
        f"  Série {gid}: vítěz z CDN = {winner_fb} "
        f"({home_pts}-{away_pts})"
    )

    return winner_fb


def calculate_series_from_cdn_for_upcoming_game(
    game_id: str,
    current_home_fb: int,
    current_away_fb: int,
    nba_to_firebase: dict,
) -> dict | None:
    """
    Spočítá stav série pro nadcházející playoff zápas pouze z NBA CDN.

    homeWins = počet výher aktuálního domácího týmu v této sérii
    awayWins = počet výher aktuálního hostujícího týmu v této sérii
    gameNumber = počet už odehraných zápasů v sérii

    Swift pak zobrazuje Game gameNumber + 1.
    """
    padded = str(game_id).zfill(10)

    # Pouze playoff zápasy
    if padded[2] != "4":
        return None

    game_int = int(padded)
    current_game_number = game_int % 10

    # Game 1 série
    if current_game_number <= 1:
        return {
            "homeWins": 0,
            "awayWins": 0,
            "gameNumber": 0,
        }

    series_base = game_int - current_game_number
    wins_by_fb: dict[int, int] = {}

    # Pro upcoming Game N kontrolujeme Game 1 až Game N-1
    for n in range(1, current_game_number):
        previous_game_id = str(series_base + n).zfill(10)

        winner_fb = get_playoff_winner_from_cdn(
            previous_game_id,
            nba_to_firebase,
        )

        if winner_fb is not None:
            wins_by_fb[int(winner_fb)] = wins_by_fb.get(int(winner_fb), 0) + 1

    series_data = {
        "homeWins": wins_by_fb.get(int(current_home_fb), 0),
        "awayWins": wins_by_fb.get(int(current_away_fb), 0),
        "gameNumber": current_game_number - 1,
    }

    print(
        f"  Série pro {padded}: "
        f"home={series_data['homeWins']} "
        f"away={series_data['awayWins']} "
        f"Game {series_data['gameNumber'] + 1}"
    )

    return series_data

def calculate_series_from_schedule_for_upcoming_game(
    game_id: str,
    current_home_fb: int,
    current_away_fb: int,
    nba_to_firebase: dict,
    schedule: list,
) -> dict | None:
    """
    Spočítá stav playoff série přímo ze scheduleLeagueV2 dat.
    Nedělá žádné další API requesty.
    """
    padded = str(game_id).zfill(10)

    # pouze playoff
    if padded[2] != "4":
        return None

    game_int = int(padded)
    current_game_number = game_int % 10

    # Game 1 série
    if current_game_number <= 1:
        return {
            "homeWins": 0,
            "awayWins": 0,
            "gameNumber": 0,
        }

    series_base = game_int - current_game_number
    wins_by_fb: dict[int, int] = {}

    # Pro upcoming Game N počítáme Game 1 až Game N-1
    for n in range(1, current_game_number):
        previous_game_id = str(series_base + n).zfill(10)

        prev = next(
            (x for x in schedule if str(x.get("gameId", "")).zfill(10) == previous_game_id),
            None
        )

        if not prev:
            print(f"  Série {previous_game_id}: nenalezeno ve schedule.")
            continue

        if int(prev.get("gameStatus", 0) or 0) != 3:
            print(f"  Série {previous_game_id}: zápas ještě není dokončený.")
            continue

        home_nba = int(prev.get("homeTeamId", 0) or 0)
        away_nba = int(prev.get("awayTeamId", 0) or 0)

        home_fb = nba_to_firebase.get(home_nba)
        away_fb = nba_to_firebase.get(away_nba)

        if home_fb is None or away_fb is None:
            print(
                f"  Série {previous_game_id}: chybí mapping "
                f"home_nba={home_nba}, away_nba={away_nba}"
            )
            continue

        home_score = int(prev.get("homeScore", 0) or 0)
        away_score = int(prev.get("awayScore", 0) or 0)

        if home_score == 0 and away_score == 0:
            print(f"  Série {previous_game_id}: skóre 0-0, přeskakuji.")
            continue

        winner_fb = home_fb if home_score > away_score else away_fb
        wins_by_fb[int(winner_fb)] = wins_by_fb.get(int(winner_fb), 0) + 1

        print(
            f"  Série {previous_game_id}: "
            f"{home_score}-{away_score}, winner_fb={winner_fb}"
        )

    series_data = {
        "homeWins": wins_by_fb.get(int(current_home_fb), 0),
        "awayWins": wins_by_fb.get(int(current_away_fb), 0),
        "gameNumber": current_game_number - 1,
    }

    print(
        f"  Série pro {padded}: "
        f"home={series_data['homeWins']} "
        f"away={series_data['awayWins']} "
        f"Game {series_data['gameNumber'] + 1}"
    )

    return series_data

def parse_team_stats(team: dict) -> dict:
    """
    Vytáhne statistiky z CDN boxscore team objektu.
    """
    s = team.get("statistics", {})

    def i(key): return int(s.get(key, 0) or 0)
    def f(key): return float(s.get(key, 0.0) or 0.0)

    return {
        "pts":        i("points"),
        "fgm":        i("fieldGoalsMade"),
        "fga":        i("fieldGoalsAttempted"),
        "fg_pct":     f("fieldGoalsPercentage"),
        "fg3m":       i("threePointersMade"),
        "fg3a":       i("threePointersAttempted"),
        "fg3_pct":    f("threePointersPercentage"),
        "ftm":        i("freeThrowsMade"),
        "fta":        i("freeThrowsAttempted"),
        "ft_pct":     f("freeThrowsPercentage"),
        "oreb":       i("reboundsOffensive"),
        "dreb":       i("reboundsDefensive"),
        "reb":        i("reboundsTotal"),
        "ast":        i("assists"),
        "stl":        i("steals"),
        "blk":        i("blocks"),
        "tov":        i("turnovers"),
        "pf":         i("foulsPersonal"),
        "plus_minus": f("plusMinusPoints"),
    }
    
def update_series_in_schedule(game_id: str, boxscore: dict):
    """
    Po skončení playoff zápasu vypočítá stav série z výsledků zápasů
    a uloží ho do příštího zápasu té série v games_schedule.
    Příští zápas má vždy ID = game_id + 1.
    """
    game_int    = int(game_id)
    game_number = game_int % 10       # 1–7
    series_base = game_int - game_number  # e.g. 42500120

    # Najdi příští zápas a jeho týmy (firebase IDs jsou tam spolehlivé)
    next_game_id  = str(game_int + 1)
    next_doc_ref  = db.collection("games_schedule").document(next_game_id)
    next_doc      = next_doc_ref.get()
    if not next_doc.exists:
        print(f"  Příští zápas {next_game_id} nenalezen v games_schedule.")
        return

    next_teams   = next_doc.to_dict().get("teams", {})
    next_home_fb = int(next_teams.get("homeId", -1))
    next_away_fb = int(next_teams.get("awayId", -1))

    nba_to_fb = get_nba_to_firebase()

    # Count wins from games_played (past games) + current boxscore (this game)
    wins_by_fb: dict[int, int] = {}

    for g in range(1, game_number + 1):
        gid = str(series_base + g)

        if g == game_number:
            # Use the in-memory boxscore for the game that just finished
            gd       = boxscore.get("game", {})
            ht       = gd.get("homeTeam", {})
            at       = gd.get("awayTeam", {})
            home_pts = int((ht.get("statistics") or {}).get("points", 0) or 0)
            away_pts = int((at.get("statistics") or {}).get("points", 0) or 0)
            home_fb  = nba_to_fb.get(int(ht.get("teamId", 0)))
            away_fb  = nba_to_fb.get(int(at.get("teamId", 0)))
            winner_fb = home_fb if home_pts > away_pts else away_fb
        else:
            # Read from games_played — avoids unreliable CDN re-fetches
            # games_played docs are stored with leading zeros (e.g. "0042500111")
            played = db.collection("games_played").document(gid.zfill(10)).get()
            if not played.exists:
                print(f"  games_played/{gid} not found, skipping.")
                continue
            pd       = played.to_dict()
            home_fb  = pd.get("team_id_home")
            away_fb  = pd.get("team_id_away")
            wl_home  = pd.get("wl_home", "")
            winner_fb = home_fb if wl_home == "W" else away_fb

        if winner_fb:
            wins_by_fb[winner_fb] = wins_by_fb.get(winner_fb, 0) + 1

    home_series_wins = wins_by_fb.get(next_home_fb, 0)
    away_series_wins = wins_by_fb.get(next_away_fb, 0)

    print(f"  Série: home={home_series_wins} away={away_series_wins} (hra č.{game_number})")

    if home_series_wins >= 4 or away_series_wins >= 4:
        print(f"  Série skončila, žádný další zápas.")
        return

    series_data = {
        "homeWins":   home_series_wins,
        "awayWins":   away_series_wins,
        "gameNumber": game_number,
    }

    try:
        next_doc_ref.update({"series": series_data})
        print(f"  ✓ Série uložena do games_schedule/{next_game_id}")
    except Exception as exc:
        print(f"  Chyba při ukládání série: {exc}")


LOOKBACK_DAYS = 3  # process games from the last N days to avoid missing any

@functions_framework.http
def update_games(request):
    """
    Stáhne výsledky posledních LOOKBACK_DAYS dní z NBA CDN a uloží do Firestore games_played.
    Přeskočí zápasy, které již v games_played existují.
    Také smaže staré záznamy z games_schedule.
    """
    today = datetime.now(timezone.utc)

    # Build set of date strings to check
    lookback_dates = set()
    for delta in range(1, LOOKBACK_DAYS + 1):
        lookback_dates.add((today - timedelta(days=delta)).strftime("%Y-%m-%d"))

    print(f"update_games spuštěn — kontroluji data: {sorted(lookback_dates)}")

    # 1. Najdi game IDs ze schedule pro poslední LOOKBACK_DAYS dní
    schedule = get_season_schedule()
    recent_games = [g for g in schedule if g["gameDate"] in lookback_dates]

    print(f"Nalezeno {len(recent_games)} zápasů v okně {LOOKBACK_DAYS} dní.")

    saved = 0
    for g in recent_games:
        game_id = g["gameId"]

        # 2. Stáhni boxscore
        boxscore = fetch_boxscore(game_id)
        if not boxscore:
            print(f"  Boxscore pro {game_id} nedostupný, přeskakuji.")
            continue

        game_data = boxscore.get("game", {})

        # Ověř že zápas skončil (gameStatus == 3)
        if int(game_data.get("gameStatus", 0)) != 3:
            print(f"  Zápas {game_id} ještě neskončil, přeskakuji.")
            continue

        home = game_data.get("homeTeam", {})
        away = game_data.get("awayTeam", {})

        home_stats = parse_team_stats(home)
        away_stats = parse_team_stats(away)

        # W/L
        home_pts = home_stats["pts"]
        away_pts = away_stats["pts"]
        wl_home = "W" if home_pts > away_pts else "L"
        wl_away = "L" if home_pts > away_pts else "W"

        # Firebase team IDs via reliable NBA-ID → Firebase mapping
        nba_to_firebase = get_nba_to_firebase()
        home_firebase_id = nba_to_firebase.get(int(home.get("teamId", 0)), int(home.get("teamId", 0)))
        away_firebase_id = nba_to_firebase.get(int(away.get("teamId", 0)), int(away.get("teamId", 0)))

        season_type = get_season_type_label(game_id)

        game_dict = {
            "game_id":   int(game_id),
            "game_date": g["gameDate"],
            "season_type": season_type,
            "min": 240,

            "team_id_home": int(home_firebase_id),
            "team_id_away": int(away_firebase_id),

            "pts_home": home_stats["pts"],
            "pts_away": away_stats["pts"],

            "fgm_home": home_stats["fgm"],
            "fgm_away": away_stats["fgm"],
            "fga_home": home_stats["fga"],
            "fga_away": away_stats["fga"],
            "fg_pct_home": home_stats["fg_pct"],
            "fg_pct_away": away_stats["fg_pct"],

            "fg3m_home": home_stats["fg3m"],
            "fg3m_away": away_stats["fg3m"],
            "fg3a_home": home_stats["fg3a"],
            "fg3a_away": away_stats["fg3a"],
            "fg3_pct_home": home_stats["fg3_pct"],
            "fg3_pct_away": away_stats["fg3_pct"],

            "ftm_home": home_stats["ftm"],
            "ftm_away": away_stats["ftm"],
            "fta_home": home_stats["fta"],
            "fta_away": away_stats["fta"],
            "ft_pct_home": home_stats["ft_pct"],
            "ft_pct_away": away_stats["ft_pct"],

            "oreb_home": home_stats["oreb"],
            "oreb_away": away_stats["oreb"],
            "dreb_home": home_stats["dreb"],
            "dreb_away": away_stats["dreb"],
            "reb_home":  home_stats["reb"],
            "reb_away":  away_stats["reb"],

            "ast_home": home_stats["ast"],
            "ast_away": away_stats["ast"],
            "stl_home": home_stats["stl"],
            "stl_away": away_stats["stl"],
            "blk_home": home_stats["blk"],
            "blk_away": away_stats["blk"],
            "tov_home": home_stats["tov"],
            "tov_away": away_stats["tov"],
            "pf_home":  home_stats["pf"],
            "pf_away":  away_stats["pf"],

            "plus_minus_home": home_stats["plus_minus"],
            "plus_minus_away": away_stats["plus_minus"],

            "wl_home": wl_home,
            "wl_away": wl_away,
        }

        # 3. Ulož do games_played
        db.collection("games_played").document(str(game_id)).set(game_dict)
        print(f"  ✓ Uložen zápas {game_id}: {home.get('teamName')} {home_pts} - {away_pts} {away.get('teamName')}")
        saved += 1
        
        if game_id.zfill(10)[2] == "4":  # pouze playoff
            update_series_in_schedule(game_id, boxscore)

        time.sleep(0.5)

    # 4. Smaž staré záznamy z games_schedule
    today_morning = today.replace(hour=4, minute=0, second=0, microsecond=0)
    schedule_docs = (
        db.collection("games_schedule")
        .order_by("startTime")
        .limit(20)
        .stream()
    )
    removed = 0
    for doc in schedule_docs:
        data = doc.to_dict()
        start_time = data.get("startTime")
        if start_time:
            if start_time.replace(tzinfo=timezone.utc) <= today_morning:
                db.collection("games_schedule").document(doc.id).delete()
                removed += 1
                print(f"  Smazán starý schedule: {doc.id}")

    return f"update_games hotovo — uloženo={saved}, smazáno ze schedule={removed}", 200

@functions_framework.http
def update_schedule(request):
    """
    Stáhne nadcházející zápasy z NBA CDN a uloží do Firestore games_schedule.
    """
    today = datetime.now(timezone.utc).date()
    cutoff_date = today + timedelta(days=LOOKAHEAD_DAYS)

    print(f"update_schedule spuštěn — dnes={today}, lookahead={LOOKAHEAD_DAYS} dní")

    schedule = get_season_schedule()

    if not schedule:
        msg = "ERROR: schedule je prázdný — NBA CDN se nenačetla."
        print(msg)
        return msg, 500

    nba_to_firebase = get_nba_to_firebase()
    
    try:
        injury_report = get_latest_official_injury_report()
    except Exception as exc:
        print(f"WARNING: Injury report selhal, pokračuji bez injuries: {exc}")
        injury_report = None

    if injury_report:
        print(
            f"Injury report načten: "
            f"{injury_report.get('label')} | rows={len(injury_report.get('df', []))}"
        )
    else:
        print("WARNING: Injury report se nepodařilo načíst.")

    # Filtruj pouze nadcházející zápasy v okně
    upcoming = [
        g for g in schedule
        if today <= datetime.strptime(g["gameDate"], "%Y-%m-%d").date() <= cutoff_date
        and g["gameStatus"] != 3  # ne dokončené
    ]

    print(f"Nalezeno {len(upcoming)} nadcházejících zápasů.")

    added   = 0
    skipped = 0

    for g in upcoming:
        home_nba = g["homeTeamId"]
        away_nba = g["awayTeamId"]

        # NBA Finals nebo budoucí zápasy můžou mít zatím teamId = 0
        if home_nba == 0 or away_nba == 0:
            print(f"  Přeskočen {g['gameId']}: týmy ještě nejsou známé")
            skipped += 1
            continue

        if home_nba not in nba_to_firebase or away_nba not in nba_to_firebase:
            print(
                f"  Přeskočen {g['gameId']}: chybí mapping "
                f"home_nba={home_nba}, away_nba={away_nba}"
            )
            skipped += 1
            continue

        home_fb     = nba_to_firebase[home_nba]
        away_fb     = nba_to_firebase[away_nba]
        season_type = get_season_type_label(g["gameId"])
        
        home_team_name = FIREBASE_ID_TO_TEAM.get(int(home_fb), "")
        away_team_name = FIREBASE_ID_TO_TEAM.get(int(away_fb), "")

        doc_ref = db.collection("games_schedule").document(str(int(g["gameId"])))

        game_doc = {
            "gameId":       int(g["gameId"]),
            "gameIdString": str(g["gameId"]).zfill(10),
            "startTime":    g["startTimeUTC"],
            "seasonType":   season_type,
            "playoffRound": get_playoff_round_label(g["gameId"]),
            "gameDate":     g["gameDate"],
            "venue":        g.get("venue", ""),
            "venueCity":    g.get("venueCity", ""),
            "teams": {
                "homeId": home_fb,
                "awayId": away_fb,
            },
            "teamNames": {
                "home": home_team_name,
                "away": away_team_name,
            },
        }

        if season_type == "Playoffs":
            series_data = calculate_series_from_schedule_for_upcoming_game(
                game_id=str(g["gameId"]),
                current_home_fb=home_fb,
                current_away_fb=away_fb,
                nba_to_firebase=nba_to_firebase,
                schedule=schedule,
            )

            if series_data is not None:
                game_doc["series"] = series_data

        game_doc["injuries"] = build_game_injury_payload(
            game_date=g["gameDate"],
            home_team_name=home_team_name,
            away_team_name=away_team_name,
            injury_report=injury_report,
        )

        doc_ref.set(game_doc, merge=True)

        added += 1
        print(f"  ✓ Přidán {g['gameId']} ({season_type}) — {g['gameDate']}")

    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=2)
    old_docs  = db.collection("games_schedule").where("startTime", "<=", cutoff_dt).stream()
    removed   = 0
    for doc in old_docs:
        doc.reference.delete()
        removed += 1
        print(f"  Smazán starý zápas: {doc.id}")

    summary = f"update_schedule hotovo — přidáno={added}, přeskočeno={skipped}, smazáno={removed}"
    print(summary)
    return summary, 200
