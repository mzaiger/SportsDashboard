# SCRIPT VERSION: 2026-10-08-main-line-first-exact-markets
"""
Shared utilities for the sports betting dashboards (CFB + NFL).

Holds the SharpAPI odds fetching/matching logic and the day/time-slot
bucketing logic, so both scripts/build_ncaaf_dashboard.py (CFB) and
scripts/build_nfl_dashboard.py (NFL) use the exact same, tested matching
code rather than two copies that can drift out of sync.
"""

import difflib
import json
import os
import re
import sys
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

SHARPAPI_BASE = "https://api.sharpapi.io/api/v1"
REQUEST_TIMEOUT = 20
SHARPAPI_PAGE_LIMIT = 200  # ask for big pages; we still follow pagination

# Confirmed against real SharpAPI odds-row dumps on 2026-08-27 (not just the
# /leagues catalog, which lists differently-named/hyphenated variants like
# "usa_-_nfl_preseason" that don't actually match what shows up in the
# "league" field on real odds rows). Preseason games come back tagged
# exactly league="nfl_preseason", separate from league="nfl" -- a request
# scoped to just "nfl" will never see them, no matter how correct its
# pagination is, since it's a genuinely separate league bucket on
# SharpAPI's side, not a season_type flag within "nfl".
NFL_PRESEASON_LEAGUE = "nfl_preseason"
NFL_REGULAR_LEAGUE = "nfl"


def nfl_leagues_for_build(is_preseason):
    """Return the league id(s) to pass as `league=` to fetch_all_odds() for
    an NFL build, given whether this build is currently in the preseason
    window.

    During preseason: fetches both "nfl" and "nfl_preseason" together (as
    a tuple), since fetch_all_odds() now supports merging multiple leagues
    into one row list. Belt-and-suspenders -- if any regular-season games
    are also on the board that early (rare, but cheap to cover), they're
    not missed either.

    Outside preseason: fetches "nfl" alone, so we don't spend a request
    per build asking a league that reliably has nothing posted once the
    preseason window has closed.

    `is_preseason` should come from whatever season_type detection the
    build script already does against ESPN's scoreboard (the same signal
    used to label weeks "P1"/"P2" vs. "Regular Season Week N") -- this
    function doesn't do that detection itself, since it lives in
    build_nfl_dashboard.py, not here.
    """
    if is_preseason:
        return (NFL_REGULAR_LEAGUE, NFL_PRESEASON_LEAGUE)
    return NFL_REGULAR_LEAGUE

# Timezone used to bucket games into Morning/Noon/Afternoon/Prime Time/Late
# Night windows. Central, per your preference. Change to e.g.
# "America/New_York" if you'd rather bucket by Eastern.
DISPLAY_TIMEZONE = "America/Chicago"

# Slot boundaries are the hour (in DISPLAY_TIMEZONE) each window ends at.
# A game exactly on a boundary falls into the earlier window.
TIME_SLOT_BOUNDARIES = [
    ("Morning", 11),
    ("Noon", 14),
    ("Afternoon", 17),
    ("Prime Time", 21),
    ("Late Night", 24),
]
TIME_SLOT_ORDER = [name for name, _ in TIME_SLOT_BOUNDARIES] + ["Time TBD"]


def log(msg):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", file=sys.stderr)


ESPN_UNDATED_MAX_RETRIES = 3
ESPN_UNDATED_RETRY_BACKOFF = 1.5  # seconds, doubles each attempt


def get_json_with_retries(url, params, timeout, max_retries=ESPN_UNDATED_MAX_RETRIES,
                           backoff_seconds=ESPN_UNDATED_RETRY_BACKOFF, label="request"):
    """GET `url` and return the parsed JSON body, retrying up to
    `max_retries` times (short exponential backoff) before giving up.

    Written for each sport's get_scoreboard_undated() -- the off-season
    calendar check that resolve_effective_today() relies on to detect an
    upcoming season and preview its opening date. That check previously
    had zero retry: a single transient network hiccup (timeout, a 5xx, a
    dropped connection) made the whole fetch raise, which
    resolve_effective_today() quietly treats as "couldn't fetch the
    calendar -- keep today's date" -- so one bad request on a given
    GitHub Actions run was enough to make the board flip back to showing
    today's date instead of the season's real opening night, and then
    "self-heal" back to normal on some later run once the fetch happened
    to succeed again. That flapping (rather than a hard, consistent
    failure) is exactly what made it easy to miss in testing but visible
    in production. Retrying here closes that gap the same way
    fetch_all_odds() already retries a flaky SharpAPI page.
    """
    last_exc = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, ValueError) as exc:
            last_exc = exc
            if attempt < max_retries:
                wait = backoff_seconds * attempt
                log(f"  {label} attempt {attempt}/{max_retries} failed ({exc}) -- "
                    f"retrying in {wait:.1f}s.")
                time.sleep(wait)
            else:
                log(f"  {label} attempt {attempt}/{max_retries} failed ({exc}) -- giving up.")
    raise last_exc


def normalize_minmax(values):
    """Min-max scale a list of numbers (or None) to [0, 1] (0 = best/lowest,
    1 = worst/highest). Shared by CFB's slot-pick blend and NFL's matchup
    score blend so both "50% X + 50% Y" calculations behave the same way.

    None entries (e.g. no spread posted yet) are scored as 1.0 -- worst on
    that metric -- so a game only wins on the strength of its other metric.
    If every value is None, or every present value is identical, everyone
    gets 0.5 on that metric so it doesn't swing the pick.
    """
    present = [v for v in values if v is not None]
    if not present:
        return [0.5] * len(values)
    lo, hi = min(present), max(present)
    if hi == lo:
        return [0.5 if v is not None else 1.0 for v in values]
    return [1.0 if v is None else (v - lo) / (hi - lo) for v in values]


def assign_matchup_ranks(games):
    """Set `matchup_rank` on every game in `games` (1 = best/most marquee
    matchup, N = worst, where N is the number of games passed in), based
    on ascending `matchup_score` -- the existing 0-100 blended score (AP
    rank/spread/win-rank, computed upstream per sport) still decides the
    ORDER; this just turns that continuous score into a plain integer
    rank across the whole group, which is what the board displays now
    ("Matchup: 3" instead of a raw "Matchup Score: 41.2").

    Call this once per NATURAL grouping -- once for all of a day's games
    (MLB) or once for all of a week's games across every day (NFL/CFB) --
    not per time slot; the rank is meant to span the whole day/week (e.g.
    1-16 across a full 16-game MLB day), not just whichever slot a game
    happens to be in. Games with no score at all (matchup_score is None)
    get matchup_rank None and sort after every ranked game.
    """
    ranked = sorted(
        (g for g in games if g.get("matchup_score") is not None),
        key=lambda g: g["matchup_score"],
    )
    for i, g in enumerate(ranked):
        g["matchup_rank"] = i + 1
    for g in games:
        if g.get("matchup_score") is None:
            g["matchup_rank"] = None



def time_slot_for(local_dt, is_tbd):
    """Bucket a timezone-aware local datetime into a named kickoff window."""
    if is_tbd or local_dt is None:
        return "Time TBD"
    hour_frac = local_dt.hour + local_dt.minute / 60
    for name, upper_bound in TIME_SLOT_BOUNDARIES:
        if hour_frac < upper_bound:
            return name
    return "Late Night"


# ---------------------------------------------------------------------------
# SharpAPI calls
# ---------------------------------------------------------------------------

