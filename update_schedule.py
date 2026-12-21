import json
import os
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests

API_KEY = os.environ.get("TSDB_API_KEY", "123")
BASE_V1 = f"https://www.thesportsdb.com/api/v1/json/{API_KEY}"
OUTPUT_PATH = Path("schedule.json")

# Pacing and safety limits
INTER_LEAGUE_DELAY_SECONDS = 2.5   # Keeps requests well below burst limits even if you add more leagues
MAX_JOB_RUNTIME_SECONDS = 240.0    # Hard cap (4 minutes) so retries can't stall the runner
RETRY_STATUS_CODES = {429, 500, 502, 503, 504}

TARGETS = [
    {"sport": "Football", "league": "Premier League", "league_id": "4328", "season": "2026-2027"},
    {"sport": "NFL", "league": "NFL", "league_id": "4391", "season": "2026"},
    {"sport": "Motorsport", "league": "Formula 1", "league_id": "4370", "season": "2026"},
    {"sport": "Motorsport", "league": "MotoGP", "league_id": "4407", "season": "2026"},
]


def load_existing_schedule() -> dict | None:
    if not OUTPUT_PATH.exists():
        return None
    try:
        return json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Warn: could not read existing schedule.json ({exc})")
        return None


def sleep_within_deadline(seconds: float, deadline: float) -> bool:
    """Sleep up to `seconds`, but return False if doing so would pass `deadline`."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    time.sleep(min(seconds, remaining))
    return time.monotonic() < deadline


def fetch_season_events(
    league_id: str,
    league_name: str,
    season: str,
    deadline: float,
    max_retries: int = 4,
) -> tuple[bool, list[dict]]:
    url = f"{BASE_V1}/eventsseason.php"

    for attempt in range(max_retries + 1):
        if time.monotonic() >= deadline:
            print(f"Error: {league_name} skipped—job runtime cap reached")
            return False, []

        try:
            resp = requests.get(
                url,
                params={"id": league_id, "s": season},
                headers={"User-Agent": "Mozilla/5.0 (compatible; ScheduleUpdater/1.0)"},
                timeout=30,
            )
            status = resp.status_code

            if status in RETRY_STATUS_CODES:
                if attempt == max_retries:
                    print(f"Error: {league_name} hit HTTP {status} after {max_retries + 1} attempts")
                    return False, []

                retry_after = resp.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    delay = min(float(retry_after), 65.0)
                else:
                    delay = min(2.0 * (2 ** attempt) + random.uniform(0.2, 1.0), 35.0)

                print(f"Warn: {league_name} HTTP {status}; retrying in {delay:.1f}s (attempt {attempt + 1}/{max_retries})")
                if not sleep_within_deadline(delay, deadline):
                    print(f"Error: {league_name} aborted retry—job runtime cap reached")
                    return False, []
                continue

            resp.raise_for_status()
            data = resp.json() or {}
            events = data.get("events") or []
            print(f"OK: {league_name} HTTP {status}, raw events={len(events)}")
            return True, events

        except (requests.RequestException, ValueError) as exc:
            if attempt == max_retries:
                print(f"Error: {league_name} failed after {max_retries + 1} attempts ({exc})")
                return False, []

            delay = min(2.0 * (2 ** attempt) + random.uniform(0.2, 1.0), 35.0)
            print(f"Warn: {league_name} error ({exc}); retrying in {delay:.1f}s")
            if not sleep_within_deadline(delay, deadline):
                print(f"Error: {league_name} aborted retry—job runtime cap reached")
                return False, []

    return False, []


def normalize_events(target: dict, raw_events: list[dict], start_date: str, end_date: str) -> list[dict]:
    normalized = []
    for ev in raw_events:
        date_str = ev.get("dateEvent")
        if not date_str or not (start_date <= date_str <= end_date):
            continue

        normalized.append({
            "id": ev.get("idEvent"),
            "sport": target["sport"],
            "league": target["league"],
            "title": ev.get("strEvent"),
            "date_utc": date_str,
            "time_utc": ev.get("strTime") or "00:00:00",
            "status": ev.get("strStatus") or "NS",
            "thumb": ev.get("strThumb"),
        })
    return normalized


def main() -> None:
    deadline = time.monotonic() + MAX_JOB_RUNTIME_SECONDS
    now_utc = datetime.now(timezone.utc)
    start_date = now_utc.strftime("%Y-%m-%d")
    end_date = (now_utc + timedelta(days=6)).strftime("%Y-%m-%d")

    existing = load_existing_schedule()
    existing_events = existing.get("events", []) if isinstance(existing, dict) else []

    merged_events: list[dict] = []
    any_failed = False

    for index, target in enumerate(TARGETS):
        # Pace between requests (skip delay before the very first league)
        if index > 0 and not sleep_within_deadline(INTER_LEAGUE_DELAY_SECONDS, deadline):
            print(f"Warn: runtime cap reached before fetching {target['league']}")
            ok, raw_events = False, []
        else:
            ok, raw_events = fetch_season_events(target["league_id"], target["league"], target["season"], deadline)

        if ok:
            merged_events.extend(normalize_events(target, raw_events, start_date, end_date))
        else:
            any_failed = True
            fallback = [
                ev for ev in existing_events
                if ev.get("league") == target["league"]
                and start_date <= (ev.get("date_utc") or "") <= end_date
            ]
            print(f"Fallback: keeping {len(fallback)} cached events for {target['league']}")
            merged_events.extend(fallback)

    deduped: dict[str, dict] = {}
    for ev in merged_events:
        key = str(ev.get("id") or f"{ev.get('league')}-{ev.get('title')}-{ev.get('date_utc')}")
        deduped[key] = ev

    events = sorted(
        deduped.values(),
        key=lambda x: (x.get("date_utc") or "", x.get("time_utc") or "", x.get("league") or ""),
    )

    if any_failed and not events and existing is not None:
        print("Aborting write: all fetches failed and no cached events remained; preserving schedule.json")
        return

    output = {
        "generated_at_utc": now_utc.isoformat(),
        "window_utc": {"start": start_date, "end": end_date},
        "source": "thesportsdb",
        "partial_fallback": any_failed,
        "events": events,
    }

    OUTPUT_PATH.write_text(json.dumps(output, indent=2), encoding="utf-8")
    print(f"Wrote {len(events)} events to {OUTPUT_PATH} (partial_fallback={any_failed})")


if __name__ == "__main__":
    main()
