#!/usr/bin/env python3
"""2026-09-18
Live score poller -- run hourly via .github/workflows/fetch-scores.yml.

Overlays home/away scores + game status onto the games already listed in
data/ncaaf_dashboard.json (CFB), data/nfl_dashboard.json (NFL),
data/mlb_dashboard.json (MLB), data/nba_dashboard.json (NBA),
data/ncaamb_dashboard.json (NCAAMB), and data/nhl_dashboard.json (NHL),
which build_ncaaf_dashboard.py / build_nfl_dashboard.py /
build_mlb_dashboard.py / build_nba_dashboard.py /
build_ncaamb_dashboard.py / build_nhl_dashboard.py produce once a day.
This script is intentionally lightweight and kept separate from those
daily builds: it does NOT touch odds, AP rankings, probable pitchers, or
Gemini predictions -- it just looks up each game's current score by the
same game id the daily build already assigned, and writes a small
overlay file, data/scores.json, that index.html / nfl.html / mlb.html /
nba.html / ncaamb.html / nhl.html / picks.html fetch and merge in
client-side. Keeping this separate means scores can refresh hourly (or
more) without hitting SharpAPI's or Gemini's much tighter rate limits.

Score sources (matched by the exact game id already in each dashboard --
every sport, including CFB, since build_ncaaf_dashboard.py assigns
ESPN's own event id directly):
    CFB    - ESPN's public college-football scoreboard endpoint (no key
             required). Chosen over CollegeFootballData.com (CFBD)
             specifically because CFBD only ever reports final scores
             -- no in-progress quarter/clock --
             while ESPN's status.type.shortDetail gives a real
             "8:42 - 3rd" while a game is live.
    NFL    - ESPN's public scoreboard endpoint (same one
             build_nfl_dashboard.py uses for schedule; no key required).
    MLB    - ESPN's public baseball scoreboard endpoint (same one
             build_mlb_dashboard.py uses for schedule; no key required).
             Matched directly by event id, same as NFL, since
             build_mlb_dashboard.py's game ids already come from ESPN.
    NBA    - ESPN's public basketball scoreboard endpoint (same one
             build_nba_dashboard.py uses for schedule; no key required).
             Matched directly by event id, day-based like MLB.
    NCAAMB - ESPN's public men's-college-basketball scoreboard endpoint
             (same one build_ncaamb_dashboard.py uses for schedule; no
             key required). Matched directly by event id, day-based like
             MLB/NBA.
    NHL    - ESPN's public hockey scoreboard endpoint (same one
             build_nhl_dashboard.py uses for schedule; no key required).
             Matched directly by event id, day-based like MLB/NBA/NCAAMB.

Env vars required: none -- all six sources use ESPN's public endpoints.

Usage:
    python scripts/fetch_scores.py
    python scripts/fetch_scores.py --ncaaf-dashboard data/ncaaf_dashboard.json \\
        --nfl-dashboard data/nfl_dashboard.json \\
        --mlb-dashboard data/mlb_dashboard.json \\
        --nba-dashboard data/nba_dashboard.json \\
        --ncaamb-dashboard data/ncaamb_dashboard.json \\
        --nhl-dashboard data/nhl_dashboard.json --out data/scores.json
"""

import argparse
import json
import os
from datetime import datetime, timezone

import requests

from common import log

ESPN_CFB_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard"
ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
ESPN_MLB_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/baseball/mlb/scoreboard"
ESPN_NBA_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
ESPN_NCAAMB_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard"
ESPN_NHL_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard"
REQUEST_TIMEOUT = 20


# ---------------------------------------------------------------------------
# Reading the existing dashboards to know which games/weeks to check
# ---------------------------------------------------------------------------