def _rate_limit_wait_seconds(header_value, default=5, max_wait=120):
    """Turn a 429 response's X-RateLimit-Reset header into a sane number
    of seconds to sleep.

    Observed in practice: this header comes back as an absolute Unix
    epoch timestamp (seconds since 1970) for WHEN the limit resets, not a
    countdown duration -- treating it directly as "seconds to sleep" (an
    earlier version of this function did) meant a value like
    "1786919580" (a real epoch timestamp in 2026) got slept AS 1786919580
    SECONDS, i.e. over 55 years. Any header value implausibly large to be
    a real countdown (more than a day) is treated as an epoch timestamp
    and converted to "seconds from now" instead. The result is clamped to
    [1, max_wait] either way, so a clock-skew edge case or a genuinely
    long reset window can't hang the build for hours.
    """
    try:
        raw = int(header_value)
    except (TypeError, ValueError):
        return default
    if raw > 86400:  # implausible as a plain countdown -- treat as an epoch timestamp
        raw = raw - int(time.time())
    return max(1, min(raw, max_wait))


MAX_PAGE_RETRIES = 3


def _fetch_all_odds_once(sharp_key, league, sportsbooks=("draftkings", "fanduel"),
                         markets=("spread", "moneyline"), date_from=None, date_to=None,
                         is_main_line=False, event_id=None):
    """Pull every odds row for the given league(s)/books/markets, following
    pagination.

    `league` is normally a single SharpAPI league id string (e.g. "mlb"),
    but can also be a list/tuple of league ids -- e.g.
    `("nfl", "usa_-_nfl_preseason", "nfl_-_preseason", "usa_-_nfl_-_preseason")`
    to cover regular season plus every preseason variant SharpAPI happens
    to carry that season. This exists because SharpAPI's own /leagues
    endpoint (GET /api/v1/leagues) shows preseason odds split across
    *several* differently-named leagues that look like they come from
    different upstream providers -- there's no single clean "nfl_preseason"
    id, and no way to know ahead of time which of them actually has
    DraftKings/FanDuel rows for a given week, so the safe move is to
    request all of them and merge whatever comes back. Each league id is
    fetched as its own fully-paginated request; rows from every league are
    concatenated into one list. A league that returns nothing just
    contributes zero rows -- it doesn't cause the others to fail.

    `date_from`/`date_to` (YYYY-MM-DD strings) are optional but recommended
    when the caller knows the exact date range it's building -- narrowing
    the request server-side means far fewer total rows/pages to page
    through, which is both faster and less exposed to any pagination edge
    case than asking for everything currently posted and filtering
    client-side. Every current caller passes date_from == date_to (a
    single exact day); that case is sent to SharpAPI as its real "date"
    param (see the "date" vs "date_from"/"date_to" note inline below --
    the latter turned out to never be a real recognized param at all).

    Each individual page request gets up to MAX_PAGE_RETRIES attempts
    (short backoff between them) before giving up -- SharpAPI has been
    observed occasionally returning a 400 on a cursor-based page request
    (e.g. right after a rate-limit wait, or on an already-large query) that
    succeeds on retry. If every attempt for a page fails, this returns
    whatever rows were already collected instead of raising -- one bad
    page for one day/request shouldn't crash the whole build; the caller
    (each build script now fetches one day at a time) just moves on to its
    next request. A 429 (rate limited) doesn't count against the retry
    budget at all -- it's an expected throttle, not a failure, so it's
    retried until it clears rather than giving up after 3 tries.
    """
    leagues = (league,) if isinstance(league, str) else tuple(league)
    if len(leagues) > 1:
        all_rows = []
        for lg in leagues:
            lg_rows = _fetch_all_odds_once(sharp_key, lg, sportsbooks=sportsbooks,
                                           markets=markets, date_from=date_from,
                                           date_to=date_to, is_main_line=is_main_line, event_id=event_id)
            all_rows.extend(lg_rows)
        log(f"  {len(all_rows)} odds row(s) combined across {len(leagues)} "
            f"leagues ({', '.join(leagues)})")
        return all_rows

    league = leagues[0]
    rows = []
    offset = 0
    cursor = None
    restarts_left = 2  # bound how many times a cursor_expired can restart this request
    while True:
        params = {
            # SharpAPI's own example requests use the upper-case league
            # code ("MLB"); we'd been passing whatever casing each build
            # script's own `league="mlb"` call happened to use.
            # Uppercasing defensively here means it no longer matters.
            "league": league.upper(),
            "sportsbook": ",".join(sportsbooks),
            "market": ",".join(markets),
            "limit": SHARPAPI_PAGE_LIMIT,
        }
        if event_id:
            # Single-event request (used to fill gaps left by the
            # main-lines-only fast path). Verified against the live API
            # 2026-10-08: scopes the response to just that event.
            params["event_id"] = event_id
        elif date_from and date_to and date_from == date_to:
            # A real request to /odds confirmed via its own error body that
            # "date_from"/"date_to" are NOT recognized params at all --
            # SharpAPI's actual params are "date" (single day) and
            # "date_range". SharpAPI used to silently ignore unrecognized
            # params rather than reject them, which is almost certainly
            # why every "single day" request was actually coming back with
            # rows spanning several days (see match_odds_for_game's
            # target_date docstring) -- the date_from/date_to filtering
            # was never actually being applied, just silently dropped.
            # SharpAPI has since started strictly validating params
            # instead, turning that silent no-op into a hard 400 for every
            # request this script makes. Every current caller always
            # passes date_from == date_to (a single exact day -- CFB/NFL
            # fetch one calendar day at a time too, not a real week-
            # spanning range), so the fix is just to send the single-day
            # "date" param instead.
            params["date"] = date_from
        elif (date_from or date_to) and not event_id:
            # No current caller actually hits this (every call site passes
            # date_from == date_to), so rather than guess at "date_range"'s
            # expected format and risk another 400, fall back to
            # unfiltered and let match_odds_for_game's own event_start_time
            # filtering (or the caller's own client-side date check) do
            # the real narrowing -- correct but slower/more pages than a
            # working server-side range filter would be.
            log(f"  WARNING: fetch_all_odds got a real date range "
                f"(date_from={date_from!r}, date_to={date_to!r}) -- "
                f"SharpAPI's real range param is 'date_range' but its "
                f"expected format hasn't been confirmed, so skipping "
                f"server-side date filtering entirely for this request "
                f"rather than risk another 400.")
        if is_main_line:
            # Server-side "main lines only" filter (drops alternate lines,
            # which are ~95% of the rows). See fetch_all_odds() below.
            params["is_main_line"] = "true"
        if cursor:
            params["cursor"] = cursor
        else:
            params["offset"] = offset

        payload = None
        restarted = False
        attempt = 0
        while payload is None and attempt < MAX_PAGE_RETRIES:
            attempt += 1
            try:
                resp = requests.get(
                    f"{SHARPAPI_BASE}/odds",
                    headers={"X-API-Key": sharp_key},
                    params=params,
                    timeout=REQUEST_TIMEOUT,
                )
            except requests.RequestException as e:
                log(f"  WARNING: odds page request failed (attempt {attempt}/{MAX_PAGE_RETRIES}): {e}")
                if attempt < MAX_PAGE_RETRIES:
                    time.sleep(1.5 * attempt)
                continue

            if resp.status_code == 429:
                wait = _rate_limit_wait_seconds(resp.headers.get("X-RateLimit-Reset"))
                log(f"SharpAPI rate limited, sleeping {wait}s")
                time.sleep(wait)
                attempt -= 1  # doesn't count against the retry budget -- not a real failure
                continue

            if resp.status_code == 400 and cursor and restarts_left > 0:
                # A real run hit this: a slow rate-limit wait (SharpAPI's
                # own 429 backoff, up to ~55s here) left `cursor` stale by
                # the time the next page request went out. SharpAPI's own
                # error body says exactly what's wrong and how to fix it
                # -- {"code": "cursor_expired", "restart": true,
                # "message": "...restart pagination by dropping cursor=
                # to re-fetch from the first page"} -- but this loop was
                # just retrying the SAME expired cursor up to
                # MAX_PAGE_RETRIES times (guaranteed to fail identically
                # every time, since the cursor doesn't become valid again)
                # and then giving up, silently losing every row past
                # whatever page had already been collected. Follow the
                # API's own instruction instead: drop the cursor and
                # restart pagination for this whole request from page 1.
                # Rows already collected are discarded rather than kept,
                # since they're from a store generation SharpAPI says no
                # longer exists -- mixing them with a fresh restart's rows
                # risks stale/inconsistent duplicates. Bounded by
                # restarts_left so a persistently-expiring cursor can't
                # loop forever.
                try:
                    err_code = resp.json().get("error", {}).get("code")
                except ValueError:
                    err_code = None
                if err_code == "cursor_expired":
                    restarts_left -= 1
                    log(f"  NOTE: pagination cursor expired ({len(rows)} row(s) collected so far "
                        f"discarded) -- restarting this request from page 1 per SharpAPI's own "
                        f"error response instead of retrying the same stale cursor "
                        f"({restarts_left} restart(s) left).")
                    rows = []
                    offset = 0
                    cursor = None
                    restarted = True
                    break  # out of the retry loop -- outer while True starts a fresh page 1

            try:
                resp.raise_for_status()
                payload = resp.json()
            except requests.RequestException as e:
                log(f"  WARNING: odds page fetch failed (attempt {attempt}/{MAX_PAGE_RETRIES}): "
                    f"{e} -- {resp.text[:300]}")
                if attempt < MAX_PAGE_RETRIES:
                    time.sleep(1.5 * attempt)

        if restarted:
            continue  # go around the outer while True immediately, fresh page 1

        if payload is None:
            log(f"  WARNING: giving up on this odds page after {MAX_PAGE_RETRIES} attempts -- "
                f"{len(rows)} row(s) already collected will still be used; any remaining pages "
                f"for this request are skipped rather than crashing the whole build.")
            break

        rows.extend(payload.get("data", []))

        # Pagination info is a TOP-LEVEL field of the response, a sibling
        # of "data" and "meta" -- NOT nested inside "meta" the way an
        # earlier version of this function read it
        # (payload["meta"]["pagination"]). Since "meta" never actually
        # contains a "pagination" key, that always evaluated to an empty
        # dict, so has_more was always falsy and this loop silently
        # stopped after the very first page (up to SHARPAPI_PAGE_LIMIT
        # rows) on every single call, no matter how many more rows were
        # actually waiting. For a market/day with more rows than one page
        # holds, whichever games' odds rows happened to sort past that
        # cutoff would just never get fetched -- indistinguishable from
        # "SharpAPI hasn't posted them yet" from the matching code's
        # point of view.
        pagination = payload.get("pagination", {})
        if not pagination.get("has_more"):
            break
        next_cursor = pagination.get("next_cursor")
        if next_cursor:
            cursor = next_cursor
        else:
            offset = pagination.get("next_offset", offset + SHARPAPI_PAGE_LIMIT)
        time.sleep(0.3)  # be polite to the free tier (12 req/min)

    _log_odds_breakdown(rows, sportsbooks, markets)
    return rows


