"""Build an eight-calendar-day UTC schedule from public, keyless sources. Python 3.12+."""
from functools import lru_cache, partial
from html.parser import HTMLParser
import csv
import gzip
import hashlib
import io
import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

UTC = timezone.utc
ESPN_INTERVAL = 2.2
_next_espn_request = 0.0
RUN_DEADLINE = None
OUTPUT = Path(__file__).resolve().parent / "schedule.json"
SOURCES = {
    "Premier League": "https://github.com/openfootball/football.json",
    "EFL Championship": "https://github.com/openfootball/football.json",
    "NFL": "https://github.com/nflverse/nfldata",
    "Formula 1": "https://api.jolpi.ca/docs/",
    "MotoGP": "https://github.com/robschmitt/MotoGP-API",
    "NASCAR Cup Series": "https://www.nascar.com/",
    "UFC": "https://www.espn.com/mma/league/_/name/ufc",
    "NHL": "https://www.nhl.com/", "NBA": "https://www.espn.com/nba/",
    "PFL": "https://pflmma.com/events",
    "ONE Championship": "https://www.onefc.com/events/",
    "BKFC": "https://www.bkfc.com/events",
}
NFL_URL = "https://raw.githubusercontent.com/nflverse/nfldata/master/data/games.csv"
MOTO_URL = "https://api.motogp.pulselive.com/motogp/v1/events?seasonYear={year}"
F1_URL = "https://api.jolpi.ca/ergast/f1/{year}/"


def get_text(url):
    """Bound each network request and retry once on temporary errors."""
    for attempt in range(2):
        try:
            print("Fetching", url, flush=True)
            headers = {"User-Agent": "sportschedule/1.0 (GitHub Actions)"}
            if url.startswith("https://boxerbook.com/v1/"):
                key = os.environ.get("BOXERBOOK_API_KEY")
                if key:
                    headers["Authorization"] = f"Bearer {key}"
            request = Request(url, headers=headers)
            remaining = 20 if RUN_DEADLINE is None else min(20, RUN_DEADLINE - time.monotonic())
            if remaining <= 0:
                raise RuntimeError("Schedule run time budget reached")
            with urlopen(request, timeout=remaining) as response:
                body = response.read()
                if body.startswith(b"\x1f\x8b"):
                    body = gzip.decompress(body)
                return body.decode("utf-8-sig")
        except HTTPError as exc:
            if attempt or exc.code not in (429, 500, 502, 503, 504):
                raise
            retry_after = exc.headers.get("Retry-After", "") if exc.headers else ""
            delay = int(retry_after) if retry_after.isdigit() else 2
            if delay > 8:
                raise RuntimeError(f"HTTP {exc.code}; retry requested after {delay}s") from exc
            print(f"HTTP {exc.code}; retrying in {delay}s", flush=True)
            time.sleep(delay)
        except (URLError, TimeoutError):
            if attempt:
                raise
            time.sleep(2)


def get_json(url):
    global _next_espn_request
    if url.startswith("https://site.api.espn.com/"):
        delay = max(0, _next_espn_request - time.monotonic())
        if RUN_DEADLINE is not None and time.monotonic() + delay >= RUN_DEADLINE:
            raise TimeoutError("Schedule run time budget reached")
        if delay:
            time.sleep(delay)
        _next_espn_request = time.monotonic() + ESPN_INTERVAL
    return json.loads(get_text(url))


def parse_instant(value):
    """Parse an ISO timestamp with its offset. Reject naive timestamps."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"Missing timezone in timestamp {value!r}")
    return dt.astimezone(UTC)


def local_instant(day, clock, zone):
    """Return UTC date and time. A missing kickoff time remains unknown."""
    day = date.fromisoformat(day)
    if not clock or clock in ("TBD", "TBA", "NA", "None"):
        return day.isoformat(), None
    match = re.fullmatch(r"(\d{2}:\d{2}(?::\d{2})?)(?:\s+UTC([+-]\d{1,2})(?::(\d{2}))?)?", clock.strip())
    if not match:
        raise ValueError(f"Unrecognized kickoff time {clock!r}")
    tz = ZoneInfo(zone)
    if match.group(2):
        hours = int(match.group(2))
        minutes = int(match.group(3) or 0)
        sign = -1 if match.group(2).startswith("-") else 1
        tz = timezone(sign * timedelta(hours=abs(hours), minutes=minutes))
    dt = datetime.fromisoformat(f"{day.isoformat()}T{match.group(1)}").replace(tzinfo=tz)
    dt = dt.astimezone(UTC)
    return dt.date().isoformat(), dt.strftime("%H:%M:%S")


def stable_id(*parts):
    raw = "\x1f".join(str(part) for part in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def event(key, sport, league, title, day, clock, status="NS"):
    return {
        "id": key, "sport": sport, "league": league, "title": title,
        "date_utc": day, "time_utc": clock, "status": status, "thumb": None,
        "home_logo": None, "away_logo": None,
    }


def score_number(value):
    """Convert a source score to an integer, preserving valid zero scores."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value.strip())
    return None


def set_final_score(row, home_value, away_value):
    """Set team scores only when the source marks the event final."""
    if row.get("status") != "FT":
        return
    home = score_number(home_value)
    away = score_number(away_value)
    if home is not None and away is not None:
        row["home_score"] = home
        row["away_score"] = away


def espn_final_scores(row, item):
    """Read final home and away scores from an ESPN team competition."""
    if row.get("status") != "FT":
        return
    for competition in item.get("competitions") or []:
        scores = {}
        for competitor in competition.get("competitors") or []:
            side = competitor.get("homeAway")
            if side in ("home", "away"):
                scores[side] = competitor.get("score")
        if "home" in scores and "away" in scores:
            set_final_score(row, scores["home"], scores["away"])
            if "home_score" in row:
                return


def logo_url(value):
    """Accept HTTPS image URLs supplied by a schedule source."""
    return value if isinstance(value, str) and value.startswith("https://") else None


def espn_team_logos(row, item):
    """Attach the home and away team logos from an ESPN competition."""
    for competition in item.get("competitions") or []:
        for competitor in competition.get("competitors") or []:
            side = competitor.get("homeAway")
            team = competitor.get("team") or {}
            if side not in ("home", "away") or not isinstance(team, dict):
                continue
            url = logo_url(team.get("logo"))
            if not url:
                for image in team.get("logos") or []:
                    if isinstance(image, dict) and logo_url(image.get("href")):
                        url = logo_url(image["href"])
                        break
            if url:
                row[side + "_logo"] = url
    return row


def in_window(day, start, end):
    return start.isoformat() <= day <= end.isoformat()


def window_days(start, end):
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def football_name_key(name):
    """Normalize club names for matching OpenFootball with ESPN."""
    name = re.sub(r"\b(?:fc|afc)\b", " ", (name or "").casefold())
    name = name.replace("&", "and")
    key = re.sub(r"[^a-z0-9]", "", name)
    aliases = {
        "manutd": "manchesterunited", "manunited": "manchesterunited",
        "mancity": "manchestercity", "spurs": "tottenhamhotspur",
        "nottmforest": "nottinghamforest", "wolves": "wolverhamptonwanderers",
        "qpr": "queensparkrangers", "sheffieldutd": "sheffieldunited",
    }
    return aliases.get(key, key)


@lru_cache(maxsize=2)
def football_team_logos(division):
    # Keep OpenFootball as the fixture source and use ESPN for club images.
    try:
        data = get_json(f"https://site.api.espn.com/apis/site/v2/sports/soccer/eng.{division}/teams")
        teams = data["sports"][0]["leagues"][0]["teams"]
        logos, ambiguous = {}, set()
        for entry in teams:
            team = entry.get("team") or {}
            key = football_name_key(team.get("displayName"))
            url = logo_url(team.get("logo"))
            if not url:
                for image in team.get("logos") or []:
                    if isinstance(image, dict) and logo_url(image.get("href")):
                        url = logo_url(image["href"])
                        break
            if not key or not url or key in ambiguous:
                continue
            if key in logos and logos[key] != url:
                ambiguous.add(key)
                logos.pop(key, None)
            else:
                logos[key] = url
        return logos
    except Exception:
        METADATA_WARNINGS.add(f"ESPN football logos unavailable for eng.{division}")
        return {}


