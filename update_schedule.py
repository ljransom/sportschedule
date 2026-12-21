"""Build a rolling seven-day schedule using TheSportsDB's free v1 key."""
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

BASE_URL = "https://www.thesportsdb.com/api/v1/json/123"
OUTPUT_PATH = Path(__file__).resolve().with_name("schedule.json")
TARGETS = [
    {"sport": "Football", "league": "Premier League", "id": "4328"},
    {"sport": "NFL", "league": "NFL", "id": "4391"},
    {"sport": "Motorsport", "league": "Formula 1", "id": "4370"},
    {"sport": "Motorsport", "league": "MotoGP", "id": "4407"},
]
MIN_REQUEST_INTERVAL = 2.5
MAX_RUNTIME = 300
RETRY_STATUSES = {429, 500, 502, 503, 504}


class SportsDB:
    def __init__(self, session):
        self.session = session
        self.deadline = time.monotonic() + MAX_RUNTIME
        self.last_request = None

    def remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("The request time limit was reached")
        return remaining

    def wait(self, seconds):
        if seconds >= self.remaining():
            raise RuntimeError("The request time limit was reached")
        if seconds > 0:
            time.sleep(seconds)

    def get_events(self, endpoint, params):
        for attempt in range(4):
            if self.last_request is not None:
                self.wait(max(0, MIN_REQUEST_INTERVAL -
                              (time.monotonic() - self.last_request)))
            self.last_request = time.monotonic()
            delay = min(2 ** (attempt + 1), 30)
            try:
                response = self.session.get(
                    f"{BASE_URL}/{endpoint}",
                    params=params,
                    timeout=min(20, self.remaining()),
                )
            except requests.exceptions.RequestException as exc:
                error = str(exc)
            else:
                if response.status_code in RETRY_STATUSES:
                    error = f"HTTP {response.status_code}"
                    retry_after = response.headers.get("Retry-After", "")
                    if retry_after.isdigit():
                        delay = max(delay, int(retry_after))
                else:
                    response.raise_for_status()
                    payload = response.json()
                    if not isinstance(payload, dict) or "events" not in payload:
                        raise RuntimeError(f"{endpoint}: unexpected response")
                    events = payload["events"]
                    if events is None:
                        return []
                    if not isinstance(events, list) or any(
                        not isinstance(event, dict) for event in events
                    ):
                        raise RuntimeError(f"{endpoint}: invalid events")
                    return events
            if attempt == 3:
                raise RuntimeError(f"{endpoint} failed: {error}")
            print(f"Retrying {endpoint} after {error}", flush=True)
            self.wait(delay)
        raise RuntimeError("Request failed")


def check_league(events, league_id):
    for event in events:
        if str(event.get("idLeague") or "") != league_id:
            raise RuntimeError(f"Unexpected league in response for {league_id}")
        if not event.get("idEvent") or not event.get("dateEvent"):
            raise RuntimeError(f"Missing event ID or date for {league_id}")


def collect_events(api, league_id, start, end):
    """Expand capped day results using their round and season."""
    rounds = {}
    found = {}
    day = start
    while day <= end:
        date = day.isoformat()
        events = api.get_events("eventsday.php", {"d": date, "l": league_id})
        check_league(events, league_id)
        if any(event["dateEvent"] != date for event in events):
            raise RuntimeError(f"Unexpected date for {league_id} on {date}")

        if len(events) >= 3:
            expanded = {}
            for event in events:
                round_number = event.get("intRound")
                season = event.get("strSeason")
                if round_number is None or str(round_number) == "" or not season:
                    raise RuntimeError(
                        f"Cannot expand capped result for {league_id} on {date}"
                    )
                key = (str(round_number), str(season))
                if key not in rounds:
                    round_events = api.get_events(
                        "eventsround.php",
                        {"id": league_id, "r": key[0], "s": key[1]},
                    )
                    check_league(round_events, league_id)
                    rounds[key] = round_events
                round_events = rounds[key]
                ids = {str(item["idEvent"]) for item in round_events}
                if str(event["idEvent"]) not in ids:
                    raise RuntimeError(
                        f"Round lookup did not include {event['idEvent']}"
                    )
                for item in round_events:
                    if item["dateEvent"] == date:
                        expanded[str(item["idEvent"])] = item
            events = list(expanded.values())

        for event in events:
            found[str(event["idEvent"])] = event
        day += timedelta(days=1)
    return list(found.values())


def normalize(target, event):
    return {
        "id": event.get("idEvent"),
        "sport": target["sport"],
        "league": target["league"],
        "title": event.get("strEvent"),
        "date_utc": event.get("dateEvent"),
        "time_utc": event.get("strTime") or None,
        "status": event.get("strStatus") or "NS",
        "thumb": event.get("strThumb"),
    }


def main():
    now = datetime.now(timezone.utc)
    start = now.date()
    end = start + timedelta(days=6)
    events = []
    with requests.Session() as session:
        api = SportsDB(session)
        for target in TARGETS:
            raw = collect_events(api, target["id"], start, end)
            print(f"{target['league']}: {len(raw)} events", flush=True)
            events.extend(normalize(target, event) for event in raw)

    events.sort(key=lambda event: (
        event["date_utc"] or "", event["time_utc"] or "", event["league"]
    ))
    output = {
        "generated_at_utc": now.isoformat(),
        "window_utc": {"start": start.isoformat(), "end": end.isoformat()},
        "source": "thesportsdb",
        "partial_fallback": False,
        "events": events,
    }
    temporary = OUTPUT_PATH.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n",
                         encoding="utf-8")
    temporary.replace(OUTPUT_PATH)
    print(f"Wrote {len(events)} events to {OUTPUT_PATH.name}")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, requests.exceptions.RequestException, ValueError, OSError) as exc:
        print(f"Schedule update failed; existing schedule retained: {exc}",
              file=sys.stderr)
        sys.exit(1)
