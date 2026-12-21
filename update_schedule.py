"""Build a seven-day schedule with TheSportsDB's free v1 key."""
import json
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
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
REQUEST_INTERVAL = 3.5
MAX_RUNTIME = 660
RETRY_STATUSES = {429, 500, 502, 503, 504}


def retry_after_seconds(value):
    if not value:
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        pass
    try:
        until = parsedate_to_datetime(value)
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return max(0, (until - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0


class SportsDB:
    def __init__(self, session):
        self.session = session
        self.deadline = time.monotonic() + MAX_RUNTIME
        self.next_request_at = 0

    def wait_for_slot(self):
        now = time.monotonic()
        delay = max(0, self.next_request_at - now)
        if now + delay >= self.deadline:
            raise RuntimeError("Request time limit reached")
        if delay > 0:
            time.sleep(delay)
        if time.monotonic() >= self.deadline:
            raise RuntimeError("Request time limit reached")
        self.next_request_at = time.monotonic() + REQUEST_INTERVAL

    def get_events(self, endpoint, params):
        for attempt in range(4):
            self.wait_for_slot()
            print(f"Fetching {endpoint} {params}", flush=True)
            try:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError("Request time limit reached")
                response = self.session.get(
                    f"{BASE_URL}/{endpoint}", params=params,
                    timeout=min(15, remaining),
                )
            except requests.exceptions.RequestException as exc:
                error = str(exc)
                delay = min(2 ** (attempt + 1), 30)
            else:
                if response.status_code in RETRY_STATUSES:
                    error = f"HTTP {response.status_code}"
                    if response.status_code == 429:
                        delay = max(60, retry_after_seconds(
                            response.headers.get("Retry-After")
                        )) + random.uniform(0, 2)
                    else:
                        delay = max(
                            min(2 ** (attempt + 1), 30),
                            retry_after_seconds(response.headers.get("Retry-After")),
                        )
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

            # Retain the cooldown even if this league exhausts its retries.
            self.next_request_at = max(
                self.next_request_at, time.monotonic() + delay
            )
            print(f"{endpoint}: {error}; waiting at least {delay:.0f}s",
                  flush=True)
            if attempt == 3:
                raise RuntimeError(f"{endpoint} failed after four attempts: {error}")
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


def load_existing():
    if not OUTPUT_PATH.exists():
        return []
    try:
        data = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
        events = data.get("events", []) if isinstance(data, dict) else []
        return [event for event in events if isinstance(event, dict)] if isinstance(events, list) else []
    except (OSError, ValueError) as exc:
        print(f"Could not read cached schedule: {exc}", flush=True)
        return []


def main():
    now = datetime.now(timezone.utc)
    start = now.date()
    end = start + timedelta(days=6)
    existing = load_existing()
    events = []
    failed = []
    completed = 0
    with requests.Session() as session:
        api = SportsDB(session)
        for target in TARGETS:
            league = target["league"]
            try:
                raw = collect_events(api, target["id"], start, end)
            except (RuntimeError, requests.exceptions.RequestException, ValueError) as exc:
                failed.append(league)
                cached = [
                    event for event in existing
                    if event.get("league") == league
                    and start.isoformat() <= (event.get("date_utc") or "") <= end.isoformat()
                ]
                events.extend(cached)
                print(f"::warning::{league} could not be refreshed; "
                      f"keeping {len(cached)} cached events. {exc}", flush=True)
                continue
            completed += 1
            print(f"{league}: {len(raw)} events", flush=True)
            events.extend(normalize(target, event) for event in raw)

    if completed == 0 or (failed and not events):
        raise RuntimeError("No usable schedule was fetched; existing file retained")

    events.sort(key=lambda event: (
        event.get("date_utc") or "", event.get("time_utc") or "",
        event.get("league") or ""
    ))
    output = {
        "generated_at_utc": now.isoformat(),
        "window_utc": {"start": start.isoformat(), "end": end.isoformat()},
        "source": "thesportsdb",
        "partial_fallback": bool(failed),
        "failed_leagues": failed,
        "events": events,
    }
    temporary = OUTPUT_PATH.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(output, indent=2, ensure_ascii=False) + "\n",
                         encoding="utf-8")
    temporary.replace(OUTPUT_PATH)
    print(f"Wrote {len(events)} events; failed leagues: {failed}", flush=True)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, requests.exceptions.RequestException, ValueError, OSError) as exc:
        print(f"Schedule update failed: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)