def _main_line_gaps(rows):
    """Spread/total groups in a main-lines-only result that are missing a
    side. Returns [(event_id, league, sportsbook, market_type), ...].

    Verified against the live API (2026-10-08): is_main_line=true drops the
    underdog's mirrored spread row on some games (SharpAPI flags it
    is_main_line=False / is_alternate_line=True), and the matcher needs both
    sides. Only spread/total are checked: one-sided moneylines are normal
    (books omit the favorite on blowouts) and a full fetch has the same
    absence. Live (in-play) rows are ignored, like the matcher does."""
    groups = {}
    for r in rows:
        if r.get("is_live"):
            continue
        kind = _MARKET_ALIASES.get(r.get("market_type"))
        if kind in ("spread", "total"):
            key = (r.get("event_id"), r.get("league"), r.get("sportsbook"), r.get("market_type"), kind)
            groups.setdefault(key, []).append(r)
    gaps = []
    for (event_id, league, book, mtype, kind), grp in groups.items():
        if kind == "spread":
            lines = [r.get("line") for r in grp if r.get("line") is not None]
            ok = any(a == -b for i, a in enumerate(lines) for b in lines[i + 1:])
        else:
            sides = {}
            for r in grp:
                side = r.get("selection_type")
                if side not in ("over", "under"):
                    m = _TOTAL_SELECTION_RE.match((r.get("selection") or "").strip())
                    side = m.group(1).lower() if m else None
                if side and r.get("line") is not None:
                    sides.setdefault(side, set()).add(r["line"])
            ok = bool(sides.get("over") and sides.get("under") and sides["over"] & sides["under"])
        if not ok:
            gaps.append((event_id, league, book, mtype))
    return gaps


MAX_GAP_EVENTS = 25  # past this, one full-day fetch is cheaper than per-event requests


def fetch_all_odds(sharp_key, league, sportsbooks=("draftkings", "fanduel"),
                    markets=("spread", "moneyline"), date_from=None, date_to=None):
    """Public entry point. Three tiers, cheapest first:

      1. Main-lines-only request (is_main_line=true): ~9 pages instead of
         100+ for a CFB day, since alternate lines are ~95% of the rows and
         SharpAPI's free tier is ~12 req/min.
      2. Gap fill: for any game/book/market where that result is missing a
         side of a spread or total, request just that event (event_id=...,
         no main-line filter) and merge its rows in. That returns exactly
         what the full fetch would have for that event.
      3. Full fetch, if tier 1 returns nothing (e.g. the param is rejected),
         a gap request fails or isn't scoped to the requested event, or
         there are more than MAX_GAP_EVENTS gaps.

    So the worst case is the old behavior plus a few cheap pages, never a
    board with a missing side. SHARPAPI_MAIN_LINE_FIRST=0 skips tiers 1-2.
    Every decision is logged."""
    def full():
        return _fetch_all_odds_once(sharp_key, league, sportsbooks=sportsbooks, markets=markets,
                                    date_from=date_from, date_to=date_to)

    if os.environ.get("SHARPAPI_MAIN_LINE_FIRST", "1") == "0":
        return full()

    # "spread" is a category alias that also matches 1st-half and per-quarter
    # spreads (~45% of the rows in a main-lines-only CFB pull, none of which
    # the dashboard uses). The exact full-game type "point_spread" drops them
    # (verified 2026-10-08: 1,669 -> 1,085 rows, 9 -> 6 pages). Single-league
    # requests only: a multi-league request (NFL preseason variants) might
    # name the market differently, and an empty league wouldn't trigger the
    # fallback. MLB/NHL already request exact types (run_line/puck_line).
    main_markets = markets
    if isinstance(league, str):
        main_markets = tuple("point_spread" if m == "spread" else m for m in markets)
    rows = _fetch_all_odds_once(sharp_key, league, sportsbooks=sportsbooks, markets=main_markets,
                                date_from=date_from, date_to=date_to, is_main_line=True)
    if not rows:
        log("  Main-lines-only fetch returned no rows -- falling back to the full fetch.")
        return full()

    gaps = _main_line_gaps(rows)
    if not gaps:
        log(f"  Main-lines-only fetch complete ({len(rows)} rows) -- skipping the full alt-line fetch.")
        return rows

    # (event, league, market_type) -> books missing a side
    events = {}
    for event_id, lg, book, mtype in gaps:
        events.setdefault((event_id, lg), {"books": set(), "markets": set()})
        events[(event_id, lg)]["books"].add(book)
        events[(event_id, lg)]["markets"].add(mtype)
    if len(events) > MAX_GAP_EVENTS:
        log(f"  Main-lines-only fetch has gaps on {len(events)} events (> {MAX_GAP_EVENTS}) -- falling back to the full fetch.")
        return full()

    log(f"  Main-lines-only fetch ({len(rows)} rows) is missing a side on {len(events)} event(s) -- "
        f"requesting just those events.")
    have = {r.get("id") for r in rows}
    extra = []
    for (event_id, lg), need in sorted(events.items(), key=lambda kv: str(kv[0])):
        got = _fetch_all_odds_once(sharp_key, lg or league, sportsbooks=tuple(sorted(need["books"])),
                                   markets=tuple(sorted(need["markets"])), event_id=event_id)
        if not got or any(r.get("event_id") != event_id for r in got):
            log(f"  Gap request for {event_id} failed or wasn't scoped to that event -- falling back to the full fetch.")
            return full()
        new = [r for r in got if r.get("id") not in have]
        have.update(r.get("id") for r in new)
        extra.extend(new)
        log(f"    {event_id}: +{len(new)} rows ({', '.join(sorted(need['books']))})")
    log(f"  Gap fill added {len(extra)} rows -> {len(rows) + len(extra)} total (instead of a full-day fetch).")
    return rows + extra