def load_json(path):
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def load_previous_scores(path):
    """Read the existing scores.json (previous run's output), or empty
    cfb/nfl dicts if it doesn't exist yet or can't be parsed.

    Used so scores for a week that's aged out of the current dashboard's
    rolling 2-week window (and is therefore no longer requested from
    CFBD/ESPN this run) don't just vanish from scores.json -- see the
    merge in main() below.
    """
    data = load_json(path)
    if not data:
        return {"cfb": {}, "nfl": {}, "mlb": {}, "nba": {}, "ncaamb": {}, "nhl": {}}
    return {
        "cfb": data.get("cfb", {}) or {},
        "nfl": data.get("nfl", {}) or {},
        "mlb": data.get("mlb", {}) or {},
        "nba": data.get("nba", {}) or {},
        "ncaamb": data.get("ncaamb", {}) or {},
        "nhl": data.get("nhl", {}) or {},
    }


# ESPN status.type.name values that mean the game was voided rather than
# actually played -- these still come back with state == "post" (and a
# lingering 0-0 score from the two competitors), so without this check a
# postponed/canceled game gets treated as a completed 0-0 final and shows
# a green "0 - 0" score badge on the dashboard.
VOID_STATUS_NAMES = {
    "STATUS_POSTPONED",
    "STATUS_CANCELED",
    "STATUS_SUSPENDED",
    "STATUS_FORFEIT",
}


def score_fields_for_status(status, home_score_raw, away_score_raw):
    """Given an ESPN status.type dict and the raw home/away score strings,
    return (home_score, away_score, status_label) with scores blanked out
    for postponed/canceled/suspended games so they don't render as a fake
    final score.
    """
    if status.get("name") in VOID_STATUS_NAMES:
        return None, None, "postponed"
    state = status.get("state")  # "pre" / "in" / "post"
    home_score = int(home_score_raw) if home_score_raw is not None else None
    away_score = int(away_score_raw) if away_score_raw is not None else None
    return home_score, away_score, ("final" if state == "post" else "in_progress")


def iter_games(dashboard):
    """Yield (week_number, game_dict) for every game in a dashboard payload."""
    if not dashboard:
        return
    for week in dashboard.get("weeks", []):
        for day in week.get("days", []):
            for slot in day.get("time_slots", []):
                for g in slot.get("games", []):
                    yield week["week"], g


def distinct_weeks(dashboard):
    return sorted({week for week, _ in iter_games(dashboard)})


def weeks_needing_refresh(dashboard, previous_scores):
    """Which week numbers are still worth asking CFBD/ESPN about.

    Now that dashboard.json/nfl_dashboard.json keep every week ever built
    (see merge_weeks() in common.py) instead of aging old ones out, a naive
    "refetch every week in the file" would re-poll the entire season's
    worth of already-final games every single hour forever -- wasted CFBD
    calls and an ever-growing runtime for zero benefit, since a final score
    doesn't change. A week is skipped only when every game in it already
    has a "final" status recorded in the previous run's scores.json; any
    week with an unplayed/in-progress game, or a game we've never fetched a
    score for at all, still gets checked every run.
    """
    by_week = {}
    for week, g in iter_games(dashboard):
        by_week.setdefault(week, []).append(g)

    weeks = []
    for week, games in by_week.items():
        all_final = games and all(
            (previous_scores.get(str(g.get("id")), {}) or {}).get("status") == "final"
            for g in games
        )
        if not all_final:
            weeks.append(week)
    return sorted(weeks)


# ---------------------------------------------------------------------------
# CFB scores (ESPN public college-football scoreboard)
# ---------------------------------------------------------------------------