@lru_cache(maxsize=4)
def english_league_results(start, end, division):
    """Fetch completed and live English league results from ESPN by match."""
    results = {}
    league = "Premier League" if division == 1 else "EFL Championship"
    try:
        months = sorted({day.strftime("%Y%m") for day in window_days(start, end)})
        for month in months:
            url = (f"https://site.api.espn.com/apis/site/v2/sports/soccer/eng.{division}/scoreboard"
                   f"?dates={month}&limit=1000")
            data = get_json(url)
            items = data.get("events")
            if not isinstance(items, list) or len(items) >= 1000:
                raise ValueError(f"Unexpected or possibly truncated ESPN {league} scoreboard")
            for item in items:
                if not item.get("date") or not item.get("id"):
                    continue
                instant = parse_instant(item["date"])
                day = instant.date().isoformat()
                if not in_window(day, start, end):
                    continue
                sides = {}
                for competition in item.get("competitions") or []:
                    for competitor in competition.get("competitors") or []:
                        side = competitor.get("homeAway")
                        team = competitor.get("team") or {}
                        name = team.get("displayName") or team.get("name")
                        if side in ("home", "away") and name:
                            sides[side] = football_name_key(name)
                if not sides.get("home") or not sides.get("away"):
                    continue
                row = event(f"espn:soccer:eng.{division}:{item['id']}", "Football",
                            league, item.get("name") or "", day,
                            instant.strftime("%H:%M:%S") if item.get("competitions", [{}])[0].get(
                                "timeValid", True) else None,
                            espn_status(item))
                espn_final_scores(row, item)
                results[(day, sides["home"], sides["away"])] = row
        return results
    except Exception:
        METADATA_WARNINGS.add(f"ESPN football results unavailable for eng.{division}")
        return {}


def english_league(start, end, *, league, division, id_prefix):
    # OpenFootball stores English fixtures in local time unless an offset is supplied.
    days = window_days(start - timedelta(days=1), end + timedelta(days=1))
    seasons = sorted({d.year if d.month >= 7 else d.year - 1 for d in days})
    result = []
    score_lookup = None
    for year in seasons:
        season = f"{year}-{str(year + 1)[-2:]}"
        data = get_json(f"https://raw.githubusercontent.com/openfootball/football.json/master/{season}/en.{division}.json")
        matches = data.get("matches")
        if not isinstance(matches, list) or not matches:
            raise ValueError(f"{league} season {season} is unavailable")
        for match in matches:
            if not match.get("date"):
                continue
            day, clock = local_instant(match["date"], match.get("time"), "Europe/London")
            if not in_window(day, start, end):
                continue
            if score_lookup is None:
                score_lookup = english_league_results(start, end, division)
            home, away = match["team1"], match["team2"]
            score = match.get("score") or {}
            status = "FT" if score.get("ft") is not None else "NS"
            row = event(id_prefix + ":" + stable_id(season, home, away), "Football",
                        league, f"{home} vs {away}", day, clock, status)
            logos = football_team_logos(division)
            row.update(home_logo=logos.get(football_name_key(home)),
                       away_logo=logos.get(football_name_key(away)))
            final_score = score.get("ft")
            if isinstance(final_score, (list, tuple)) and len(final_score) == 2:
                set_final_score(row, final_score[0], final_score[1])
            espn_row = score_lookup.get(
                (day, football_name_key(home), football_name_key(away))) if score_lookup else None
            if espn_row:
                if espn_row["status"] in ("FT", "LIVE", "PST", "CANC"):
                    row["status"] = espn_row["status"]
                for field in ("home_score", "away_score"):
                    if field in espn_row:
                        row[field] = espn_row[field]
            result.append(row)
    return result


def premier_league(start, end):
    return english_league(start, end, league="Premier League", division=1, id_prefix="pl")


def efl_championship(start, end):
    return english_league(start, end, league="EFL Championship", division=2,
                          id_prefix="efl-championship")


NFL_TEAMS = {
    "ARI": "Arizona Cardinals", "ATL": "Atlanta Falcons", "BAL": "Baltimore Ravens",
    "BUF": "Buffalo Bills", "CAR": "Carolina Panthers", "CHI": "Chicago Bears",
    "CIN": "Cincinnati Bengals", "CLE": "Cleveland Browns", "DAL": "Dallas Cowboys",
    "DEN": "Denver Broncos", "DET": "Detroit Lions", "GB": "Green Bay Packers",
    "HOU": "Houston Texans", "IND": "Indianapolis Colts", "JAX": "Jacksonville Jaguars",
    "KC": "Kansas City Chiefs", "LA": "Los Angeles Rams", "LAR": "Los Angeles Rams",
    "LAC": "Los Angeles Chargers", "LV": "Las Vegas Raiders", "MIA": "Miami Dolphins",
    "MIN": "Minnesota Vikings", "NE": "New England Patriots", "NO": "New Orleans Saints",
    "NYG": "New York Giants", "NYJ": "New York Jets", "PHI": "Philadelphia Eagles",
    "PIT": "Pittsburgh Steelers", "SEA": "Seattle Seahawks", "SF": "San Francisco 49ers",
    "TB": "Tampa Bay Buccaneers", "TEN": "Tennessee Titans", "WAS": "Washington Commanders",
    "WSH": "Washington Commanders",
}


@lru_cache(maxsize=1)
def nfl_logos():
    # The nflverse team metadata table supplies URLs by team abbreviation.
    try:
        text = get_text("https://raw.githubusercontent.com/nflverse/nflfastR-data/master/teams_colors_logos.csv")
        return {row["team_abbr"]: logo_url(row.get("team_logo_espn"))
                for row in csv.DictReader(io.StringIO(text)) if row.get("team_abbr")}
    except Exception:
        METADATA_WARNINGS.add("NFL team logos unavailable")
        return {}


def nfl_team_logo(abbr, logos):
    aliases = {"LA": "LAR", "WAS": "WSH"}
    return logos.get(abbr) or logos.get(aliases.get(abbr))


def nfl(start, end):
    reader = csv.DictReader(io.StringIO(get_text(NFL_URL)))
    required = {"game_id", "gameday", "gametime", "away_team", "home_team", "home_score", "away_score"}
    if not required.issubset(reader.fieldnames or []):
        raise ValueError("Unexpected nflverse schedule columns")
    logos = nfl_logos()
    result = []
    for row in reader:
        if not row["gameday"]:
            continue
        # The CSV gives every kickoff in US Eastern time.
        day, clock = local_instant(row["gameday"], row["gametime"], "America/New_York")
        if not in_window(day, start, end):
            continue
        away, home = row["away_team"], row["home_team"]
        title = f"{NFL_TEAMS.get(away, away)} @ {NFL_TEAMS.get(home, home)}"
        has_scores = all(row.get(side + "_score") not in ("", None)
                         for side in ("home", "away"))
        status = "FT" if has_scores else "NS"
        item = event("nfl:" + row["game_id"], "NFL", "NFL", title, day, clock, status)
        item.update(home_logo=nfl_team_logo(home, logos), away_logo=nfl_team_logo(away, logos))
        set_final_score(item, row.get("home_score"), row.get("away_score"))
        result.append(item)
    return result


def utc_session(info):
    if not info or not info.get("date"):
        return None
    day = date.fromisoformat(info["date"]).isoformat()
    clock = info.get("time")
    if not clock:
        return day, None
    dt = parse_instant(f"{day}T{clock}")
    return dt.date().isoformat(), dt.strftime("%H:%M:%S")


def formula_one(start, end):
    result = []
    for year in sorted({d.year for d in window_days(start, end)}):
        offset = 0
        total = None
        while total is None or offset < total:
            url = F1_URL.format(year=year) + (f"?offset={offset}" if offset else "")
            data = get_json(url)["MRData"]
            races = data["RaceTable"]["Races"]
            total = int(data["total"])
            if total == 0 or not races:
                raise ValueError(f"Formula 1 season {year} is unavailable or incomplete")
            for race in races:
                sessions = [("race", "Race", race), ("sprint", "Sprint", race.get("Sprint"))]
                for key, label, info in sessions:
                    stamp = utc_session(info)
                    if stamp is None:
                        continue
                    day, clock = stamp
                    if in_window(day, start, end):
                        title = f"{race['raceName']} - {label}"
                        result.append(event(f"f1:{year}:{race['round']}:{key}", "Motorsport",
                                            "Formula 1", title, day, clock))
            offset += len(races)
    return result


def motogp(start, end):
    result = []
    for year in sorted({d.year for d in window_days(start, end)}):
        events = get_json(MOTO_URL.format(year=year))
        if not isinstance(events, list) or not any(e.get("kind") == "GP" for e in events):
            raise ValueError(f"MotoGP season {year} is unavailable")
        for race in events:
            if race.get("kind") != "GP":
                continue
            # A weekend can straddle the UTC date boundary.
            begin = parse_instant(race["date_start"]).date()
            finish = parse_instant(race["date_end"]).date()
            if finish < start or begin > end:
                continue
            sessions = [
                b for b in (race.get("broadcasts") or [])
                if b.get("type") == "SESSION" and b.get("kind") == "RACE"
                and (b.get("category") or {}).get("name", "").replace("™", "").strip() == "MotoGP"
                and b.get("shortname") in ("RAC", "SPR")
            ]
            if not any(b.get("shortname") == "RAC" for b in sessions):
                if race.get("status") in ("CANCELLED", "CANCELED"):
                    continue
                raise ValueError(f"MotoGP session times missing for {race.get('name', race.get('id'))}")
            for session in sessions:
                dt = parse_instant(session["date_start"])
                day, clock = dt.date().isoformat(), dt.strftime("%H:%M:%S")
                if not in_window(day, start, end):
                    continue
                label = "Sprint" if session["shortname"] == "SPR" else "Race"
                status = {"FINISHED": "FT", "CURRENT": "LIVE"}.get(session.get("status"), "NS")
                result.append(event("motogp:" + session["id"], "Motorsport", "MotoGP",
                                    f"{race['name'].strip()} - {label}", day, clock, status))
    return result