def _log_odds_breakdown(rows, sportsbooks=("draftkings", "fanduel"), markets=("spread", "moneyline")):
    """Print a (sportsbook, market_type) row-count table to stderr.

    This is the fastest way to tell "SharpAPI genuinely hasn't posted these
    lines yet" apart from "we're getting rows back but dropping them during
    matching" -- if a combination is missing here, it never reached us in
    the first place, so nothing downstream can be at fault.

    Checks against whichever `markets` were actually REQUESTED for this
    call, not a hardcoded ("spread", "moneyline") pair -- MLB requests
    "run_line" (not "spread"; see build_mlb_dashboard.py), so a hardcoded
    check for "spread" would always log a false "0 rows" NOTE for MLB even
    when run-line rows came through completely fine, since they're tagged
    market_type "run_line" in the response, never literally "spread".
    """
    from collections import Counter
    counts = Counter((r.get("sportsbook"), r.get("market_type")) for r in rows)
    if not counts:
        log("  SharpAPI returned 0 odds rows total")
        return
    log(f"  odds rows by (sportsbook, market): {dict(counts)}")
    for book in sportsbooks:
        for market in markets:
            # Compare through the alias table, not the literal requested
            # string -- CFB's actual market_type is "point_spread" (not
            # "spread"), MLB's is "run_line", NHL's is "puck_line". A
            # request for market="spread" legitimately never gets a row
            # literally tagged market_type "spread" back for those sports,
            # so checking the literal string here was a false alarm: CFB
            # logged "0 rows for (draftkings, spread)" on a real run even
            # though 116 (draftkings, point_spread) rows -- the actual
            # spread data -- were sitting right there in the same
            # response and matched/displayed just fine downstream (see
            # match_odds_for_game, which already resolves through
            # _MARKET_ALIASES). Bucket both sides through the same table
            # so this check means what it says.
            bucket = _MARKET_ALIASES.get(market, market)
            bucket_total = sum(
                c for (b, mt), c in counts.items()
                if b == book and _MARKET_ALIASES.get(mt, mt) == bucket
            )
            if bucket_total == 0:
                log(f"  NOTE: 0 rows for ({book}, {market}) -- SharpAPI hasn't posted these yet, "
                    f"or (book, market) label differs from what we expect. Not a matching bug if "
                    f"the count is 0 here; something to check upstream if it's nonzero but games "
                    f"still show no data for it.")


# DraftKings abbreviates one team's city on some rows (confirmed in a real
# NHL SharpAPI dump: "MTL Canadiens", "NJ Devils", "LA Kings", "SJ Sharks",
# "CBJ Blue Jackets", "VGK Golden Knights"), which the fuzzy matcher can't
# bridge (e.g. "la" vs "los angeles"). Exact full-string aliases only -- a
# prefix rule like "la " -> "los angeles " would wrongly hit "La Salle" etc.
_TEAM_NAME_ALIASES = {
    "cbj blue jackets": "columbus blue jackets",
    # ESPN calls the NBA team "LA Clippers"; the books (confirmed: 0 of 13
    # Clippers games matched odds) use "Los Angeles Clippers". "la" vs "los
    # angeles" can't be bridged by the fuzzy matcher, so alias it here.
    "la clippers": "los angeles clippers",
    "lac clippers": "los angeles clippers",
    "la kings": "los angeles kings",
    "mtl canadiens": "montreal canadiens",
    "nj devils": "new jersey devils",
    "sj sharks": "san jose sharks",
    "vgk golden knights": "vegas golden knights",
}


def _normalize(name):
    name = _TEAM_NAME_ALIASES.get(name.strip().lower(), name)
    # Apostrophes differ by feed ("St. John's" vs "St. Johns") and would
    # otherwise split into stray tokens ("john", "s"). Strip them first.
    name = name.replace("'", "").replace("\u2019", "")
    # A LEADING "St."/"Saint" is a saint school (St. John's, St. Bonaventure,
    # Saint Joseph's -- feeds mix "St." and "Saint"); a "St." anywhere else
    # is "State" (Michigan St.). Canonicalize the leading form to "saint".
    name = re.sub(r"^\s*(?:st\.?|saint)\s+", "saint ", name, flags=re.IGNORECASE)
    return (
        name.lower()
        .replace("st.", "state")
        .replace("univ.", "")
        .replace("university", "")
        .strip()
    )


# SharpAPI used to embed the spread number in the `selection` string itself,
# e.g. "Georgia Bulldogs -7" or "Kansas City Chiefs -3.5", with no separate
# numeric field. That's no longer true: SharpAPI now returns the spread as
# its own top-level `line` field on the row (e.g. {"selection": "Georgia",
# "line": -7.0}), and `selection` is just the bare team name with nothing
# trailing it. We read `line` directly and only fall back to parsing it out
# of `selection` for old-format rows, so this keeps working either way.
#
# Tolerant of: a unicode minus sign (some feeds use \u2212 instead of a
# plain hyphen), extra/odd whitespace, and "PK"/"PICK" for a pick'em game
# (treated as a 0 line) since none of those are guaranteed to show up but
# cost nothing to handle if they do.
_SPREAD_SELECTION_RE = re.compile(r"^(.*?)\s+([+-]\d+(?:\.\d+)?)$")
_SPREAD_PICKEM_RE = re.compile(r"^(.*?)\s+(?:PK|PICK)$", re.IGNORECASE)


def _parse_selection(selection, market, line_field=None):
    """Split a selection string into (team_name_part, line_or_None).

    `line_field` is the row's own `line` value (current SharpAPI format).
    When present for a spread row, it's used directly instead of parsing
    the (now plain team-name) `selection` string.
    """
    if market == "spread":
        if line_field is not None:
            return selection.strip(), float(line_field)

        cleaned = selection.strip().replace("\u2212", "-")
        m = _SPREAD_SELECTION_RE.match(cleaned)
        if m:
            return m.group(1), float(m.group(2))
        m = _SPREAD_PICKEM_RE.match(cleaned)
        if m:
            return m.group(1), 0.0
        log(f"  WARNING: couldn't parse spread selection {selection!r} -- treating as team name only, no line")
        return selection, None
        
    # THIS LINE MUST BE HERE FOR MONEYLINES:
    return selection, None 


