"""ESPN Fantasy Football client.

ESPN has no public API. This talks to the same v3 endpoints the web app uses.
Private leagues require two cookies from a logged-in browser session:
  SWID     e.g. {AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE}
  espn_s2  a long URL-encoded token
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import db

BASE = "https://lm-api-reads.fantasy.espn.com/apis/v3/games/ffl"

POSITION = {1: "QB", 2: "RB", 3: "WR", 4: "TE", 5: "K", 7: "P", 9: "DT", 10: "DE",
            11: "LB", 12: "CB", 13: "S", 14: "DB", 16: "D/ST"}

# ESPN lineup slot id -> label. 20 = bench, 21 = IR.
SLOT = {0: "QB", 1: "TQB", 2: "RB", 3: "RB/WR", 4: "WR", 5: "WR/TE", 6: "TE", 7: "OP",
        8: "DT", 9: "DE", 10: "LB", 11: "DL", 12: "CB", 13: "S", 14: "DB", 15: "DP",
        16: "D/ST", 17: "K", 18: "P", 19: "HC", 20: "BE", 21: "IR", 23: "FLEX", 24: "EDR"}
BENCH_SLOTS = {20, 21}

PRO_TEAM = {0: "FA", 1: "ATL", 2: "BUF", 3: "CHI", 4: "CIN", 5: "CLE", 6: "DAL", 7: "DEN",
            8: "DET", 9: "GB", 10: "TEN", 11: "IND", 12: "KC", 13: "LV", 14: "LAR",
            15: "MIA", 16: "MIN", 17: "NE", 18: "NO", 19: "NYG", 20: "NYJ", 21: "PHI",
            22: "ARI", 23: "PIT", 24: "LAC", 25: "SF", 26: "SEA", 27: "TB", 28: "WSH",
            29: "CAR", 30: "JAX", 33: "BAL", 34: "HOU"}

INJURY_OK = {"ACTIVE", "NORMAL", None, ""}


class ESPNError(Exception):
    pass


def _cookies(swid, s2):
    if not swid or not s2:
        return ""
    swid = swid.strip()
    if not swid.startswith("{"):
        swid = "{%s}" % swid.strip("{}")
    return "SWID=%s; espn_s2=%s" % (swid, s2.strip())


def _get(url, swid=None, s2=None, timeout=45):
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
        "Accept": "application/json",
        "X-Fantasy-Source": "kona",
        "X-Fantasy-Platform": "kona-PROD",
    }
    cookie = _cookies(swid, s2)
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ESPNError(
                "ESPN denied access (HTTP %s). For a private league you need valid "
                "SWID and espn_s2 cookies — see Settings for how to grab them." % e.code)
        if e.code == 404:
            raise ESPNError(
                "ESPN returned 404. Check the league ID and season — note that a league "
                "you can't see without logging in also 404s when the cookies are missing.")
        raise ESPNError("ESPN HTTP %s" % e.code)
    except urllib.error.URLError as e:
        raise ESPNError("Could not reach ESPN: %s" % e.reason)


def league_url(league_id, season, views):
    qs = "&".join("view=%s" % v for v in views)
    return "%s/seasons/%s/segments/0/leagues/%s?%s" % (
        BASE, season, urllib.parse.quote(str(league_id)), qs)


def fetch_league(league_id, season, swid, s2):
    return _get(
        league_url(league_id, season,
                   ["mTeam", "mRoster", "mSettings", "mStandings", "mMatchup"]),
        swid, s2)


def discover_leagues(swid, s2, season):
    """Best-effort: ask ESPN's fan API which leagues this SWID belongs to."""
    if not swid:
        return []
    sw = swid.strip()
    if not sw.startswith("{"):
        sw = "{%s}" % sw.strip("{}")
    url = ("https://fan.api.espn.com/apis/v2/fans/%s?featureFlags=expandAthlete"
           "&showAirings=buy,live,replay&source=ESPN.com+-+FAM&displayEvents=true"
           "&displayEmptySlots=true&displayPrefs=true" % urllib.parse.quote(sw))
    try:
        data = _get(url, swid, s2, timeout=30)
    except ESPNError:
        return []
    out = []
    for pref in (data.get("preferences") or []):
        meta = (pref.get("metaData") or {}).get("entry") or {}
        gid = str(meta.get("gameId") or "")
        # gameId 1 is ESPN's fantasy football game.
        if gid not in ("1", "ffl"):
            continue
        lid = meta.get("groups", [{}])[0].get("groupId") if meta.get("groups") else None
        lid = lid or meta.get("entryId")
        if lid and str(meta.get("seasonId") or season) == str(season):
            out.append(str(lid))
    return sorted(set(out))