def nhl_team(team):
    place = (team.get("placeName") or {}).get("default", "")
    name = (team.get("commonName") or {}).get("default", "")
    return " ".join(part for part in (place, name) if part) or team.get("abbrev", "Unknown")


def nhl(start, end):
    # NHL returns seven local calendar dates per request. Include the prior
    # date because late North American games can fall on the next UTC date.
    found = {}
    for day in (start - timedelta(days=1), end):
        data = get_json(f"https://api-web.nhle.com/v1/schedule/{day.isoformat()}")
        weeks = data.get("gameWeek")
        if not isinstance(weeks, list):
            raise ValueError("Unexpected NHL schedule response")
        for entry in weeks:
            for game in entry.get("games", []):
                stamp = game.get("startTimeUTC")
                if stamp:
                    dt = parse_instant(stamp)
                    utc_day, clock = dt.date().isoformat(), dt.strftime("%H:%M:%S")
                else:
                    utc_day, clock = entry["date"], None
                if not in_window(utc_day, start, end):
                    continue
                key = "nhl:" + str(game["id"])
                state = game.get("gameState")
                status = {"LIVE": "LIVE", "CRIT": "LIVE", "OFF": "FT",
                          "FINAL": "FT"}.get(state, "NS")
                schedule_state = game.get("gameScheduleState")
                if schedule_state in ("PPD", "POSTPONED"):
                    status = "PST"
                elif schedule_state in ("CNCL", "CANCELLED", "CANCELED"):
                    status = "CANC"
                away, home = nhl_team(game["awayTeam"]), nhl_team(game["homeTeam"])
                found[key] = event(key, "Ice Hockey", "NHL", f"{away} @ {home}",
                                   utc_day, clock, status)
                found[key].update(home_logo=logo_url(game["homeTeam"].get("logo")),
                                  away_logo=logo_url(game["awayTeam"].get("logo")))
                set_final_score(found[key], game["homeTeam"].get("score"),
                                game["awayTeam"].get("score"))
    return list(found.values())


def espn_status(item):
    status = (item.get("status") or {}).get("type") or {}
    name = status.get("name", "")
    if "POSTPON" in name:
        return "PST"
    if "CANCEL" in name:
        return "CANC"
    if status.get("completed") or status.get("state") == "post":
        return "FT"
    if status.get("state") == "in":
        return "LIVE"
    return "NS"


def espn_monthly(start, end, sport_path, league, sport, prefix):
    # ESPN's NBA scoreboard rejects a YYYYMMDD-YYYYMMDD range. Monthly
    # queries cover the UTC window, including local-date boundary days.
    months = sorted({d.strftime("%Y%m") for d in window_days(
        start - timedelta(days=1), end + timedelta(days=1))})
    found = {}
    for month in months:
        url = (f"https://site.api.espn.com/apis/site/v2/sports/{sport_path}/scoreboard"
               f"?dates={month}&limit=1000")
        data = get_json(url)
        items = data.get("events")
        if not isinstance(items, list):
            raise ValueError(f"Unexpected ESPN {league} scoreboard response")
        for item in items:
            if not item.get("date"):
                continue
            dt = parse_instant(item["date"])
            utc_day = dt.date().isoformat()
            if not in_window(utc_day, start, end):
                continue
            competitions = item.get("competitions") or []
            valid_time = not competitions or competitions[0].get("timeValid", True)
            clock = dt.strftime("%H:%M:%S") if valid_time else None
            key = f"espn:{prefix}:{item['id']}"
            found[key] = event(key, sport, league, item["name"], utc_day, clock,
                               espn_status(item))
            espn_team_logos(found[key], item)
            if league == "NBA":
                espn_final_scores(found[key], item)
    return list(found.values())


def nba(start, end):
    return espn_monthly(start, end, "basketball/nba", "NBA", "Basketball", "nba")


def ufc(start, end):
    # One event per UFC card, using ESPN's scheduled event start.
    return espn_monthly(start, end, "mma/ufc", "UFC", "MMA", "ufc")


def nascar_cup(start, end):
    found = {}
    years = sorted({d.year for d in window_days(
        start - timedelta(days=1), end + timedelta(days=1))})
    for year in years:
        races = get_json(f"https://cf.nascar.com/cacher/{year}/1/race_list_basic.json")
        if not isinstance(races, list) or not races:
            raise ValueError(f"NASCAR Cup season {year} is unavailable")
        for race in races:
            if race.get("series_id") != 1 or race.get("race_type_id") not in (1, 2):
                continue
            name = (race.get("race_name") or "").strip()
            # The Daytona Duels set the starting field for the Cup race.
            if race.get("is_qualifying_race") or "duel" in name.lower():
                continue
            starts = [
                run["start_time_utc"] for run in (race.get("schedule") or [])
                if run.get("run_type") == 3 and run.get("start_time_utc")
            ]
            if starts:
                # NASCAR labels this field UTC, but often omits the Z suffix.
                dt = datetime.fromisoformat(min(starts).replace("Z", "+00:00"))
                dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
                utc_day, clock = dt.date().isoformat(), dt.strftime("%H:%M:%S")
            else:
                # A published race date may precede the UTC start-time listing.
                raw_day = race.get("race_date") or race.get("date_scheduled")
                if not raw_day:
                    continue
                utc_day, clock = date.fromisoformat(raw_day[:10]).isoformat(), None
            if not in_window(utc_day, start, end):
                continue
            key = "nascar:cup:" + str(race["race_id"])
            winner = race.get("winner_driver_id")
            status = "FT" if winner not in (None, 0, -1) else "NS"
            found[key] = event(key, "Motorsport", "NASCAR Cup Series", name,
                               utc_day, clock, status)
    return list(found.values())



def mlb(start, end):
    # MLB's schedule uses local game dates for query boundaries.
    first, last = start - timedelta(days=1), end + timedelta(days=1)
    url = ("https://statsapi.mlb.com/api/v1/schedule?sportId=1"
           f"&startDate={first.isoformat()}&endDate={last.isoformat()}")
    data = get_json(url)
    if not isinstance(data.get("dates"), list):
        raise ValueError("Unexpected MLB schedule response")
    found = {}
    for day in data["dates"]:
        for game in day.get("games", []):
            stamp = game.get("gameDate")
            if not stamp:
                continue
            dt = parse_instant(stamp)
            status_data = game.get("status") or {}
            if status_data.get("startTimeTBD"):
                utc_day, clock = day["date"], None
            else:
                utc_day, clock = dt.date().isoformat(), dt.strftime("%H:%M:%S")
            if not in_window(utc_day, start, end):
                continue
            detail = (status_data.get("detailedState") or "").lower()
            if "postpon" in detail:
                status = "PST"
            elif "cancel" in detail:
                status = "CANC"
            else:
                status = {"Live": "LIVE", "Final": "FT"}.get(
                    status_data.get("abstractGameState"), "NS")
            teams = game["teams"]
            away, home = teams["away"]["team"]["name"], teams["home"]["team"]["name"]
            key = "mlb:" + str(game["gamePk"])
            found[key] = event(key, "Baseball", "MLB", f"{away} @ {home}", utc_day, clock, status)
            set_final_score(found[key], teams["home"].get("score"), teams["away"].get("score"))
            for side in ("home", "away"):
                team_id = (teams[side].get("team") or {}).get("id")
                if isinstance(team_id, int) and team_id > 0:
                    found[key][side + "_logo"] = f"https://www.mlbstatic.com/team-logos/{team_id}.svg"
    return list(found.values())



BASKETBALL_PATHS = {
    "basketball/mens-college-basketball": "men",
    "basketball/womens-college-basketball": "women",
}
METADATA_WARNINGS = set()


def build_conference_lookup(data):
    # The standings response contains all Division I conferences for a season.
    root = data
    if root.get("name") != "NCAA Division I" or not isinstance(root.get("children"), list):
        raise ValueError("ESPN NCAA Division I standings unavailable")
    lookup, ambiguous = {}, set()
    for conference in root["children"]:
        name = conference.get("name")
        if not name:
            continue
        code = re.sub(r"[^a-z0-9]+", "", (conference.get("abbreviation") or "").casefold())
        if not code:
            code = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
        entries = (conference.get("standings") or {}).get("entries") or []
        for entry in entries:
            team = entry.get("team") or {}
            if team.get("id") is None:
                continue
            team_id = str(team["id"])
            value = (name, code)
            if team_id in lookup and lookup[team_id] != value:
                ambiguous.add(team_id)
            else:
                lookup[team_id] = value
    for team_id in ambiguous:
        lookup.pop(team_id, None)
    if not lookup:
        raise ValueError("ESPN returned no usable conference membership")
    return lookup