def _tokens(name):
    return set(re.findall(r"[a-z0-9]+", _normalize(name)))


def _fuzzy_team(normalized_target, candidate_raw):
    """
    True if `candidate_raw` (a SharpAPI team string) plausibly refers to the
    same team as `normalized_target` (an already-normalized target team string).

    Compares whole words, not raw substrings. A raw substring check (e.g.
    "st" in "state") lets short tokens on either side false-match inside
    unrelated longer names -- that's what let one SharpAPI odds row get
    attached to two different games in testing. Whole-word containment
    fixes that while still matching short real names like "USC" or "TCU"
    against their fuller SharpAPI form ("USC Trojans", "TCU Horned Frogs").
    """
    if not candidate_raw:
        return False
    target_words = set(re.findall(r"[a-z0-9]+", normalized_target))
    candidate_words = _tokens(candidate_raw)
    if not target_words or not candidate_words:
        return False

    # Explicit exception list for real, different schools whose core name
    # is short enough that the character-overlap ratio below can't tell
    # them apart no matter how the words are split (e.g. "Arkansas" vs
    # "Kansas" -- 0.86 ratio even comparing only the non-shared words,
    # well over the 0.72 cutoff; "Tulane" vs "Tulsa" is the same problem).
    # Checked and blocked here, ahead of every other rule, rather than
    # lowering the global ratio threshold, which risks rejecting genuine
    # spelling-variant matches elsewhere. Add a pair here only once it's
    # been confirmed as a real false-positive collision (verified against
    # an actual SharpAPI dump), not preemptively.
    _NEVER_MATCH_PAIRS = (
        ("arkansas", "kansas"),
        ("tulane", "tulsa"),
    )
    for word_a, word_b in _NEVER_MATCH_PAIRS:
        if (word_a in target_words and word_b in candidate_words) or (
            word_b in target_words and word_a in candidate_words
        ):
            return False

    disqualifying = {
        # Original
        "state", "tech", "international", "commonwealth",

        # Directional & Regional
        "western", "eastern", "northern", "southern", "central",
        "north", "south", "east", "west",
        "northeastern", "southeastern", "northwestern", "southwestern",
        "middle", "coastal", "atlantic", "pacific", "gulf",

        # Institutional Types
        "polytechnic", "poly", "institute", "military", "academy",
        "college", "valley", "city",

        # Denominational / Religious Affiliations
        "christian", "methodist", "baptist", "presbyterian", "lutheran", "wesleyan",

        # Specific Campus Modifiers
        "bluff", "pine",
    }

    shorter, longer = (target_words, candidate_words) if len(target_words) <= len(candidate_words) else (candidate_words, target_words)
    if shorter and shorter.issubset(longer):
        extra = longer - shorter
        # Words that turn one team/school into a genuinely different one,
        # not a mascot: "State" (Ohio vs Ohio State), "Tech" (Texas vs
        # Texas Tech), and short 1-2 letter tokens, which catch things like
        # the "A"/"M" split out of "A&M" (Texas vs Texas A&M) or a state
        # code like "OH" (Miami vs Miami (OH)). Mascots -- however many
        # words, e.g. "Horned Frogs", "Fighting Irish" -- are never this short.
        if not any(w in disqualifying or len(w) <= 2 for w in extra):
            return True
        # Falls through to the ratio check below only if not disqualified;
        # a disqualified containment match (e.g. Washington vs Washington
        # State) must not be rescued by the fuzzy ratio either -- see the
        # symmetric-difference guard just below, which covers this case
        # since "state" would show up there too.

    # Non-subset comparison (different word sets entirely, e.g. a genuine
    # spelling variation). A high raw character-overlap ratio can still
    # false-positive here purely because two DIFFERENT schools share a
    # word, e.g. "Washington State" vs "Washington Huskies" -- both contain
    # "washington" and are similar length, so the ratio alone clears 0.72.
    # If the words that AREN'T shared between the two sides include a
    # disqualifying word, that's a strong signal they're different schools
    # no matter how high the character-overlap ratio comes out -- skip the
    # ratio fallback entirely in that case.
    symmetric_diff = target_words ^ candidate_words
    if any(w in disqualifying for w in symmetric_diff):
        return False

    # Verified against a real SharpAPI dump: "Boise State" vs "Ohio State"
    # scores 0.76 (over threshold) on the OLD full-word-set ratio below,
    # purely because both contain "state" -- neither "boise" nor "ohio" is
    # in the named disqualifying list, so the check above didn't catch it,
    # and the shared word "state" was carrying most of the two strings'
    # length, drowning out that "boise" and "ohio" don't overlap at all.
    # That false match pulled an entire unrelated game's odds (Ohio State
    # @ Oregon) into a Boise State @ Oregon matchup on the live board. Fix:
    # score the ratio on the WORDS THAT DIFFER only, not the full name --
    # a shared filler word like "state" or "university" should never be
    # able to carry a match on its own.
    target_extra = target_words - candidate_words
    candidate_extra = candidate_words - target_words
    if not target_extra or not candidate_extra:
        # One side's words are fully contained in the other's (this is the
        # subset case above having fallen through only because its extra
        # word was short/disqualifying, e.g. "Miami" vs "Miami FL") --
        # there's no non-shared wording left to meaningfully score. Real
        # disambiguation for same-named schools (e.g. Miami FL vs Miami OH)
        # comes from match_odds_for_game's own requirement that BOTH the
        # home AND away team match, not from this function in isolation.
        return True

    # DraftKings rows (confirmed via a real raw SharpAPI dump) sometimes
    # abbreviate just one team's CITY to three letters while leaving the
    # mascot full -- e.g. "TOR Blue Jays" / "ARI Diamondbacks" / "BOS Red
    # Sox" -- while our side and FanDuel both use the full city
    # ("Toronto Blue Jays" / "Arizona Diamondbacks" / "Boston Red Sox").
    # The character-overlap ratio below scores "toronto" vs "tor" at only
    # 0.6 (well under the 0.72 cutoff), so the whole game failed to match
    # and DraftKings' real, already-posted odds got dropped for these
    # games -- not a "book hasn't priced it" situation, a matching bug.
    # A plain prefix check ("toronto".startswith("tor")) catches this
    # safely: verified against the known false-positive pairs this
    # function already guards against (Arkansas/Kansas, Tulane/Tulsa) --
    # neither is a prefix of the other, so this can't resurrect either of
    # those. Only applies when there's exactly one unshared word on each
    # side (a single abbreviated city, not a multi-word difference).
    if len(target_extra) == 1 and len(candidate_extra) == 1:
        word_a, word_b = next(iter(target_extra)), next(iter(candidate_extra))
        shorter, longer = (word_a, word_b) if len(word_a) <= len(word_b) else (word_b, word_a)
        if len(shorter) >= 2 and longer.startswith(shorter):
            return True

    a = " ".join(sorted(target_extra))
    b = " ".join(sorted(candidate_extra))
    return difflib.SequenceMatcher(None, a, b).ratio() > 0.72