def _team_name(t):
    name = (t.get("name") or "").strip()
    if name:
        return name
    parts = [t.get("location") or "", t.get("nickname") or ""]
    joined = " ".join(p for p in parts if p).strip()
    return joined or (t.get("abbrev") or "Team %s" % t.get("id"))


def _scoring(settings):
    items = ((settings or {}).get("scoringSettings") or {}).get("scoringItems") or []
    for it in items:
        if it.get("statId") == 53:  # receptions
            pts = it.get("points")
            if pts is None:
                pts = (it.get("pointsOverrides") or {}).get("16", 0)
            pts = pts or 0
            if pts >= 1:
                return "ppr"
            if pts >= 0.5:
                return "half_ppr"
            return "standard"
    return "standard"


def _stat_points(player, week):
    """Return (projected, actual) fantasy points for the given scoring period."""
    proj = actual = None
    for s in (player.get("stats") or []):
        if s.get("scoringPeriodId") != week or s.get("statSplitTypeId") != 1:
            continue
        total = s.get("appliedTotal")
        if s.get("statSourceId") == 1:
            proj = total
        elif s.get("statSourceId") == 0:
            actual = total
    return proj, actual


def _norm(s):
    return "".join(ch for ch in str(s or "").lower() if ch.isalnum())


def sync(user_id, league_ids, season, swid, s2, progress=None, my_team_names=None):
    def say(msg):
        if progress:
            progress(msg)

    # Ownership is normally detected by matching SWID against each team's owner
    # list. That can miss (malformed SWID, co-managed team, ESPN omitting the
    # field), so an explicit list of your team names acts as a backstop.
    want_names = {_norm(n) for n in (my_team_names or []) if _norm(n)}

    league_ids = [str(x).strip() for x in league_ids if str(x).strip()]
    if not league_ids:
        say("No ESPN league IDs configured; trying auto-discovery")
        league_ids = discover_leagues(swid, s2, season)
        if not league_ids:
            return {"leagues": 0, "teams": 0,
                    "warning": "No ESPN leagues found. Add league IDs manually in Settings."}

    my_swid = (swid or "").strip()
    if my_swid and not my_swid.startswith("{"):
        my_swid = "{%s}" % my_swid.strip("{}")

    n_leagues = n_teams = 0
    problems = []
    players = {}

    for league_id in league_ids:
        say("Syncing ESPN league %s" % league_id)
        try:
            data = fetch_league(league_id, season, swid, s2)
        except ESPNError as e:
            problems.append("League %s: %s" % (league_id, e))
            continue

        settings = data.get("settings") or {}
        week = data.get("scoringPeriodId") or 1
        league_pk = "u%s:espn:%s" % (user_id, league_id)
        db.upsert_league({
            "pk": league_pk,
            "user_id": user_id,
            "platform": "espn",
            "league_id": str(league_id),
            "season": str(season),
            "name": settings.get("name") or "ESPN League %s" % league_id,
            "logo": (settings.get("logoUrl") or None),
            "team_count": (settings.get("size")
                           or len(data.get("teams") or [])),
            "scoring": _scoring(settings),
            "raw": json.dumps({
                "scoringPeriodId": week,
                "rosterSettings": (settings.get("rosterSettings") or {}).get("lineupSlotCounts"),
                "playoffTeamCount": (settings.get("scheduleSettings") or {}).get("playoffTeamCount"),
                "currentMatchupPeriod": data.get("status", {}).get("currentMatchupPeriod"),
            }),
            "updated_at": time.time(),
        })
        n_leagues += 1

        for t in (data.get("teams") or []):
            tid = str(t.get("id"))
            rec = ((t.get("record") or {}).get("overall") or {})
            owners = [str(o) for o in (t.get("owners") or [])]
            primary = str(t.get("primaryOwner") or "")
            name = _team_name(t)
            mine = 1 if my_swid and (my_swid in owners or my_swid == primary) else 0
            if not mine and _norm(name) in want_names:
                mine = 1
                say("Matched %r by team name (SWID did not match)" % name)
            team_pk = "u%s:espn:%s:%s" % (user_id, league_id, tid)

            db.upsert_team({
                "pk": team_pk,
                "user_id": user_id,
                "league_pk": league_pk,
                "platform": "espn",
                "team_id": tid,
                "name": name,
                "logo": t.get("logo") or None,
                "owner": (t.get("abbrev") or None),
                "wins": rec.get("wins", 0) or 0,
                "losses": rec.get("losses", 0) or 0,
                "ties": rec.get("ties", 0) or 0,
                "points_for": round(rec.get("pointsFor", 0) or 0, 2),
                "points_against": round(rec.get("pointsAgainst", 0) or 0, 2),
                "rank": t.get("playoffSeed") or t.get("rankCalculatedFinal"),
                "is_mine": mine,
                "raw": json.dumps({"owners": owners, "abbrev": t.get("abbrev")}),
                "updated_at": time.time(),
            })
            n_teams += 1

            slots = []
            entries = ((t.get("roster") or {}).get("entries") or [])
            for i, e in enumerate(entries):
                ppe = e.get("playerPoolEntry") or {}
                p = ppe.get("player") or {}
                pid = str(e.get("playerId") or p.get("id") or "")
                if not pid:
                    continue
                slot_id = e.get("lineupSlotId")
                is_starter = 0 if slot_id in BENCH_SLOTS else 1
                slots.append({
                    "team_pk": team_pk, "player_id": pid,
                    "slot": SLOT.get(slot_id, str(slot_id)),
                    "is_starter": is_starter,
                    "ordering": i if is_starter else 100 + i,
                })
                proj, actual = _stat_points(p, week)
                pos = POSITION.get(p.get("defaultPositionId"))
                injury = p.get("injuryStatus")
                players[pid] = {
                    "pk": "espn:%s" % pid,
                    "platform": "espn",
                    "player_id": pid,
                    "name": p.get("fullName") or "Player %s" % pid,
                    "position": pos,
                    "nfl_team": PRO_TEAM.get(p.get("proTeamId")),
                    "status": "ACTIVE" if not p.get("injured") else "INJURED",
                    "injury": None if (injury or "").upper() in INJURY_OK else injury,
                    "headshot": ("https://a.espncdn.com/i/headshots/nfl/players/full/%s.png" % pid
                                 if pos != "D/ST" else None),
                    "proj_pts": proj,
                    "actual_pts": actual,
                    "raw": json.dumps({"ownership": ppe.get("ratings"),
                                       "percentOwned": (p.get("ownership") or {}).get("percentOwned"),
                                       "percentStarted": (p.get("ownership") or {}).get("percentStarted")}),
                    "updated_at": time.time(),
                }
            db.replace_roster(team_pk, slots)

    db.upsert_players(list(players.values()))
    out = {"leagues": n_leagues, "teams": n_teams}
    if problems:
        out["warning"] = " | ".join(problems)
    return out