@lru_cache(maxsize=4)
def basketball_conferences(path, season_year):
    try:
        data = get_json(f"https://site.api.espn.com/apis/v2/sports/{path}/standings?season={season_year}")
        return build_conference_lookup(data), True
    except Exception as exc:
        warning = f"{path} {season_year} conference lookup unavailable: {type(exc).__name__}: {exc}"
        METADATA_WARNINGS.add(warning)
        print(warning, flush=True)
        return {}, False


def basketball_filters(item, path, lookup, lookup_available):
    competition = (item.get("competitions") or [{}])[0]
    sides = {}
    for competitor in competition.get("competitors") or []:
        side = competitor.get("homeAway")
        if side not in ("home", "away") or side in sides:
            continue
        team = competitor.get("team") or {}
        team_id = team.get("id") or competitor.get("id")
        team_id = str(team_id) if team_id is not None else None
        conference = lookup.get(team_id)
        sides[side] = {
            "team": team.get("displayName") or team.get("shortDisplayName"),
            "id": team_id,
            "conference": conference[0] if conference else None,
            "code": conference[1] if conference else None,
        }
    home, away = sides.get("home", {}), sides.get("away", {})
    codes = list(dict.fromkeys(c for c in (home.get("code"), away.get("code")) if c))
    conference_game = competition.get("conferenceCompetition")
    neutral_site = competition.get("neutralSite")
    return {
        "gender": BASKETBALL_PATHS[path],
        "home_team": home.get("team"), "away_team": away.get("team"),
        "home_team_id": home.get("id"), "away_team_id": away.get("id"),
        "home_conference": home.get("conference"), "away_conference": away.get("conference"),
        "home_conference_code": home.get("code"), "away_conference_code": away.get("code"),
        "conference_filters": codes,
        "conference_game": conference_game if isinstance(conference_game, bool) else None,
        "neutral_site": neutral_site if isinstance(neutral_site, bool) else None,
        "season_phase": (item.get("season") or {}).get("slug"),
        "conference_lookup_available": lookup_available,
        "conference_metadata_complete": bool(home.get("code") and away.get("code")),
    }



def college_basketball_filter_options(events):
    rows = [e for e in events if e.get("league") in
            ("Men's College Basketball", "Women's College Basketball")]
    conferences = {}
    for row in rows:
        for side in ("home", "away"):
            code = row.get(f"{side}_conference_code")
            name = row.get(f"{side}_conference")
            if code and name:
                conferences[code] = name
    return {
        "genders": sorted({r["gender"] for r in rows if r.get("gender")}),
        "conferences": [{"code": code, "name": name}
                        for code, name in sorted(conferences.items(), key=lambda x: x[1])],
        "season_phases": sorted({r["season_phase"] for r in rows if r.get("season_phase")}),
    }