# SharpAPI's spread-equivalent market is named differently per sport --
# football's is "point_spread", baseball's is "run_line" (the MLB run line
# is effectively always the fixed +/-1.5), hockey's is "puck_line" (NHL's
# puck line is likewise effectively always fixed at +/-1.5 -- see
# build_nhl_dashboard.py's own module docstring). NOTE: "puck_line" is
# inferred by analogy with SharpAPI's other two sport-specific spread
# names, not confirmed against a live response (no network access to
# SharpAPI while building this) -- if NHL's spread column comes back
# empty on the first real run, check the raw market_type strings in a
# fetch_all_odds(league="nhl") response and fix this mapping. All map
# back to our internal "spread" bucket.
_SPREAD_MARKET_ALIASES = {"point_spread": "spread", "run_line": "spread", "puck_line": "spread", "spread": "spread"}

# SharpAPI's over/under market -- confirmed via docs.sharpapi.io/en/api-reference/markets/
# (2026-09-06) that a market called "total_points" exists ("Over/Under
# combined score"), but it's sport-specific the same way spread is
# (point_spread/run_line/puck_line): MLB uses "total_runs", NHL uses
# "total_goals", and football/basketball use "total_points". Each build
# script's own `markets=` request argument asks for the right one per
# sport (see build_mlb_dashboard.py / build_nhl_dashboard.py). NBA/NCAAMB
# showing no Over/Under data isn't a naming bug -- "total_points" is
# already correct there -- it just means it's too early in the season for
# either book to have posted a total yet, same as spread/moneyline being
# sparse for far-out games. Every plausible name is still accepted here on
# the parsing side regardless of which one was actually requested (this
# only ever adds recognized market_type strings, never removes any, so
# it's harmless either way). Selections come back with selection_type
# "over"/"under" (not "home"/"away") and a `line` field holding the total
# number itself (e.g. 49.5), identical for both the over and under side of
# the same book/line, regardless of which of these names is in use.
_TOTAL_MARKET_ALIASES = {
    "total_points": "total",
    "total_runs": "total",
    "total_goals": "total",
    "total": "total",
}

# Combined lookup used everywhere a raw SharpAPI market_type needs mapping
# to one of our three internal buckets ("spread", "total", "moneyline").
_MARKET_ALIASES = {**_SPREAD_MARKET_ALIASES, **_TOTAL_MARKET_ALIASES, "moneyline": "moneyline"}

# Regex fallback for a total-market selection when neither team_side nor
# selection_type identifies over/under (older-format rows) -- matches the
# leading "Over"/"Under" word off a selection string like "Over 49.5".
_TOTAL_SELECTION_RE = re.compile(r"^(over|under)\b", re.IGNORECASE)


