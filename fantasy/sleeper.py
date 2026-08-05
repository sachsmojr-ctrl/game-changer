"""Sleeper API client. Public read-only API — no auth required."""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from . import db

API = "https://api.sleeper.app/v1"
API2 = "https://api.sleeper.com"
CDN = "https://sleepercdn.com"
PLAYER_CACHE = os.path.join(db.DATA_DIR, "sleeper_players.json")
PLAYER_CACHE_TTL = 24 * 3600

STARTER_SLOTS = {"QB", "RB", "WR", "TE", "FLEX", "SUPER_FLEX", "REC_FLEX",
                 "WRRB_FLEX", "IDP_FLEX", "K", "DEF", "DL", "LB", "DB"}


class SleeperError(Exception):
    pass


def _get(url, timeout=45):
    req = urllib.request.Request(
        url, headers={"User-Agent": "GameChanger/1.0", "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise SleeperError("Sleeper returned 404 for %s" % url)
        raise SleeperError("Sleeper HTTP %s for %s" % (e.code, url))
    except urllib.error.URLError as e:
        raise SleeperError("Could not reach Sleeper: %s" % e.reason)


def nfl_state():
    try:
        return _get(API + "/state/nfl")
    except SleeperError:
        return {}


def get_user(username):
    u = _get("%s/user/%s" % (API, urllib.parse.quote(str(username))))
    if not u:
        raise SleeperError("No Sleeper user named %r" % username)
    return u


def get_leagues(user_id, season):
    return _get("%s/user/%s/leagues/nfl/%s" % (API, user_id, season)) or []


def get_rosters(league_id):
    return _get("%s/league/%s/rosters" % (API, league_id)) or []


def get_users(league_id):
    return _get("%s/league/%s/users" % (API, league_id)) or []


def get_matchups(league_id, week):
    try:
        return _get("%s/league/%s/matchups/%s" % (API, league_id, week)) or []
    except SleeperError:
        return []


def get_transactions(league_id, week):
    try:
        return _get("%s/league/%s/transactions/%s" % (API, league_id, week)) or []
    except SleeperError:
        return []


def all_players(force=False):
    """The full NFL player dictionary (~5MB). Cached on disk for a day."""
    if not force and os.path.exists(PLAYER_CACHE):
        age = time.time() - os.path.getmtime(PLAYER_CACHE)
        if age < PLAYER_CACHE_TTL:
            try:
                with open(PLAYER_CACHE, "r") as f:
                    return json.load(f)
            except (ValueError, OSError):
                pass
    data = _get(API + "/players/nfl", timeout=180)
    try:
        os.makedirs(db.DATA_DIR, exist_ok=True)
        with open(PLAYER_CACHE, "w") as f:
            json.dump(data, f)
    except OSError:
        pass
    return data


def projections(season, week):
    """Weekly projections. Undocumented endpoint — best effort, never fatal."""
    out = {}
    try:
        qs = urllib.parse.urlencode(
            [("season_type", "regular"), ("order_by", "pts_ppr")]
            + [("position[]", p) for p in ("QB", "RB", "WR", "TE", "K", "DEF")]
        )
        url = "%s/projections/nfl/%s/%s?%s" % (API2, season, week, qs)
        rows = _get(url, timeout=60) or []
        for row in rows:
            pid = str(row.get("player_id") or "")
            stats = row.get("stats") or {}
            if pid:
                out[pid] = stats.get("pts_ppr") or stats.get("pts_half_ppr") or stats.get("pts_std")
    except Exception:
        return {}
    return out


def _scoring(settings):
    rec = (settings or {}).get("rec", 0) or 0
    if rec >= 1:
        return "ppr"
    if rec >= 0.5:
        return "half_ppr"
    return "standard"


def _player_row(pid, p, proj):
    pos = p.get("position") or (p.get("fantasy_positions") or [None])[0]
    if pos == "DEF":
        head = "%s/images/team_logos/nfl/%s.png" % (CDN, str(pid).lower())
        name = "%s D/ST" % (p.get("team") or pid)
    else:
        head = "%s/content/nfl/players/%s.jpg" % (CDN, pid)
        name = p.get("full_name") or " ".join(
            x for x in (p.get("first_name"), p.get("last_name")) if x
        ) or str(pid)
    return {
        "pk": "sleeper:%s" % pid,
        "platform": "sleeper",
        "player_id": str(pid),
        "name": name,
        "position": pos,
        "nfl_team": p.get("team"),
        "status": p.get("status"),
        "injury": p.get("injury_status"),
        "headshot": head,
        "proj_pts": proj.get(str(pid)),
        "actual_pts": None,
        "raw": json.dumps({k: p.get(k) for k in
                           ("years_exp", "age", "depth_chart_order", "depth_chart_position",
                            "injury_body_part", "injury_notes", "number", "search_rank",
                            "height", "weight", "college", "birth_date")}),
        "updated_at": time.time(),
    }


def sync(user_id, username, season, progress=None):
    """Pull every league this user is in, plus rosters and the player pool."""
    def say(msg):
        if progress:
            progress(msg)

    say("Looking up Sleeper user %s" % username)
    user = get_user(username)
    # Two different ids are in play: `user_id` is the Game Changer account this
    # data belongs to, `sleeper_uid` is Sleeper's own id for the account being
    # synced. Conflating them writes a Sleeper id into the ownership column and
    # the rows become invisible to the account that created them.
    sleeper_uid = str(user["user_id"])

    say("Fetching leagues for %s" % season)
    leagues = get_leagues(sleeper_uid, season)
    if not leagues:
        return {"leagues": 0, "teams": 0,
                "warning": "Sleeper has no %s leagues for %s." % (season, username)}

    say("Loading NFL player pool")
    pool = all_players()
    state = nfl_state()
    week = state.get("display_week") or state.get("week") or 1
    say("Loading week %s projections" % week)
    proj = projections(season, week)

    db.upsert_players([_player_row(pid, p, proj) for pid, p in pool.items() if p])

    n_teams = 0
    for lg in leagues:
        league_id = str(lg["league_id"])
        say("Syncing league: %s" % lg.get("name"))
        league_pk = "u%s:sleeper:%s" % (user_id, league_id)
        avatar = lg.get("avatar")
        db.upsert_league({
            "pk": league_pk,
            "user_id": user_id,
            "platform": "sleeper",
            "league_id": league_id,
            "season": str(lg.get("season") or season),
            "name": lg.get("name") or "Sleeper League",
            "logo": ("%s/avatars/%s" % (CDN, avatar)) if avatar else None,
            "team_count": lg.get("total_rosters"),
            "scoring": _scoring(lg.get("scoring_settings")),
            "raw": json.dumps({
                "roster_positions": lg.get("roster_positions"),
                "scoring_settings": lg.get("scoring_settings"),
                "settings": lg.get("settings"),
                "status": lg.get("status"),
            }),
            "updated_at": time.time(),
        })

        users = {str(u["user_id"]): u for u in get_users(league_id)}
        rosters = get_rosters(league_id)
        # Standings: sort by wins then points-for, matching Sleeper's default.
        ordered = sorted(
            rosters,
            key=lambda r: (
                -(r.get("settings", {}).get("wins", 0)),
                -((r.get("settings", {}).get("fpts", 0) or 0)
                  + (r.get("settings", {}).get("fpts_decimal", 0) or 0) / 100.0),
            ),
        )
        rank_of = {str(r.get("roster_id")): i + 1 for i, r in enumerate(ordered)}

        starter_slots = [s for s in (lg.get("roster_positions") or []) if s != "BN"]

        for r in rosters:
            rid = str(r.get("roster_id"))
            owner_id = str(r.get("owner_id") or "")
            u = users.get(owner_id, {})
            meta = u.get("metadata") or {}
            team_name = meta.get("team_name") or u.get("display_name") or "Team %s" % rid
            av = meta.get("avatar") or u.get("avatar")
            if av and str(av).startswith("http"):
                logo = av
            elif av:
                logo = "%s/avatars/%s" % (CDN, av)
            else:
                logo = None
            s = r.get("settings") or {}
            pf = (s.get("fpts", 0) or 0) + (s.get("fpts_decimal", 0) or 0) / 100.0
            pa = (s.get("fpts_against", 0) or 0) + (s.get("fpts_against_decimal", 0) or 0) / 100.0
            team_pk = "u%s:sleeper:%s:%s" % (user_id, league_id, rid)

            db.upsert_team({
                "pk": team_pk,
                "user_id": user_id,
                "league_pk": league_pk,
                "platform": "sleeper",
                "team_id": rid,
                "name": team_name,
                "logo": logo,
                "owner": u.get("display_name"),
                "wins": s.get("wins", 0) or 0,
                "losses": s.get("losses", 0) or 0,
                "ties": s.get("ties", 0) or 0,
                "points_for": round(pf, 2),
                "points_against": round(pa, 2),
                "rank": rank_of.get(rid),
                "is_mine": 1 if owner_id == sleeper_uid else 0,
                "raw": json.dumps({"roster_id": rid, "owner_id": owner_id}),
                "updated_at": time.time(),
            })
            n_teams += 1

            starters = [str(p) for p in (r.get("starters") or []) if p and p != "0"]
            bench = [str(p) for p in (r.get("players") or []) if p and str(p) not in starters]
            reserve = {str(p) for p in (r.get("reserve") or []) if p}
            slots = []
            for i, pid in enumerate(starters):
                slots.append({"team_pk": team_pk, "player_id": pid,
                              "slot": starter_slots[i] if i < len(starter_slots) else "FLEX",
                              "is_starter": 1, "ordering": i})
            for i, pid in enumerate(bench):
                slots.append({"team_pk": team_pk, "player_id": pid,
                              "slot": "IR" if pid in reserve else "BE",
                              "is_starter": 0, "ordering": 100 + i})
            db.replace_roster(team_pk, slots)

    return {"leagues": len(leagues), "teams": n_teams, "week": week}


def game_log(player_id, season, season_type="regular"):
    """Per-week stats for one player, including PPR fantasy points.

    Undocumented endpoint — returns {} rather than raising so a player page
    still renders its bio when stats are unavailable.
    """
    try:
        url = ("%s/stats/nfl/player/%s?season_type=%s&season=%s&grouping=week"
               % (API2, urllib.parse.quote(str(player_id)), season_type, season))
        raw = _get(url, timeout=45) or {}
    except Exception:
        return []
    rows = []
    for wk, entry in (raw or {}).items():
        if not entry:
            continue
        s = entry.get("stats") or {}
        if not s:
            continue
        opp = entry.get("opponent")
        rows.append({
            "week": int(wk),
            "opponent": opp,
            "points_ppr": s.get("pts_ppr"),
            "points_half": s.get("pts_half_ppr"),
            "points_std": s.get("pts_std"),
            "snaps": s.get("off_snp"),
            "targets": s.get("rec_tgt"),
            "rec": s.get("rec"),
            "rec_yd": s.get("rec_yd"),
            "rec_td": s.get("rec_td"),
            "rush_att": s.get("rush_att"),
            "rush_yd": s.get("rush_yd"),
            "rush_td": s.get("rush_td"),
            "pass_yd": s.get("pass_yd"),
            "pass_td": s.get("pass_td"),
            "pass_int": s.get("pass_int"),
        })
    rows.sort(key=lambda r: r["week"])
    return rows


def find_by_name(name, position=None, nfl_team=None):
    """Locate a player in the Sleeper pool by name.

    Names are NOT unique — the pool holds several distinct players sharing a
    name (two "Kenneth Walker"s, for one). Score candidates on position, team,
    and whether they are actually active so the fantasy-relevant one wins.
    """
    if not name:
        return None, None
    want = "".join(ch for ch in str(name).lower() if ch.isalnum())
    if not want:
        return None, None

    best, best_score = None, -1
    for pid, p in all_players().items():
        if not p:
            continue
        full = p.get("full_name") or " ".join(
            x for x in (p.get("first_name"), p.get("last_name")) if x)
        if "".join(ch for ch in str(full).lower() if ch.isalnum()) != want:
            continue
        score = 0
        if position and (p.get("position") or "") == position:
            score += 4
        if nfl_team and (p.get("team") or "") == nfl_team:
            score += 4
        if p.get("team"):                      # rostered somewhere = active
            score += 2
        if (p.get("status") or "").lower() == "active":
            score += 2
        if p.get("years_exp") is not None:
            score += 1
        if score > best_score:
            best, best_score = (pid, p), score
    return best if best else (None, None)