def restore_cached_conferences(events):
    if not METADATA_WARNINGS or not OUTPUT.exists():
        return
    try:
        previous = json.loads(OUTPUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    cached = {str(e.get("id")): e for e in previous.get("events", [])}
    fields = ("home_conference", "away_conference", "home_conference_code",
              "away_conference_code", "conference_filters", "conference_metadata_complete")
    for row in events:
        if row.get("conference_lookup_available") is not False:
            continue
        old = cached.get(str(row.get("id"))) or {}
        if not row.get("home_team_id") or not row.get("away_team_id"):
            continue
        if any(row.get(k) != old.get(k) for k in ("home_team_id", "away_team_id")):
            continue
        if not old.get("conference_filters"):
            continue
        for field in fields:
            if field in old:
                row[field] = old[field]
        row["conference_metadata_from_cache"] = True


def college_scoreboard(start, end, *, path, league, sport, group=None):
    # ESPN's college scoreboards can truncate monthly responses. Query each
    # local date, including the prior day for late UTC games.
    found = {}
    for day in window_days(start - timedelta(days=1), end):
        url = (f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard"
               f"?dates={day:%Y%m%d}&limit=1000")
        if group is not None:
            url += f"&groups={group}"
        data = get_json(url)
        items = data.get("events")
        if not isinstance(items, list) or len(items) >= 1000:
            raise ValueError(f"Unexpected or possibly truncated {league} scoreboard")
        for item in items:
            if not item.get("date"):
                continue
            dt = parse_instant(item["date"])
            utc_day = dt.date().isoformat()
            if not in_window(utc_day, start, end):
                continue
            competitions = item.get("competitions") or []
            clock = (dt.strftime("%H:%M:%S")
                     if not competitions or competitions[0].get("timeValid", True) else None)
            key = f"espn:college:{path.replace('/', ':')}:{item['id']}"
            row = event(key, sport, league, item["name"], utc_day, clock, espn_status(item))
            espn_team_logos(row, item)
            espn_final_scores(row, item)
            if path in BASKETBALL_PATHS:
                season_year = (item.get("season") or {}).get("year")
                if not isinstance(season_year, int):
                    season_year = dt.year + (1 if dt.month >= 7 else 0)
                lookup, available = basketball_conferences(path, season_year)
                row.update(basketball_filters(item, path, lookup, available))
            found[key] = row
    return list(found.values())


def espn_months(start, end, path):
    months = sorted({d.strftime("%Y%m") for d in window_days(
        start - timedelta(days=1), end + timedelta(days=1))})
    found = {}
    for month in months:
        url = (f"https://site.api.espn.com/apis/site/v2/sports/{path}/scoreboard"
               f"?dates={month}&limit=1000")
        data = get_json(url)
        items = data.get("events")
        if not isinstance(items, list) or len(items) >= 1000:
            raise ValueError(f"Unexpected or possibly truncated {path} scoreboard")
        for item in items:
            found[str(item["id"])] = item
    return list(found.values())


def tournament_window(item, start, end):
    if not item.get("date"):
        return None
    first = parse_instant(item["date"]).date()
    last = parse_instant(item.get("endDate") or item["date"]).date()
    if first > end or last < start:
        return None
    return first, last, max(first, start).isoformat()


def tournament_summary(key, sport, league, item, bounds):
    first, last, display_day = bounds
    title = item["name"] + (" (tournament ongoing)" if display_day != first.isoformat() else "")
    row = event(key, sport, league, title, display_day, None, espn_status(item))
    row["tournament_start_utc"] = first.isoformat()
    row["tournament_end_utc"] = last.isoformat()
    return row


def tennis_competitor(competitor):
    return ((competitor.get("athlete") or {}).get("displayName")
            or (competitor.get("roster") or {}).get("displayName")
            or competitor.get("displayName") or "TBD")


def tennis_final_scores(row, competitors):
    """Store tennis match scores as sets won and the per-set game scores."""
    if row.get("status") != "FT" or len(competitors) < 2:
        return
    home = next((c for c in competitors if c.get("homeAway") == "home"), competitors[0])
    away = next((c for c in competitors if c.get("homeAway") == "away"), competitors[1])
    home_lines = home.get("linescores") or []
    away_lines = away.get("linescores") or []
    home_sets = [score_number(line.get("value")) for line in home_lines]
    away_sets = [score_number(line.get("value")) for line in away_lines]
    if home_sets and len(home_sets) == len(away_sets) and all(
            value is not None for value in home_sets + away_sets):
        row["home_set_scores"] = home_sets
        row["away_set_scores"] = away_sets
        if all(isinstance(line.get("winner"), bool) for line in home_lines):
            row["home_score"] = sum(line.get("winner") is True for line in home_lines)
            row["away_score"] = sum(line.get("winner") is True for line in away_lines)
        else:
            set_final_score(row, home.get("score"), away.get("score"))
        return
    set_final_score(row, home.get("score"), away.get("score"))


def tennis_tour(start, end, *, tour, league):
    found = {}
    for tournament in espn_months(start, end, f"tennis/{tour}"):
        bounds = tournament_window(tournament, start, end)
        if bounds is None:
            continue
        matches_in_window = False
        for group in tournament.get("groupings", []):
            draw = (group.get("grouping") or {}).get("displayName", "")
            normalized = draw.lower().replace("’", "'")
            if tour == "atp":
                include = normalized.startswith("men's") or normalized.startswith("mixed")
            else:
                include = normalized.startswith("women's")
            if not include:
                continue
            for match in group.get("competitions", []):
                if not match.get("date") or not match.get("id"):
                    continue
                dt = parse_instant(match["date"])
                utc_day = dt.date().isoformat()
                if not in_window(utc_day, start, end):
                    continue
                competitors = match.get("competitors") or []
                if len(competitors) < 2:
                    continue
                names = [tennis_competitor(c) for c in competitors[:2]]
                round_name = (match.get("round") or {}).get("displayName")
                label = ", ".join(part for part in (draw, round_name) if part)
                title = f"{names[0]} vs {names[1]} - {tournament['name']} ({label})"
                key = f"espn:tennis:{tour}:{tournament['id']}:{match['id']}"
                clock = dt.strftime("%H:%M:%S") if match.get("timeValid", True) else None
                found[key] = event(key, "Tennis", league, title, utc_day, clock, espn_status(match))
                tennis_final_scores(found[key], competitors)
                matches_in_window = True
        if not matches_in_window:
            key = f"espn:tennis:{tour}:{tournament['id']}:window"
            found[key] = tournament_summary(key, "Tennis", league, tournament, bounds)
    return list(found.values())


GOLF_TOURS = {
    "pga": "PGA Tour", "lpga": "LPGA Tour", "eur": "DP World Tour",
    "liv": "LIV Golf", "champions-tour": "Champions Tour", "ntw": "Korn Ferry Tour",
}


def golf_tour(start, end, *, tour, league):
    found = {}
    for tournament in espn_months(start, end, f"golf/{tour}"):
        bounds = tournament_window(tournament, start, end)
        if bounds is None:
            continue
        key = f"espn:golf:{tournament['id']}"
        found[key] = tournament_summary(key, "Golf", league, tournament, bounds)
    return list(found.values())


SOURCES.update({
    "MLB": "https://statsapi.mlb.com/",
    "College Football": "https://www.espn.com/college-football/",
    "Men's College Basketball": "https://www.espn.com/mens-college-basketball/",
    "Women's College Basketball": "https://www.espn.com/womens-college-basketball/",
    "College Baseball": "https://www.espn.com/college-baseball/",
    "ATP Tennis": "https://www.espn.com/tennis/",
    "WTA Tennis": "https://www.espn.com/tennis/",
    **{name: "https://www.espn.com/golf/" for name in GOLF_TOURS.values()},
})



def boxing(start, end):
    # Boxerbook provides card start times where known. Its 30-day response
    # is filtered to the same seven-day UTC window as the other sources.
    data = get_json("https://boxerbook.com/v1/schedule?when=30d")
    cards = data.get("events")
    if not isinstance(cards, list) or data.get("truncated"):
        raise ValueError("Unexpected or truncated Boxerbook schedule")
    if data.get("from") and date.fromisoformat(data["from"]) > start:
        raise ValueError("Boxerbook schedule starts after the requested window")
    if data.get("to") and date.fromisoformat(data["to"]) < end:
        raise ValueError("Boxerbook schedule ends before the requested window")
    found = {}
    for card in cards:
        stamp = card.get("start_utc")
        if stamp:
            dt = parse_instant(stamp)
            utc_day, clock = dt.date().isoformat(), dt.strftime("%H:%M:%S")
        elif card.get("date"):
            utc_day, clock = date.fromisoformat(card["date"]).isoformat(), None
        else:
            continue
        if not in_window(utc_day, start, end):
            continue
        bouts = card.get("bouts") or []
        if not bouts:
            continue
        active = [b for b in bouts if (b.get("status") or "").lower()
                  not in ("cancelled", "canceled", "postponed")]
        first = (active or bouts)[0]
        a = (first.get("a") or {}).get("name")
        b = (first.get("b") or {}).get("name")
        if a and b:
            # This is the first listed bout; the time belongs to the card.
            title = f"Boxing card - {a} vs {b}"
        else:
            title = "Boxing card" + (f" - {card['city']}" if card.get("city") else "")
        status = "NS"
        if not active:
            status = ("PST" if any((b.get("status") or "").lower() == "postponed"
                                   for b in bouts) else "CANC")
        key = "boxerbook:" + (str(card["id"]) if card.get("id") is not None
                             else stable_id(card.get("url"), utc_day, title))
        row = event(key, "Boxing", "Boxing", title, utc_day, clock, status)
        row["time_basis"] = "card_start"
        row["source_attribution"] = "Data from Boxerbook"
        row["source_url"] = card.get("url") or "https://boxerbook.com/schedule"
        if card.get("main_card_utc"):
            row["main_card_start_utc"] = card["main_card_utc"]
        found[key] = row
    return list(found.values())


SOURCES["Boxing"] = "https://boxerbook.com/schedule"




# Public wrestling listings and regular U.S. television slots.
WRESTLING_API = "https://smackdownonyou.com/api/v1/"
WRESTLING_PROMOTIONS = {"WWE": ("WWE", "WWE NXT"), "AEW": ("AEW",), "TNA": ("TNA",), "ROH": ("ROH",)}

# Match only the requested regular shows. The feed may add other promotions.
WRESTLING_SHOWS = {
    "mondaynightraw": ("WWE", "WWE", "WWE Raw"),
    "nxt": ("WWE", "WWE NXT", "WWE NXT"),
    "fridaynightsmackdown": ("WWE", "WWE", "WWE SmackDown"),
    "dynamite": ("AEW", "AEW", "AEW Dynamite"),
    "collision": ("AEW", "AEW", "AEW Collision"),
    "tnathursdaynightimpact": ("TNA", "TNA", "TNA iMPACT!"),
}



# AEW's official calendar publishes UTC start timestamps in its event cards.
# Match by title, local date and venue to avoid assigning another show's time.
class AewCalendarParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cards = []
        self.card = None
        self.capture = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if tag == "article" and "events-card" in classes:
            self.card = {}
            return
        if self.card is None:
            return
        if tag == "time" and "events-card__date" in classes:
            self.card["start"] = attrs.get("datetime")
            self.capture = (tag, "local_date")
        elif tag == "a" and "events-card__title-link" in classes:
            href = attrs.get("href") or ""
            if re.fullmatch(r"/events/\d+/?", href):
                self.card["url"] = "https://www.allelitewrestling.com" + href
            self.capture = (tag, "title")
        elif tag == "span" and "events-card__time" in classes:
            self.capture = (tag, "time_label")
        elif tag == "span" and "events-location__venue" in classes:
            self.capture = (tag, "venue")

    def handle_data(self, data):
        if self.card is not None and self.capture:
            field = self.capture[1]
            self.card[field] = self.card.get(field, "") + data

    def handle_endtag(self, tag):
        if self.capture and tag == self.capture[0]:
            self.capture = None
        if tag == "article" and self.card is not None:
            self.cards.append(self.card)
            self.card = None
            self.capture = None


def wrestling_text_key(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").casefold())


def parse_aew_calendar(html):
    parser = AewCalendarParser()
    parser.feed(html)
    indexed = {}
    for card in parser.cards:
        if not all(card.get(k) for k in ("title", "local_date", "start", "url", "time_label")):
            continue
        if re.search(r"\b(?:TBA|TBD)\b", card["time_label"], re.I):
            continue
        try:
            local_day = datetime.strptime(card["local_date"].strip(), "%B %d, %Y").date().isoformat()
            instant = parse_instant(card["start"].strip())
        except (ValueError, TypeError):
            continue
        key = (wrestling_text_key(card["title"]), local_day)
        indexed.setdefault(key, []).append((wrestling_text_key(card.get("venue")), instant, card["url"]))
    return indexed


@lru_cache(maxsize=1)
def aew_official_calendar():
    try:
        return parse_aew_calendar(get_text("https://www.allelitewrestling.com/events"))
    except Exception as exc:
        # The aggregator still works if the optional official calendar is down.
        print(f"AEW official calendar unavailable: {type(exc).__name__}: {exc}", flush=True)
        return {}


def match_aew_calendar(item, calendar):
    key = (wrestling_text_key(item.get("title")), item.get("event_date"))
    candidates = calendar.get(key, [])
    venue = wrestling_text_key(item.get("venue"))
    if venue:
        candidates = [c for c in candidates if c[0] == venue]
    return candidates[0] if len(candidates) == 1 else None


# Only states with a single commonly used civil time zone are mapped.
# Split-zone states and non-US locations retain the organizer's local label.
US_STATE_ZONES = {
    **dict.fromkeys("CT DE DC GA MA MD ME NC NH NJ NY OH PA RI SC VA VT WV".split(), "America/New_York"),
    **dict.fromkeys("AL AR IA IL LA MN MO MS OK WI".split(), "America/Chicago"),
    **dict.fromkeys("CO MT NM UT WY".split(), "America/Denver"),
    **dict.fromkeys("CA WA".split(), "America/Los_Angeles"),
}


def wrestling_local_start(day, label, city):
    state = re.search(r",\s*([A-Z]{2})\s*$", city or "")
    clock = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*([AP]M)\s+local\s*", label or "", re.I)
    zone_name = US_STATE_ZONES.get(state.group(1)) if state else None
    if not zone_name or not clock:
        return None
    try:
        hour, minute = int(clock.group(1)), int(clock.group(2))
        if not 1 <= hour <= 12 or not 0 <= minute <= 59:
            return None
        hour = hour % 12 + (12 if clock.group(3).upper() == "PM" else 0)
        local = datetime.combine(date.fromisoformat(day), datetime.min.time()).replace(
            hour=hour, minute=minute, tzinfo=ZoneInfo(zone_name))
        # Leave ambiguous or nonexistent daylight-saving times unconverted.
        if local.utcoffset() != local.replace(fold=1).utcoffset():
            return None
        instant = local.astimezone(UTC)
        if instant.astimezone(local.tzinfo).replace(tzinfo=None) != local.replace(tzinfo=None):
            return None
        return instant, zone_name
    except (ValueError, KeyError):
        return None


def wrestling_pages(path):
    rows = []
    page = 1
    while page <= 20:
        separator = "&" if "?" in path else "?"
        data = get_json(f"{WRESTLING_API}{path}{separator}per_page=100&page={page}")
        items = data.get("data")
        if not isinstance(items, list):
            raise ValueError("Unexpected wrestling feed response")
        rows.extend(items)
        pages = int((data.get("meta") or {}).get("total_pages", 1))
        if pages > 20:
            raise ValueError("Wrestling feed exceeded the page limit")
        if page >= pages:
            return rows
        page += 1
    raise ValueError("Wrestling feed exceeded the page limit")


@lru_cache(maxsize=1)
def wrestling_feed(start, end):
    # Share the requests across WWE, NXT, AEW and TNA. Cache errors for this run
    # as well, so an unavailable service is not requested once per promotion.
    try:
        first = (start - timedelta(days=1)).isoformat()
        last = (end + timedelta(days=1)).isoformat()
        listings = wrestling_pages(f"events?from={first}&to={last}")
        slots = wrestling_pages("schedule")
        return listings, slots, None
    except Exception as exc:
        return [], [], f"{type(exc).__name__}: {exc}"


def wrestling(start, end, *, league):
    listings, slots, error = wrestling_feed(start, end)
    if error:
        raise RuntimeError(error)
    found = {}
    for item in listings:
        promotion = item.get("promotion")
        if promotion not in WRESTLING_PROMOTIONS:
            continue
        title = item.get("title") or ""
        group = "WWE NXT" if promotion == "WWE" and re.search(r"\bNXT\b", title, re.I) else promotion
        if group != league or not item.get("event_date") or not title:
            continue
        local_day = date.fromisoformat(item["event_date"]).isoformat()
        key = "wrestling:event:" + (str(item["id"]) if item.get("id") is not None
                                    else stable_id(promotion, title, local_day, item.get("venue")))
        raw_status = (item.get("status") or "").lower()
        status = {"scheduled": "NS", "cancelled": "CANC", "canceled": "CANC",
                  "postponed": "PST"}.get(raw_status, "TBD")
        official = None
        if promotion == "AEW":
            official = match_aew_calendar(item, aew_official_calendar())
        local_start = wrestling_local_start(local_day, item.get("time_label"), item.get("city"))
        instant = official[1] if official else (local_start[0] if local_start else None)
        if instant:
            day, clock = instant.date().isoformat(), instant.strftime("%H:%M:%S")
            basis = "utc_from_official_organizer" if official else "utc_from_local_event_time"
        else:
            day, clock, basis = local_day, None, "organizer_local_date"
        if not in_window(day, start, end):
            continue
        row = event(key, "Wrestling", league, title, day, clock, status)
        row.update({
            "schedule_basis": "organizer_listing", "date_basis": basis,
            "organizer_local_date": local_day,
            "organizer_time_label": item.get("time_label"),
            "venue": item.get("venue"), "city": item.get("city"),
            "source_attribution": "SmackDownOnYou",
            "source_url": official[2] if official else (item.get("source_url") or item.get("url")),
            "feed_url": "https://smackdownonyou.com/api",
            "source_stale": bool(item.get("stale")),
        })
        if official or local_start:
            row["time_basis"] = "organizer_event_start"
            row["official_verified"] = bool(official)
        if local_start and not official:
            row["venue_timezone"] = local_start[1]
        found[key] = row

    for slot in slots:
        name = re.sub(r"[^a-z0-9]", "", (slot.get("name") or "").lower())
        show = WRESTLING_SHOWS.get(name)
        if not show or show[0] != slot.get("promotion") or show[1] != league:
            continue
        if slot.get("status") != "recurring":
            continue
        weekday = int(slot["weekday"])  # ISO weekday, Monday = 1
        if not 1 <= weekday <= 7:
            raise ValueError("Invalid wrestling TV weekday")
        zone = ZoneInfo(slot["timezone"])
        for day in window_days(start - timedelta(days=1), end + timedelta(days=1)):
            if day.isoweekday() != weekday:
                continue
            local = datetime.fromisoformat(f"{day.isoformat()}T{slot['local_time']}").replace(tzinfo=zone)
            instant = local.astimezone(UTC)
            utc_day = instant.date().isoformat()
            if not in_window(utc_day, start, end):
                continue
            key = f"wrestling:tv:{slot['id']}:{day.isoformat()}"
            row = event(key, "Wrestling", league, f"{show[2]} (usual US TV slot)",
                        utc_day, instant.strftime("%H:%M:%S"), "NS")
            row.update({
                "schedule_basis": "recurring_tv_slot", "confirmed": False,
                "network": slot.get("network"), "source_attribution": "SmackDownOnYou",
                "source_url": slot.get("source_url"),
                "feed_url": "https://smackdownonyou.com/api",
            })
            found[key] = row
    return list(found.values())


SOURCES.update({name: "https://smackdownonyou.com/api" for name in
                ("WWE", "WWE NXT", "AEW", "TNA", "ROH")})

# Ring of Honor has separate television and PPV listings on TVmaze.
def roh_tvmaze(start, end, *, show_id, group):
    episodes = get_json(f"https://api.tvmaze.com/shows/{show_id}/episodes?specials=1")
    if not isinstance(episodes, list):
        raise ValueError("Unexpected TVmaze episode response")
    found = {}
    for episode in episodes:
        if not episode.get("id"):
            continue
        local_day = episode.get("airdate")
        instant = None
        if episode.get("airstamp"):
            try:
                instant = parse_instant(episode["airstamp"])
            except (ValueError, TypeError):
                pass
        if instant:
            day, clock = instant.date().isoformat(), instant.strftime("%H:%M:%S")
        elif local_day:
            day, clock = date.fromisoformat(local_day).isoformat(), None
        else:
            continue
        if not in_window(day, start, end):
            continue
        name = episode.get("name") or "Episode"
        if group == "ROH TV":
            title = f"ROH on HonorClub - {name}"
        else:
            title = name if re.match(r"^(?:ROH\b|Ring of Honor\b)", name, re.I) else f"ROH {name}"
        key = f"tvmaze:roh:{episode['id']}"
        row = event(key, "Wrestling", "ROH", title, day, clock, "NS")
        row.update({
            "source_group": group, "schedule_basis": "broadcast_listing",
            "time_basis": "listed_broadcast", "confirmed": False,
            "broadcast_local_date": local_day,
            "source_attribution": "TVmaze",
            "source_url": episode.get("url") or f"https://www.tvmaze.com/shows/{show_id}",
            "license_url": "https://creativecommons.org/licenses/by-sa/4.0/",
        })
        if not instant:
            row["date_basis"] = "broadcast_local_date"
        found[key] = row
    return list(found.values())


def roh_name_key(title):
    title = re.sub(r"\b(?:ring of honor|roh)\b", "", title or "", flags=re.I)
    return re.sub(r"[^a-z0-9]", "", title.casefold())


def merge_roh_ppv_listings(events):
    # A promoter listing and a TVmaze PPV can describe the same show.
    # Keep the broadcast entry and attach the venue information when unique.
    broadcasts, listings = {}, {}
    for row in events:
        if row.get("league") != "ROH":
            continue
        if row.get("source_group") == "ROH PPV":
            key = (roh_name_key(row.get("title")), row.get("broadcast_local_date"))
            broadcasts.setdefault(key, []).append(row)
        elif row.get("schedule_basis") == "organizer_listing" and row.get("status") == "NS":
            key = (roh_name_key(row.get("title")), row.get("organizer_local_date"))
            listings.setdefault(key, []).append(row)
    remove = set()
    for key, cards in broadcasts.items():
        matching = listings.get(key, [])
        if not all(key) or len(cards) != 1 or len(matching) != 1:
            continue
        card, listing = cards[0], matching[0]
        for field in ("venue", "city", "organizer_time_label"):
            if listing.get(field):
                card[field] = listing[field]
        card["organizer_source_url"] = listing.get("source_url")
        remove.add(listing["id"])
    return [row for row in events if row["id"] not in remove]



SOURCES.update({
    "ROH TV": "https://www.tvmaze.com/shows/25153/ring-of-honor-wrestling",
    "ROH PPV": "https://www.tvmaze.com/shows/50187/ring-of-honor-ppv",
})



class PFLPageParser(HTMLParser):
    """Read event cards from PFL's public events page."""
    def __init__(self):
        super().__init__()
        self.div_depth = 0
        self.card = None
        self.card_depth = None
        self.capture = None
        self.cards = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if tag == "div":
            self.div_depth += 1
            if "event-hub" in classes:
                self.card = {"date_label": "", "time_label": "", "title": "",
                             "venue": "", "url": "", "button": ""}
                self.card_depth = self.div_depth
        if self.card is None:
            return
        if tag == "a" and "/event/" in (attrs.get("href") or ""):
            href = attrs["href"]
            self.card["url"] = href if href.startswith("http") else "https://pflmma.com" + href
            self.capture = (tag, "button")
        elif tag == "h6":
            field = "date_label" if not self.card["date_label"] else "time_label"
            self.capture = (tag, field)
        elif tag == "h3":
            self.capture = (tag, "title")
        elif tag == "p" and "mb-4" in classes:
            self.capture = (tag, "venue")

    def handle_data(self, data):
        if self.card is not None and self.capture:
            tag, field = self.capture
            self.card[field] += data

    def handle_endtag(self, tag):
        if self.capture and tag == self.capture[0]:
            self.capture = None
        if tag == "div" and self.card is not None and self.div_depth == self.card_depth:
            if self.card.get("title") and self.card.get("date_label"):
                self.cards.append({key: value.strip() for key, value in self.card.items()})
            self.card = None
            self.card_depth = None
        if tag == "div":
            self.div_depth = max(0, self.div_depth - 1)


class ONEEventsParser(HTMLParser):
    """Read event name, UTC timestamp and venue from ONE's events page."""
    def __init__(self):
        super().__init__()
        self.div_depth = 0
        self.card = None
        self.card_depth = None
        self.capture = None
        self.cards = []
        self.past_events = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if tag == "div":
            self.div_depth += 1
            if "simple-post-card" in classes and "is-event" in classes:
                self.card = {"title": "", "venue": "", "timestamp": "",
                             "url": "", "past": self.past_events}
                self.card_depth = self.div_depth
        if self.card is not None:
            if tag == "div" and attrs.get("data-timestamp"):
                self.card["timestamp"] = attrs["data-timestamp"]
            if tag == "div" and "location" in classes:
                self.capture = (tag, "venue")
            elif tag == "h3":
                self.capture = (tag, "title")
            elif tag == "span" and "title" in classes and not self.card["title"]:
                self.capture = (tag, "title")
            if tag == "a" and "/events/" in (attrs.get("href") or "") and not self.card["url"]:
                href = attrs["href"]
                self.card["url"] = href if href.startswith("http") else "https://www.onefc.com" + href
        elif tag in ("h2", "h3"):
            self.capture = (tag, "page_heading")

    def handle_data(self, data):
        if self.capture:
            tag, field = self.capture
            if field == "page_heading":
                self._heading = getattr(self, "_heading", "") + data
            elif self.card is not None:
                self.card[field] += data

    def handle_endtag(self, tag):
        if self.capture and tag == self.capture[0]:
            if self.capture[1] == "page_heading":
                heading = getattr(self, "_heading", "").strip().casefold()
                if heading == "past events":
                    self.past_events = True
                elif heading in ("upcoming events", "next event"):
                    self.past_events = False
                self._heading = ""
            self.capture = None
        if tag == "div" and self.card is not None and self.div_depth == self.card_depth:
            if self.card.get("title") and self.card.get("timestamp"):
                self.cards.append(dict(self.card))
            self.card = None
            self.card_depth = None
        if tag == "div":
            self.div_depth = max(0, self.div_depth - 1)


class BKFCEventsParser(HTMLParser):
    """Read event cards from BKFC's public upcoming-events page."""
    def __init__(self):
        super().__init__()
        self.div_depth = 0
        self.card = None
        self.card_depth = None
        self.location_depth = None
        self.capture = None
        self.cards = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if tag == "div":
            self.div_depth += 1
            if "events_item" in classes and attrs.get("role") == "listitem":
                self.card = {"title": "", "date_label": "", "local_datetime": "",
                             "venue": "", "url": ""}
                self.card_depth = self.div_depth
            elif self.card is not None and "events_card_location" in classes:
                self.location_depth = self.div_depth
            elif self.card is not None and any(c.startswith("events_card_location-") for c in classes):
                self.location_depth = self.div_depth - 1
        if self.card is None:
            return
        if tag == "p" and "events_card_date" in classes:
            self.capture = (tag, "date_label")
        elif tag == "div" and "data-event-date-est" in attrs:
            self.capture = (tag, "local_datetime")
        elif tag == "p" and self.location_depth is not None:
            self.capture = (tag, "venue")
        if tag == "a":
            href = attrs.get("href") or ""
            if "/events/" in href:
                if not self.card["url"]:
                    self.card["url"] = href if href.startswith("http") else "https://www.bkfc.com" + href
                if not self.card["title"]:
                    self.card["title"] = (attrs.get("data-event-context")
                                          or attrs.get("data-event-label")
                                          or attrs.get("aria-label") or "").strip()

    def handle_data(self, data):
        if self.card is not None and self.capture:
            self.card[self.capture[1]] += data

    def handle_endtag(self, tag):
        if self.capture and tag == self.capture[0]:
            self.capture = None
        if tag == "div" and self.card is not None:
            if self.location_depth == self.div_depth:
                self.location_depth = None
            if self.div_depth == self.card_depth:
                if self.card.get("date_label") and self.card.get("title"):
                    self.cards.append({key: value.strip() for key, value in self.card.items()})
                self.card = None
                self.card_depth = None
                self.location_depth = None
        if tag == "div":
            self.div_depth = max(0, self.div_depth - 1)


def event_date_near_window(label, start, end, year_hint=None):
    """Parse a date with no year by selecting the nearby calendar year."""
    label = " ".join((label or "").split()).strip()
    if not label:
        return None
    label = re.sub(r"^[A-Za-z]{3,9},?\s+", "", label)
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(label, fmt).date()
            if start - timedelta(days=1) <= parsed <= end + timedelta(days=1):
                return parsed
            return None
        except ValueError:
            pass
    formats = ("%B %d", "%b %d")
    years = [year_hint] if year_hint else range(start.year - 1, end.year + 2)
    candidates = []
    for year in years:
        if year is None:
            continue
        for fmt in formats:
            try:
                parsed = datetime.strptime(f"{label} {year}", fmt + " %Y").date()
                if start - timedelta(days=1) <= parsed <= end + timedelta(days=1):
                    candidates.append(parsed)
                break
            except ValueError:
                pass
    return candidates[0] if len(set(candidates)) == 1 else None


PFL_TIMEZONES = {
    "ET": "America/New_York", "EDT": "America/New_York", "EST": "America/New_York",
    "CT": "America/Chicago", "CDT": "America/Chicago", "CST": "America/Chicago",
    "MT": "America/Denver", "MDT": "America/Denver", "MST": "America/Denver",
    "PT": "America/Los_Angeles", "PDT": "America/Los_Angeles", "PST": "America/Los_Angeles",
    "AST": "Asia/Riyadh", "CAT": "Africa/Harare", "SAST": "Africa/Johannesburg",
    "ICT": "Asia/Bangkok", "JST": "Asia/Tokyo", "UTC": "UTC", "GMT": "UTC",
}


def pfl_start_time(label, local_day):
    """Convert PFL's labeled main-card start time to UTC."""
    parts = (label or "").split("|")
    text = parts[-1] if len(parts) > 1 else (label or "")
    match = re.search(r"(?i)\b(\d{1,2})(?::(\d{2}))?\s*([ap])m\s*([A-Z]{2,5})\b", text)
    if not match:
        return None
    zone = PFL_TIMEZONES.get(match.group(4).upper())
    if not zone:
        return None
    hour = int(match.group(1)) % 12 + (12 if match.group(3).lower() == "p" else 0)
    minute = int(match.group(2) or 0)
    local = datetime.combine(local_day, datetime.min.time()).replace(
        hour=hour, minute=minute, tzinfo=ZoneInfo(zone))
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        return None
    instant = local.astimezone(UTC)
    return instant.date().isoformat(), instant.strftime("%H:%M:%S"), zone


def bkfc_timezone(venue):
    """Return a venue timezone where the public listing identifies it."""
    value = (venue or "").upper()
    if re.search(r"\b(?:UK|UNITED KINGDOM|SHEFFIELD)\b", value):
        return "Europe/London"
    if "BAHAMAS" in value:
        return "America/Nassau"
    if "ITALY" in value or "MILAN" in value:
        return "Europe/Rome"
    state = re.search(r",\s*([A-Z]{2})\s*$", value)
    if state:
        state_zones = {
            **US_STATE_ZONES,
            "AZ": "America/Phoenix", "CA": "America/Los_Angeles",
            "CO": "America/Denver", "FL": "America/New_York",
            "NV": "America/Los_Angeles", "OR": "America/Los_Angeles",
            "TX": "America/Chicago",
        }
        return state_zones.get(state.group(1))
    return None


def event_listing_row(key, sport, league, title, day, clock, venue, source, source_url):
    row = event(key, sport, league, title, day, clock, "NS")
    row.update({
        "schedule_basis": "official_event_listing",
        "source_attribution": source,
        "source_url": source_url,
    })
    if venue:
        row["venue"] = venue
    return row


def pfl_events(start, end):
    html = get_text("https://pflmma.com/events")
    if "event-hub" not in html:
        raise ValueError("Unexpected PFL events page")
    parser = PFLPageParser()
    parser.feed(html)
    if not parser.cards:
        raise ValueError("No PFL event cards found")
    found = {}
    for card in parser.cards:
        hint = None
        year_match = re.search(r"20\d{2}", card.get("url") or "")
        if year_match:
            hint = int(year_match.group())
        local_day = event_date_near_window(card.get("date_label"), start, end, hint)
        if local_day is None:
            continue
        instant = pfl_start_time(card.get("time_label"), local_day)
        zone = None
        if instant:
            day, clock, zone = instant
        else:
            day, clock = local_day.isoformat(), None
        if not in_window(day, start, end):
            continue
        key = "pfl:" + stable_id(card.get("url"), card.get("title"), day)
        status = "FT" if "result" in card.get("button", "").casefold() else "NS"
        row = event_listing_row(key, "MMA", "PFL", card["title"], day, clock,
                                card.get("venue"), "PFL", card.get("url") or "https://pflmma.com/events")
        row["status"] = status
        row["organizer_local_date"] = local_day.isoformat()
        if zone:
            row["venue_timezone"] = zone
        if card.get("time_label"):
            row["organizer_time_label"] = card["time_label"]
        if not instant:
            row["date_basis"] = "organizer_local_date"
        found[key] = row
    return list(found.values())


def one_events(start, end):
    html = get_text("https://www.onefc.com/events/")
    if "data-timestamp" not in html:
        raise ValueError("Unexpected ONE Championship events page")
    parser = ONEEventsParser()
    parser.feed(html)
    if not parser.cards:
        raise ValueError("No ONE Championship event cards found")
    found = {}
    for card in parser.cards:
        try:
            instant = datetime.fromtimestamp(int(card["timestamp"]), UTC)
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        day = instant.date().isoformat()
        if not in_window(day, start, end):
            continue
        key = "one:" + stable_id(card.get("url"), card.get("title"), day)
        row = event_listing_row(key, "Combat Sports", "ONE Championship",
                                card["title"].strip(), day, instant.strftime("%H:%M:%S"),
                                card.get("venue"), "ONE Championship",
                                card.get("url") or "https://www.onefc.com/events/")
        if card.get("past"):
            row["status"] = "FT"
        found[key] = row
    return list(found.values())


def bkfc_events(start, end):
    html = get_text("https://www.bkfc.com/events")
    if "data-event-date-est" not in html:
        raise ValueError("Unexpected BKFC events page")
    parser = BKFCEventsParser()
    parser.feed(html)
    if not parser.cards:
        raise ValueError("No BKFC event cards found")
    found = {}
    for card in parser.cards:
        try:
            local = datetime.strptime(card["local_datetime"].strip(), "%B %d, %Y %I:%M %p")
        except (ValueError, KeyError):
            try:
                local = datetime.strptime(card["date_label"].strip(), "%B %d, %Y")
            except (ValueError, KeyError):
                continue
        venue = card.get("venue") or None
        zone = bkfc_timezone(venue)
        if local.time() != datetime.min.time() and zone:
            local = local.replace(tzinfo=ZoneInfo(zone))
            if local.utcoffset() != local.replace(fold=1).utcoffset():
                day, clock = local.date().isoformat(), None
                instant_data = None
            else:
                instant = local.astimezone(UTC)
                day, clock = instant.date().isoformat(), instant.strftime("%H:%M:%S")
                instant_data = True
        else:
            day, clock = local.date().isoformat(), None
            instant_data = None
        if not in_window(day, start, end):
            continue
        key = "bkfc:" + stable_id(card.get("url"), card.get("title"), day)
        row = event_listing_row(key, "Bare Knuckle Boxing", "BKFC", card["title"],
                                day, clock, venue, "BKFC",
                                card.get("url") or "https://www.bkfc.com/events")
        if instant_data is None:
            row["date_basis"] = "organizer_local_date"
        if zone:
            row["venue_timezone"] = zone
        if card.get("local_datetime"):
            row["organizer_time_label"] = card["local_datetime"]
        row["organizer_local_date"] = local.date().isoformat()
        found[key] = row
    return list(found.values())


SOURCES.update({
    "PFL": "https://pflmma.com/events",
    "ONE Championship": "https://www.onefc.com/events/",
    "BKFC": "https://www.bkfc.com/events",
})


FETCHERS = {
    "Premier League": premier_league, "EFL Championship": efl_championship, "NFL": nfl,
    "Boxing": boxing,
    "PFL": pfl_events, "ONE Championship": one_events, "BKFC": bkfc_events,
    "ROH TV": partial(roh_tvmaze, show_id=25153, group="ROH TV"),
    "ROH PPV": partial(roh_tvmaze, show_id=50187, group="ROH PPV"),
    **{name: partial(wrestling, league=name) for name in ("WWE", "WWE NXT", "AEW", "TNA", "ROH")},
    "Formula 1": formula_one, "MotoGP": motogp,
    "NASCAR Cup Series": nascar_cup, "UFC": ufc, "NHL": nhl, "NBA": nba,
    "MLB": mlb,
    "College Football": partial(college_scoreboard, path="football/college-football",
                                league="College Football", sport="American Football", group=90),
    "Men's College Basketball": partial(college_scoreboard, path="basketball/mens-college-basketball",
                                        league="Men's College Basketball", sport="Basketball", group=50),
    "Women's College Basketball": partial(college_scoreboard, path="basketball/womens-college-basketball",
                                          league="Women's College Basketball", sport="Basketball", group=50),
    "College Baseball": partial(college_scoreboard, path="baseball/college-baseball",
                               league="College Baseball", sport="Baseball"),
    "ATP Tennis": partial(tennis_tour, tour="atp", league="ATP Tennis"),
    "WTA Tennis": partial(tennis_tour, tour="wta", league="WTA Tennis"),
    **{name: partial(golf_tour, tour=tour, league=name) for tour, name in GOLF_TOURS.items()},
}


def main():
    global RUN_DEADLINE
    RUN_DEADLINE = time.monotonic() + 540
    METADATA_WARNINGS.clear()
    basketball_conferences.cache_clear()
    now = datetime.now(UTC)
    # Include yesterday and the next six UTC dates, for eight dates total.
    start, end = now.date() - timedelta(days=1), now.date() + timedelta(days=6)
    events, failed = [], []
    for league, fetch in FETCHERS.items():
        try:
            found = fetch(start, end)
            events.extend(found)
            print(f"{league}: {len(found)} events", flush=True)
        except Exception as exc:
            failed.append(league)
            print(f"{league}: FAILED ({type(exc).__name__}: {exc})", flush=True)

    if len(failed) == len(FETCHERS):
        print("All sources failed. Existing schedule retained.", file=sys.stderr)
        return 1

    if failed and OUTPUT.exists():
        # Keep only still-relevant previous events for the failed sources.
        with OUTPUT.open(encoding="utf-8") as f:
            previous = json.load(f)
        for item in previous.get("events", []):
            day = item.get("date_utc")
            if item.get("source_group", item.get("league")) in failed and isinstance(day, str) and in_window(day, start, end):
                events.append(item)

    if failed and not events:
        print("No usable events after a source failure. Existing schedule retained.", file=sys.stderr)
        return 1

    unique = {}
    for item in events:
        unique.setdefault(str(item["id"]), item)
    events = merge_roh_ppv_listings(list(unique.values()))
    restore_cached_conferences(events)
    events.sort(key=lambda e: (e["date_utc"], e.get("time_utc") or "", e["league"], str(e["id"])))
    payload = {
        "generated_at_utc": now.isoformat().replace("+00:00", "Z"),
        "window_utc": {"start": start.isoformat(), "end": end.isoformat()},
        "source": "multi-source", "sources": SOURCES,
        "partial_fallback": bool(failed), "failed_leagues": failed,
        "metadata_warnings": sorted(METADATA_WARNINGS),
        "filter_options": {"college_basketball": college_basketball_filter_options(events)},
        "events": events,
    }
    temporary = OUTPUT.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(temporary, OUTPUT)
    print(f"Wrote {len(events)} events to {OUTPUT.name}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