def match_odds_for_game(home_team, away_team, odds_rows, team_cache, row_claims, target_date=None):
    """`target_date`, if given, is a "YYYY-MM-DD" string in DISPLAY_TIMEZONE
    (the same local calendar date used to bucket games into dashboard
    "days" -- see build_*_dashboard.py). When provided, candidate rows are
    first restricted to ones whose own `event_start_time` falls on that
    same local date, before any team-name matching happens.

    This exists because a full raw SharpAPI dump (requested with
    date_from=date_to=one single day) came back containing rows for THREE
    different calendar dates (the day before, the requested day, and the
    day after) -- SharpAPI silently ignores date_from/date_to for this
    kind of multi-market request rather than erroring, so relying on it to
    scope the rows was never safe. Without this filter, two teams playing
    each other on back-to-back days (an ordinary short series -- confirmed
    in that same dump for four different match-ups, e.g. Astros/Braves
    on both 9/18 and 9/19) means match_odds_for_game() had candidate rows
    from BOTH days' games for the exact same team-name pair, with no way
    to tell them apart -- explaining reports of a wrong run-line value
    (e.g. both sides showing the same -1.5) once odds started coming from
    a blended, multi-day pool instead of a cleanly single-day one.
    Every row already carries `event_start_time` (UTC, e.g.
    "2026-09-18T22:41Z"); this is the only field used for the check, since
    the OTHER date-looking field (`event_id`'s embedded date suffix,
    e.g. "..._2026-09-18_b3") was observed NOT matching event_start_time's
    calendar date for some rows -- almost certainly a different
    timezone/convention on SharpAPI's side -- so it isn't trustworthy for
    this comparison and is deliberately not used here.
    """
    cache_key = (home_team, away_team, target_date)
    if cache_key in team_cache:
        return team_cache[cache_key]

    home_norm = _normalize(home_team)
    away_norm = _normalize(away_team)

    pool = odds_rows
    if target_date:
        same_day_rows = []
        for r in odds_rows:
            start = r.get("event_start_time")
            if not start:
                continue
            try:
                # "2026-09-18T22:41Z" -> aware UTC datetime
                dt_utc = datetime.fromisoformat(start.replace("Z", "+00:00"))
            except ValueError:
                continue
            local_date = dt_utc.astimezone(ZoneInfo(DISPLAY_TIMEZONE)).date().isoformat()
            if local_date == target_date:
                same_day_rows.append(r)
        pool = same_day_rows

    # 1. Match candidates checking both straight and flipped home/away
    candidates = []
    for r in pool:
        r_home = r.get("home_team", "")
        r_away = r.get("away_team", "")
        
        # Check standard orientation
        straight_match = _fuzzy_team(home_norm, r_home) and _fuzzy_team(away_norm, r_away)
        # Check flipped neutral-site orientation
        flipped_match = _fuzzy_team(home_norm, r_away) and _fuzzy_team(away_norm, r_home)
        
        if straight_match or flipped_match:
            candidates.append(r)

    result = {
        "draftkings": {"spread": {}, "moneyline": {}, "total": {}},
        "fanduel": {"spread": {}, "moneyline": {}, "total": {}},
    }
    rejected = 0

    # SharpAPI's is_main_line/is_alternate_line flags are per-ROW, not
    # per-line-pair -- verified against real dumps, for lopsided games
    # (e.g. a 25+ point spread) only the FAVORITE's side gets is_main_line
    # True; the underdog's mirrored line (e.g. -29.5 / +29.5, same market,
    # same book) comes back is_alternate_line True even though it's not a
    # genuine alternate, it's the other half of the same main line. The
    # strict per-row filter below was dropping that underdog spread
    # outright, which is why the away/underdog side of the spread table
    # went blank specifically on blowout games. Fix: first find whichever
    # magnitude IS confirmed main-line for each book, then also accept the
    # opposite side's row if its line is that same magnitude (mirrored
    # sign), even when SharpAPI's own flag on that specific row says
    # alternate. A book with no confirmed main-line row at all falls back
    # to the old strict behavior for that book (nothing to mirror against).
    confirmed_main_abs_line = {}  # {book: abs(line)} -- spread
    confirmed_main_spread_side = {}  # {(book, team_side): signed line} -- spread
    confirmed_main_total_line = {}  # {book: line} -- total (unsigned, over/under share the same number)
    for row in candidates:
        row_market = _MARKET_ALIASES.get(row.get("market_type"))
        if row_market not in ("spread", "total"):
            continue
        if row.get("is_main_line") and row.get("line") is not None:
            book = row.get("sportsbook")
            if row_market == "spread":
                if book not in confirmed_main_abs_line:
                    confirmed_main_abs_line[book] = abs(row["line"])
                _ms = row.get("team_side") or row.get("selection_type")
                if _ms in ("home", "away"):
                    confirmed_main_spread_side.setdefault((book, _ms), row["line"])
            else:
                if book not in confirmed_main_total_line:
                    confirmed_main_total_line[book] = row["line"]

    for row in candidates:
        # In-play prices (is_live) are never a pregame line: a live "Over 9.5"
        # at +3000 late in a game was overwriting the real pregame Over 45.5
        # (seen on Saints @ Ravens and Commanders @ Cowboys, NFL 9/20).
        if row.get("is_live"):
            continue

        row_id = row.get("id")
        if row_id is not None:
            prior_claim = row_claims.get(row_id)
            if prior_claim is not None and prior_claim != cache_key:
                log(f"  WARNING: odds row {row_id} matched both {prior_claim} and {cache_key} -- dropping")
                rejected += 1
                continue
            row_claims[row_id] = cache_key

        book = row.get("sportsbook")
        market = _MARKET_ALIASES.get(row.get("market_type"), row.get("market_type"))

        if book not in result or market not in ("spread", "moneyline", "total"):
            continue

        # A book typically posts many alternate lines alongside the main
        # one (e.g. every run line from +/-0.5 up to +/-8.5 for MLB, or a
        # handful of alternate totals a few points either side of the main
        # number) -- keep only the primary line SharpAPI itself flags, so
        # the board doesn't end up randomly picking whichever alternate
        # line happened to match first. Moneyline has no alternates, so
        # this only applies to spread/total.
        if market == "spread":
            line = row.get("line")
            # Must be the OTHER side of the confirmed main line with the
            # opposite sign. Matching on magnitude alone let a same-sign
            # alternate (e.g. the favorite's +1.5 at -430) overwrite the real
            # -1.5 side, leaving both MLB run-line sides on +1.5 (93 FanDuel
            # games).
            _side = row.get("team_side") or row.get("selection_type")
            _opp = "away" if _side == "home" else "home"
            mirrors_confirmed_main = (
                line is not None
                and _side in ("home", "away")
                and (book, _side) not in confirmed_main_spread_side
                and confirmed_main_spread_side.get((book, _opp)) == -line
            )

            # 1. Explicitly drop known alternate lines -- unless it's
            # actually the mirror of this book's confirmed main line (see
            # comment above the confirmed_main_abs_line pass).
            if row.get("is_alternate_line") and not mirrors_confirmed_main:
                continue

            # 2. Explicitly require the main line flag (or accept None as a
            # strict fallback) -- same mirror exception as above.
            if row.get("is_main_line") is False and not mirrors_confirmed_main:
                continue

        elif market == "total":
            # Same is_main_line/is_alternate_line quirk as spread above,
            # applied to Over/Under: SharpAPI's own main-line flag has been
            # seen landing on only ONE of the two rows for a two-way market
            # (e.g. Over 49.5 flagged main, Under 49.5 -- the mirror of the
            # exact same line -- flagged alternate even though it isn't
            # one). Over/Under share the identical line number (no sign
            # flip the way spread does), so "mirrors the confirmed main"
            # here just means "this row's line equals the book's confirmed
            # main total line".
            line = row.get("line")
            mirrors_confirmed_main = (
                line is not None
                and book in confirmed_main_total_line
                and line == confirmed_main_total_line[book]
            )
            if row.get("is_alternate_line") and not mirrors_confirmed_main:
                continue
            if row.get("is_main_line") is False and not mirrors_confirmed_main:
                continue

        if market == "total":
            # Over/Under isn't team-relative, so none of the home/away
            # flip logic below applies -- side is "over"/"under" straight
            # from SharpAPI's selection_type, falling back to parsing the
            # leading word off `selection` (e.g. "Over 49.5") for any
            # older-format row missing that field.
            side = row.get("selection_type")
            if side not in ("over", "under"):
                m = _TOTAL_SELECTION_RE.match((row.get("selection") or "").strip())
                side = m.group(1).lower() if m else None
            if side not in ("over", "under"):
                continue
            result[book]["total"][side] = {
                "line": row.get("line"),
                "american": row.get("odds_american"),
            }
            continue

        # Prefer SharpAPI's own team_side field ("home"/"away", always
        # relative to THIS row's own home_team/away_team) over parsing the
        # `selection` text -- selection is sometimes an abbreviated form
        # (e.g. "TEX Rangers", "Athletics" with no city) that doesn't always
        # fuzzy-match reliably against the full team name, which was
        # silently dropping some games' odds.
        #
        # team_side is used ahead of the superficially similar
        # selection_type field: verified against real SharpAPI dumps,
        # selection_type mislabels the AWAY team's own row as "home" for a
        # cluster of lopsided games (e.g. Texas State @ Texas -- Texas
        # State's row comes back with selection_type "home" even though
        # it's the away team), which either drops that side's odds or lets
        # it silently overwrite the real home team's entry -- the "away
        # side always blank" bug seen on the board. team_side was checked
        # against every mismatching row in that dump and was correct every
        # time, so it's the trustworthy one; selection_type is kept only as
        # a fallback for any row missing team_side. Only fall back further
        # to the old text-parsing approach for rows that have neither
        # field, so nothing that used to match stops matching.
        row_side = row.get("team_side")
        if row_side not in ("home", "away"):
            row_side = row.get("selection_type")
        if row_side not in ("home", "away"):
            team_part, line_val = _parse_selection(row.get("selection", ""), market, row.get("line"))
            row_side = "home" if _fuzzy_team(home_norm, team_part) else (
                "away" if _fuzzy_team(away_norm, team_part) else None
            )
            if row_side is None:
                continue
            # This fallback path found `row_side` by matching directly
            # against OUR home/away already, so it's already in our terms
            # -- skip the row-side -> our-side remap below for it.
            r_home = row.get("home_team", "")
            is_flipped = _fuzzy_team(away_norm, r_home)
            final_line = line_val
            if market == "spread" and line_val is not None and is_flipped:
                final_line = -line_val
            result[book][market][row_side] = {"line": final_line, "american": row.get("odds_american")}
            continue

        # row_side is relative to the ROW's own home_team/away_team, which
        # may be flipped relative to ours (e.g. a neutral-site game where
        # SharpAPI lists the two teams in the opposite home/away order ESPN
        # does). Remap to OUR home/away -- the line value itself needs no
        # sign change, since it already reflects whichever row-side it
        # belongs to; we're only relabeling which of OUR teams that is.
        r_home = row.get("home_team", "")
        is_flipped = _fuzzy_team(away_norm, r_home)
        our_side = row_side
        if is_flipped:
            our_side = "away" if row_side == "home" else "home"

        _, line_val = _parse_selection(row.get("selection", ""), market, row.get("line"))
        result[book][market][our_side] = {
            "line": line_val,
            "american": row.get("odds_american"),
        }

    # Safety net: over and under of one book must share the same line. If
    # they don't, a stray alternate/other-state row slipped through -- drop
    # that book's total rather than show an impossible pair.
    for book in ("draftkings", "fanduel"):
        tot = result[book]["total"]
        if "over" in tot and "under" in tot and tot["over"]["line"] != tot["under"]["line"]:
            log(f"  WARNING: {book} total over/under lines disagree "
                f"({tot['over']['line']} vs {tot['under']['line']}) for {cache_key} -- dropping")
            result[book]["total"] = {}

    for book in ("draftkings", "fanduel"):
        sp = result[book]["spread"]
        h, a = sp.get("home"), sp.get("away")
        if h and a and h.get("line") is not None and a.get("line") is not None and h["line"] != -a["line"]:
            log(f"  WARNING: {book} spread sides not mirrored ({h['line']} / {a['line']}) for {cache_key} -- dropping")
            result[book]["spread"] = {}

    team_cache[cache_key] = result
    return result


# ---------------------------------------------------------------------------
# Merging freshly-built weeks into whatever's already on disk (never delete
# old weeks -- picks can go back to week 1 forever)
# ---------------------------------------------------------------------------