def espn_get_cfb_scoreboard(dates_param):
    resp = requests.get(
        ESPN_CFB_SCOREBOARD_URL,
        params={"dates": dates_param, "groups": 80, "limit": 500},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def _cfb_dates_and_ids_needing_scores(dashboard, weeks_to_fetch):
    """Return {date_str ("YYYYMMDD"): set of game-id strings} for the given
    week numbers of the CFB dashboard (every week if weeks_to_fetch is
    None), keyed per CALENDAR DAY (not per week) so each day can be
    requested from ESPN as its own single-date request.

    Previously this fetched one ESPN request per WEEK, covering the whole
    date range spanned by whichever weeks still needed a refresh. That
    broke in two ways: (1) when more than one week needed refreshing at
    once (e.g. the current week and next week), their ranges got merged
    into one combined request spanning both -- and (2) even a single
    week's own range can span many days (week 1 ran Aug 29 - Sep 7, 10
    days, because of a lone MAC Tuesday/Wednesday game). Either way,
    ESPN's college-football scoreboard endpoint returns an outright
    `400 Bad Request` for a `dates=` range once it's too wide -- confirmed
    from a real run's log ("400 Client Error: Bad Request ... dates=
    20260917-20260926"). That exception was being caught and logged as a
    WARNING, then the whole request's worth of games (every week involved,
    finished or not) silently got zero scores. Per-day requests (one exact
    YYYYMMDD each, never a range) sidestep the width limit entirely and
    match how MLB/NBA/NCAAMB/NHL already fetch scores below."""
    by_date = {}
    if not dashboard:
        return by_date
    wanted = set(weeks_to_fetch) if weeks_to_fetch is not None else None
    for week in dashboard.get("weeks", []):
        if wanted is not None and (week["week"] not in wanted
                or week.get("season_type") not in (None, dashboard.get("season_type"))):
            continue
        for day in week.get("days", []):
            date_str = (day.get("date") or "").replace("-", "")
            if not date_str:
                continue
            ids = by_date.setdefault(date_str, set())
            for slot in day.get("time_slots", []):
                for g in slot.get("games", []):
                    game_id = g.get("id")
                    if game_id is not None:
                        ids.add(str(game_id))
    return {d: ids for d, ids in by_date.items() if ids}


def fetch_cfb_scores(dashboard, weeks_to_fetch=None):
    """Return {game_id: {home_score, away_score, status, status_detail}}.

    Sourced from ESPN's public college-football scoreboard, matched
    directly by ESPN's own event id -- build_ncaaf_dashboard.py has
    pulled the CFB schedule (and therefore every game's id) straight
    from ESPN since this project's first season, so there's no legacy
    CFBD-numbered id scheme to reconcile here, same as NFL/MLB/NBA/
    NCAAMB/NHL below.

    `weeks_to_fetch` restricts which week numbers are pulled from the
    dashboard (see weeks_needing_refresh()); defaults to every week in
    the dashboard if not given. Issues one ESPN request per CALENDAR DAY
    (a single exact date, never a range) -- see
    _cfb_dates_and_ids_needing_scores() for why a date range isn't safe
    here even scoped to one week.
    """
    scores = {}
    if not dashboard:
        return scores

    per_date = _cfb_dates_and_ids_needing_scores(dashboard, weeks_to_fetch)
    if not per_date:
        return scores

    for date_str, ids_needed in sorted(per_date.items()):
        log(f"CFB scores: fetching ESPN scoreboard for {date_str}...")
        try:
            payload = espn_get_cfb_scoreboard(date_str)
        except requests.RequestException as e:
            log(f"  WARNING: couldn't fetch CFB scores for {date_str} from ESPN: {e}")
            continue

        events = payload.get("events", [])
        returned_ids = {str(e.get("id")) for e in events if e.get("id") is not None}
        matched_ids = returned_ids & ids_needed
        missing_ids = ids_needed - returned_ids
        log(f"  {date_str}: ESPN returned {len(events)} event(s); "
            f"{len(matched_ids)}/{len(ids_needed)} of our game id(s) present"
            + (f"; MISSING from response: {sorted(missing_ids)}" if missing_ids else ""))
        if not events:
            # Dump whatever top-level keys/error info came back instead of
            # just "0 events" -- if ESPN 200'd with an error/empty body for
            # this date, this is the only way to tell from the log.
            log(f"  {date_str}: raw payload keys: {list(payload.keys())}"
                + (f", payload: {json.dumps(payload)[:500]}" if len(payload) <= 3 else ""))

        for event in events:
            game_id = event.get("id")
            if game_id is None or str(game_id) not in ids_needed:
                continue
            comp = (event.get("competitions") or [{}])[0]
            competitors = comp.get("competitors", [])
            home_c = next((c for c in competitors if c.get("homeAway") == "home"), None)
            away_c = next((c for c in competitors if c.get("homeAway") == "away"), None)
            if not home_c or not away_c:
                continue

            status = event.get("status", {}).get("type", {})
            state = status.get("state")  # "pre" / "in" / "post"
            if state == "pre":
                log(f"  {date_str}: game {game_id} present but still 'pre' -- odd if it's "
                    f"a game that should already be final")
                continue  # hasn't started -- nothing to overlay yet

            home_score, away_score, game_status = score_fields_for_status(
                status, home_c.get("score"), away_c.get("score")
            )
            scores[str(game_id)] = {
                "home_score": home_score,
                "away_score": away_score,
                "status": game_status,
                "status_detail": status.get("shortDetail") or status.get("detail"),
            }
    return scores


# ---------------------------------------------------------------------------
# NFL scores (ESPN public scoreboard)
# ---------------------------------------------------------------------------

def espn_get_scoreboard(year, week, season_type):
    resp = requests.get(
        ESPN_SCOREBOARD_URL,
        params={"dates": year, "week": week, "seasontype": season_type, "limit": 100},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def fetch_nfl_scores(dashboard, weeks_to_fetch=None):
    """Return {game_id: {home_score, away_score, status, status_detail}}.

    `weeks_to_fetch` restricts which week numbers are actually requested
    from ESPN (see weeks_needing_refresh()); defaults to every week in the
    dashboard if not given.
    """
    scores = {}
    if not dashboard:
        return scores

    year = dashboard.get("season")
    season_type = dashboard.get("season_type", 1)
    weeks = weeks_to_fetch if weeks_to_fetch is not None else distinct_weeks(dashboard)
    for week in weeks:
        log(f"NFL scores: fetching week {week}...")
        try:
            payload = espn_get_scoreboard(year, week, season_type)
        except requests.RequestException as e:
            log(f"  WARNING: couldn't fetch NFL scores for week {week}: {e}")
            continue

        for event in payload.get("events", []):
            game_id = event.get("id")
            if game_id is None:
                continue
            comp = (event.get("competitions") or [{}])[0]
            competitors = comp.get("competitors", [])
            home = next((c for c in competitors if c.get("homeAway") == "home"), None)
            away = next((c for c in competitors if c.get("homeAway") == "away"), None)
            if not home or not away:
                continue

            status = event.get("status", {}).get("type", {})
            state = status.get("state")  # "pre" / "in" / "post"
            if state == "pre":
                continue  # hasn't started -- nothing to overlay yet

            home_score, away_score, game_status = score_fields_for_status(
                status, home.get("score"), away.get("score")
            )
            scores[str(game_id)] = {
                "home_score": home_score,
                "away_score": away_score,
                "status": game_status,
                "status_detail": status.get("shortDetail") or status.get("detail"),
            }
    return scores


# ---------------------------------------------------------------------------
# Day-based scores (ESPN public scoreboard) -- shared by MLB, NBA, and
# NCAAMB, which are all built one calendar day at a time by their
# respective build_*_dashboard.py (see each script's own module
# docstring). All three use ESPN's own event id directly as the game id,
# so -- unlike CFB -- no fuzzy team-name matching is needed here, just a
# per-day scoreboard fetch keyed by that same id.
# ---------------------------------------------------------------------------

def espn_get_day_scoreboard(url, date_str, extra_params=None):
    params = {"dates": date_str, "limit": 500}
    if extra_params:
        params.update(extra_params)
    resp = requests.get(url, params=params, timeout=REQUEST_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def fetch_day_based_scores(dashboard, label, url, weeks_to_fetch=None, extra_params=None):
    """Return {game_id: {home_score, away_score, status, status_detail}}.

    `weeks_to_fetch` here is really a list of dates (the day-based build
    scripts use each day's YYYYMMDD as its "week" number), so this
    fetches one ESPN scoreboard request per day that still needs a
    refresh.
    """
    scores = {}
    if not dashboard:
        return scores

    days = weeks_to_fetch if weeks_to_fetch is not None else distinct_weeks(dashboard)
    for day_num in days:
        date_str = str(day_num)
        log(f"{label} scores: fetching {date_str}...")
        try:
            payload = espn_get_day_scoreboard(url, date_str, extra_params=extra_params)
        except requests.RequestException as e:
            log(f"  WARNING: couldn't fetch {label} scores for {date_str}: {e}")
            continue

        for event in payload.get("events", []):
            game_id = event.get("id")
            if game_id is None:
                continue
            comp = (event.get("competitions") or [{}])[0]
            competitors = comp.get("competitors", [])
            home = next((c for c in competitors if c.get("homeAway") == "home"), None)
            away = next((c for c in competitors if c.get("homeAway") == "away"), None)
            if not home or not away:
                continue

            status = event.get("status", {}).get("type", {})
            state = status.get("state")  # "pre" / "in" / "post"
            if state == "pre":
                continue  # hasn't started -- nothing to overlay yet

            home_score, away_score, game_status = score_fields_for_status(
                status, home.get("score"), away.get("score")
            )
            scores[str(game_id)] = {
                "home_score": home_score,
                "away_score": away_score,
                "status": game_status,
                "status_detail": status.get("shortDetail") or status.get("detail"),
            }
    return scores


def fetch_mlb_scores(dashboard, weeks_to_fetch=None):
    return fetch_day_based_scores(dashboard, "MLB", ESPN_MLB_SCOREBOARD_URL, weeks_to_fetch=weeks_to_fetch)


def fetch_nba_scores(dashboard, weeks_to_fetch=None):
    return fetch_day_based_scores(dashboard, "NBA", ESPN_NBA_SCOREBOARD_URL, weeks_to_fetch=weeks_to_fetch)


def fetch_ncaamb_scores(dashboard, weeks_to_fetch=None):
    # groups=50 = Division I, same as build_ncaamb_dashboard.py's own
    # scoreboard fetch, so a game that only made our board because it's
    # D-I doesn't get missed here on the (much rarer) day a non-D-I event
    # id would otherwise collide.
    return fetch_day_based_scores(dashboard, "NCAAMB", ESPN_NCAAMB_SCOREBOARD_URL,
                                   weeks_to_fetch=weeks_to_fetch, extra_params={"groups": 50})


def fetch_nhl_scores(dashboard, weeks_to_fetch=None):
    return fetch_day_based_scores(dashboard, "NHL", ESPN_NHL_SCOREBOARD_URL, weeks_to_fetch=weeks_to_fetch)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Fetch current scores and write an overlay file for the existing dashboards."
    )
    parser.add_argument("--ncaaf-dashboard", default=None, help="Path to data/ncaaf_dashboard.json")
    parser.add_argument("--nfl-dashboard", default=None, help="Path to data/nfl_dashboard.json")
    parser.add_argument("--mlb-dashboard", default=None, help="Path to data/mlb_dashboard.json")
    parser.add_argument("--nba-dashboard", default=None, help="Path to data/nba_dashboard.json")
    parser.add_argument("--ncaamb-dashboard", default=None, help="Path to data/ncaamb_dashboard.json")
    parser.add_argument("--nhl-dashboard", default=None, help="Path to data/nhl_dashboard.json")
    parser.add_argument("--out", default=None, help="Output path (default: data/scores.json)")
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    dashboard_path = os.path.abspath(
        args.ncaaf_dashboard or os.path.join(script_dir, "..", "data", "ncaaf_dashboard.json")
    )
    nfl_dashboard_path = os.path.abspath(
        args.nfl_dashboard or os.path.join(script_dir, "..", "data", "nfl_dashboard.json")
    )
    mlb_dashboard_path = os.path.abspath(
        args.mlb_dashboard or os.path.join(script_dir, "..", "data", "mlb_dashboard.json")
    )
    nba_dashboard_path = os.path.abspath(
        args.nba_dashboard or os.path.join(script_dir, "..", "data", "nba_dashboard.json")
    )
    ncaamb_dashboard_path = os.path.abspath(
        args.ncaamb_dashboard or os.path.join(script_dir, "..", "data", "ncaamb_dashboard.json")
    )
    nhl_dashboard_path = os.path.abspath(
        args.nhl_dashboard or os.path.join(script_dir, "..", "data", "nhl_dashboard.json")
    )
    out_path = os.path.abspath(args.out or os.path.join(script_dir, "..", "data", "scores.json"))

    dashboard = load_json(dashboard_path)
    nfl_dashboard = load_json(nfl_dashboard_path)
    mlb_dashboard = load_json(mlb_dashboard_path)
    nba_dashboard = load_json(nba_dashboard_path)
    ncaamb_dashboard = load_json(ncaamb_dashboard_path)
    nhl_dashboard = load_json(nhl_dashboard_path)

    previous = load_previous_scores(out_path)

    cfb_weeks = weeks_needing_refresh(dashboard, previous["cfb"])
    nfl_weeks = weeks_needing_refresh(nfl_dashboard, previous["nfl"])
    mlb_days = weeks_needing_refresh(mlb_dashboard, previous["mlb"])
    nba_days = weeks_needing_refresh(nba_dashboard, previous["nba"])
    ncaamb_days = weeks_needing_refresh(ncaamb_dashboard, previous["ncaamb"])
    nhl_days = weeks_needing_refresh(nhl_dashboard, previous["nhl"])
    log(f"CFB weeks needing a refresh: {cfb_weeks} (skipping any week where every game is already final)")
    log(f"NFL weeks needing a refresh: {nfl_weeks} (skipping any week where every game is already final)")
    log(f"MLB days needing a refresh: {mlb_days} (skipping any day where every game is already final)")
    log(f"NBA days needing a refresh: {nba_days} (skipping any day where every game is already final)")
    log(f"NCAAMB days needing a refresh: {ncaamb_days} (skipping any day where every game is already final)")
    log(f"NHL days needing a refresh: {nhl_days} (skipping any day where every game is already final)")

    cfb_scores = fetch_cfb_scores(dashboard, weeks_to_fetch=cfb_weeks)
    nfl_scores = fetch_nfl_scores(nfl_dashboard, weeks_to_fetch=nfl_weeks)
    mlb_scores = fetch_mlb_scores(mlb_dashboard, weeks_to_fetch=mlb_days)
    nba_scores = fetch_nba_scores(nba_dashboard, weeks_to_fetch=nba_days)
    ncaamb_scores = fetch_ncaamb_scores(ncaamb_dashboard, weeks_to_fetch=ncaamb_days)
    nhl_scores = fetch_nhl_scores(nhl_dashboard, weeks_to_fetch=nhl_days)

    # Merge onto the previous file rather than replacing it -- a game whose
    # week/day has aged out of the dashboard's rolling window isn't
    # re-fetched this run, but its last-known score (almost always "final"
    # by then) stays in scores.json instead of disappearing. Freshly
    # fetched entries always win over old ones for any game id present in
    # both.
    merged_cfb = {**previous["cfb"], **cfb_scores}
    merged_nfl = {**previous["nfl"], **nfl_scores}
    merged_mlb = {**previous["mlb"], **mlb_scores}
    merged_nba = {**previous["nba"], **nba_scores}
    merged_ncaamb = {**previous["ncaamb"], **ncaamb_scores}
    merged_nhl = {**previous["nhl"], **nhl_scores}

    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "cfb": merged_cfb,
        "nfl": merged_nfl,
        "mlb": merged_mlb,
        "nba": merged_nba,
        "ncaamb": merged_ncaamb,
        "nhl": merged_nhl,
    }

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(output, f, indent=2)

    log(f"Wrote {len(merged_cfb)} CFB score(s) ({len(cfb_scores)} fresh), "
        f"{len(merged_nfl)} NFL score(s) ({len(nfl_scores)} fresh), "
        f"{len(merged_mlb)} MLB score(s) ({len(mlb_scores)} fresh), "
        f"{len(merged_nba)} NBA score(s) ({len(nba_scores)} fresh), "
        f"{len(merged_ncaamb)} NCAAMB score(s) ({len(ncaamb_scores)} fresh), and "
        f"{len(merged_nhl)} NHL score(s) ({len(nhl_scores)} fresh) to {out_path}")


if __name__ == "__main__":
    main()