def drop_mismatched_totals(odds, label=""):
    """Blank any book's Over/Under total whose two sides disagree on the line.

    A real two-way total has the same line on both sides. A pair like
    Over 9.5 / Under 49.5 means an alternate or stale row got stitched to a
    good one (e.g. by carry_forward_odds merging each side independently, or
    by a bad pair frozen into a previous build's JSON). Mutates and returns
    `odds`; a dropped total becomes {} (the same shape as "no total posted").
    """
    if not odds:
        return odds
    for book in ("draftkings", "fanduel"):
        tot = (odds.get(book) or {}).get("total") or {}
        o, u = tot.get("over"), tot.get("under")
        if o and u and o.get("line") != u.get("line"):
            log(f"  WARNING: {book} total over/under lines disagree "
                f"({o.get('line')} vs {u.get('line')}) {label} -- dropping")
            odds[book]["total"] = {}
    return odds


def load_existing_dashboard(path):
    """Read a previous build's output JSON, or None if it doesn't exist yet
    (first-ever run) or can't be parsed."""
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log(f"  NOTE: couldn't read previous output at {path} ({e}) -- starting fresh, nothing to merge.")
        return None


def merge_weeks(existing_data, new_weeks):
    """Merge freshly-built weeks on top of whatever weeks are already on
    disk, so old weeks are never lost.

    We never want a day's build to be the *only* copy of the data -- once a
    week ages out of the "this week + next week" window a build script
    fetches, that week's games, odds, and Gemini predictions should still
    sit in the JSON forever (so Picks can grade a bet from week 1 in week
    12). Any previously-stored week whose number isn't part of this build's
    fresh output is carried forward untouched; a week number that *is* part
    of this build's output is fully replaced by the fresh version (newer
    odds/rankings/predictions win). Returns weeks sorted by week number.
    """
    # NCAAF/NFL week numbers restart each season type (pre/regular/post), so both
    # must match. Date-keyed boards have no season_type and behave as before.
    def key(w):
        return (w.get("season_type") or 0, w["week"])
    new_keys = {key(w) for w in new_weeks}
    old_weeks = [w for w in (existing_data or {}).get("weeks", []) if key(w) not in new_keys]
    return sorted(old_weeks + list(new_weeks), key=key)


def same_season_type(existing_data, season_type):
    """existing_data limited to one season type, for week-number comparisons."""
    weeks = (existing_data or {}).get("weeks", [])
    return {**(existing_data or {}), "weeks": [w for w in weeks if w.get("season_type", season_type) == season_type]}


# ---------------------------------------------------------------------------
# Carrying odds forward across runs (books periodically pull lines, then
# repost them later -- don't let that show up as the board going blank)
# ---------------------------------------------------------------------------

def load_previous_odds_by_game(path):
    """Read a previous build's output JSON and return {game_id: odds_dict}
    for every game found in it.

    Used so a book temporarily pulling a line doesn't blank it out on the
    board -- see carry_forward_odds() below, which this feeds. Returns {}
    if the file doesn't exist yet (first-ever run) or can't be parsed,
    which just means there's nothing to carry forward this time.
    """
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log(f"  NOTE: couldn't read previous output at {path} ({e}) -- starting fresh, nothing to carry forward.")
        return {}

    lookup = {}
    for week in data.get("weeks", []):
        for day in week.get("days", []):
            for slot in day.get("time_slots", []):
                for g in slot.get("games", []):
                    gid = g.get("id")
                    if gid is not None:
                        lookup[gid] = drop_mismatched_totals(g.get("odds"), f"(previous build, game {gid})")
    return lookup


def load_previous_game_entries(path):
    """Read a previous build's output JSON and return {game_id: game_dict}
    (keyed by the game id as a STRING, to match how scores.json keys its
    game ids) for every game found in it.

    Fuller sibling of load_previous_odds_by_game -- used specifically to
    freeze a started game's odds AND Gemini prediction at exactly whatever
    was last saved (see load_started_game_ids / freeze-once-started below),
    rather than just carrying forward odds. Returns {} if the file doesn't
    exist yet or can't be parsed.
    """
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log(f"  NOTE: couldn't read previous output at {path} ({e}) -- nothing to freeze against.")
        return {}

    lookup = {}
    for week in data.get("weeks", []):
        for day in week.get("days", []):
            for slot in day.get("time_slots", []):
                for g in slot.get("games", []):
                    gid = g.get("id")
                    if gid is not None:
                        drop_mismatched_totals(g.get("odds"), f"(previous build, game {gid})")
                        lookup[str(gid)] = g
    return lookup


def load_started_game_ids(scores_path, sport_key):
    """Return a set of game ids (as strings) that already have a score
    recorded in data/scores.json for the given sport ('cfb'/'nfl'/'mlb').

    fetch_scores.py only ever writes an entry once a game's ESPN status
    leaves "pre" (see fetch_scores.py) -- so "has an entry here" is
    equivalent to "kickoff has already happened, game is live or final".
    Used to freeze odds and Gemini predictions once a game starts: a
    sportsbook's in-game line moves constantly and doesn't reflect the
    pregame market our picks/predictions were made against, and
    re-calling Gemini against a moving in-game line mid-game (or after
    the game's over) doesn't make sense either. Returns an empty set if
    scores.json doesn't exist yet or can't be parsed -- just means
    nothing gets frozen this run.
    """
    if not scores_path or not os.path.exists(scores_path):
        return set()
    try:
        with open(scores_path) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log(f"  NOTE: couldn't read {scores_path} ({e}) -- treating no games as started.")
        return set()
    return set((data.get(sport_key) or {}).keys())


def carry_forward_odds(new_odds, previous_odds):
    """
    Fill in any (book, market, side) odds entry that's missing from
    `new_odds` (today's fresh SharpAPI match) using whatever was captured
    for that same game last run, so a book temporarily pulling a line
    doesn't blank it out on the board.

    Whenever today's fetch DOES have a value for a given (book, market,
    side), that value always wins over the old one -- even if it's
    unchanged, since it's simply the freshest read. Only an entry's
    *absence* today gets patched from history, so a real line move still
    shows up immediately.
    """
    if not previous_odds:
        return new_odds
    merged = {}
    for book in ("draftkings", "fanduel"):
        merged[book] = {"spread": {}, "moneyline": {}, "total": {}}
        new_book = (new_odds or {}).get(book, {}) or {}
        old_book = (previous_odds or {}).get(book, {}) or {}
        for market in ("spread", "moneyline"):
            new_sides = new_book.get(market, {}) or {}
            old_sides = old_book.get(market, {}) or {}
            for side in ("home", "away"):
                if new_sides.get(side):
                    merged[book][market][side] = new_sides[side]
                elif old_sides.get(side):
                    merged[book][market][side] = old_sides[side]
        # Total market's two sides are "over"/"under", not "home"/"away" --
        # same carry-forward reasoning as spread/moneyline above (a book
        # temporarily pulling its total line shouldn't blank it out on the
        # board if a previous run had it).
        new_total = new_book.get("total", {}) or {}
        old_total = old_book.get("total", {}) or {}
        for side in ("over", "under"):
            if new_total.get(side):
                merged[book]["total"][side] = new_total[side]
            elif old_total.get(side):
                merged[book]["total"][side] = old_total[side]
    # Each side above is carried forward independently, so a fresh Under can
    # end up paired with a stale Over from a different line (Over 9.5 /
    # Under 49.5). Blank any such pair rather than show an impossible total.
    return drop_mismatched_totals(merged, "(after carry-forward)")
