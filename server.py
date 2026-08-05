#!/usr/bin/env python3
"""Game Changer: a Will Sachs Production — local web server.

Standard library only (plus the optional `anthropic` package for AI features).
Run:  python3 server.py    then open http://127.0.0.1:8787
"""
import json
import os
import re
import sys
import threading
import traceback
import urllib.parse
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fantasy import ai, auth, db, espn, sleeper  # noqa: E402

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(ROOT, "static")
# Render (and most hosts) inject $PORT and expect the process to bind 0.0.0.0.
# Locally the default stays 127.0.0.1 so the app is not exposed by accident.
ON_HOST = bool(os.environ.get("PORT") or os.environ.get("RENDER"))
HOST = os.environ.get("GAME_CHANGER_HOST",
                      os.environ.get("FANTASY_HQ_HOST",
                                     "0.0.0.0" if ON_HOST else "127.0.0.1"))
PORT = int(os.environ.get("PORT")
           or os.environ.get("GAME_CHANGER_PORT")
           or os.environ.get("FANTASY_HQ_PORT")
           or 8787)
# Behind Render's TLS terminator every response is served over HTTPS, so the
# session cookie can be marked Secure. Locally it must not be, or the browser
# drops it on plain http.
SECURE_COOKIES = bool(os.environ.get("GAME_CHANGER_SECURE_COOKIES") or ON_HOST)

MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".json": "application/json",
        ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon"}

COOKIE_NAME = "gc_session"
_sync_locks = {}
_locks_guard = threading.Lock()

SETTING_KEYS = ["sleeper_username", "espn_swid", "espn_s2", "espn_league_ids",
                "season", "anthropic_api_key", "model_fast", "model_deep",
                "espn_team_names"]
SECRET_KEYS = {"espn_s2", "anthropic_api_key"}

# Endpoints reachable without a session.
PUBLIC_PATHS = {"/api/auth/login", "/api/auth/signup", "/api/auth/me", "/healthz"}


def sync_lock(user_id):
    with _locks_guard:
        if user_id not in _sync_locks:
            _sync_locks[user_id] = threading.Lock()
        return _sync_locks[user_id]


def current_season(user_id):
    return db.get_setting(user_id, "season") or str(
        sleeper.nfl_state().get("season") or "2026")


COOKIE_PATTERNS = {
    "espn_swid": re.compile(r"SWID\s*=\s*(\{[^}\s;,'\"]*\}|[^;,\s'\"\]]+)", re.I),
    "espn_s2":   re.compile(r"espn_s2\s*=\s*([^;,\s'\"\]]+)", re.I),
}


def parse_cookie_blob(blob):
    """Pull SWID and espn_s2 out of whatever the user pasted."""
    found = {}
    for key, pat in COOKIE_PATTERNS.items():
        m = pat.search(blob or "")
        if m:
            found[key] = m.group(1)
    return found


def clean_cookie(name, value):
    """Accept a cookie however it was copied: bare, name=value, quoted, trailing ;."""
    v = (value or "").strip()
    for _ in range(2):
        v = v.strip().strip(";").strip().strip('"').strip("'").strip()
        if v.lower().startswith(name.lower() + "="):
            v = v[len(name) + 1:]
    if name.lower() == "swid" and v and not v.startswith("{"):
        v = "{%s}" % v.strip("{}")
    return v



def _inches(h):
    try:
        n = int(str(h).strip())
        return "%d\'%d\"" % (n // 12, n % 12)
    except (ValueError, TypeError):
        return str(h or "") or None


def player_detail(user_id, platform, player_id, name=""):
    """Bio + PPR game log for one player.

    ESPN rosters carry far less biographical data than Sleeper's pool, so an
    ESPN player is matched into that pool by name to fill in the gaps.
    """
    row = db.conn().execute(
        "SELECT * FROM players WHERE pk = ?", ("%s:%s" % (platform, player_id),)).fetchone()
    base = dict(row) if row else {}
    raw = {}
    try:
        raw = json.loads(base.get("raw") or "{}")
    except ValueError:
        raw = {}

    sleeper_id = player_id if platform == "sleeper" else None
    if not sleeper_id or not raw.get("college"):
        # Name lookup fills in missing bio, and supplies the id only for
        # non-Sleeper platforms. For a Sleeper player the roster id is
        # authoritative — names are not unique (there are two "Kenneth Walker"s)
        # and overwriting it pulls a different player's stats entirely.
        sid, sp = sleeper.find_by_name(
            name or base.get("name"),
            position=base.get("position"),
            nfl_team=base.get("nfl_team"))
        if sp:
            if not sleeper_id:
                sleeper_id = sid
            for k in ("height", "weight", "college", "age", "years_exp", "birth_date", "number"):
                if raw.get(k) in (None, ""):
                    raw[k] = sp.get(k)
            if not base.get("position"):
                base["position"] = sp.get("position")
            if not base.get("nfl_team"):
                base["nfl_team"] = sp.get("team")

    season = current_season(user_id)
    log = []
    if sleeper_id:
        log = sleeper.game_log(sleeper_id, season)
        if not log:                       # preseason: fall back to last year
            try:
                log = sleeper.game_log(sleeper_id, str(int(season) - 1))
                if log:
                    season = str(int(season) - 1)
            except (ValueError, TypeError):
                pass

    played = [r for r in log if r.get("points_ppr") is not None]
    total = sum(r["points_ppr"] for r in played)
    return {
        "name": base.get("name") or name,
        "position": base.get("position"),
        "nfl_team": base.get("nfl_team"),
        "headshot": base.get("headshot"),
        "injury": base.get("injury"),
        "status": base.get("status"),
        "proj_pts": base.get("proj_pts"),
        "bio": {
            "height": _inches(raw.get("height")),
            "weight": ("%s lb" % raw["weight"]) if raw.get("weight") else None,
            "age": raw.get("age"),
            "years_exp": raw.get("years_exp"),
            "college": raw.get("college"),
            "number": raw.get("number"),
            "birth_date": raw.get("birth_date"),
            "depth": raw.get("depth_chart_order"),
        },
        "season": season,
        "game_log": log,
        "totals": {
            "games": len(played),
            "total_ppr": round(total, 1),
            "avg_ppr": round(total / len(played), 1) if played else None,
            "best": round(max((r["points_ppr"] for r in played), default=0), 1),
        },
    }


_POOL_CACHE = {"at": 0, "rows": None}
POOL_TTL = 3600


def draft_pool():
    """Draftable players ordered by Sleeper's own `search_rank`.

    Sleeper publishes no public ADP endpoint, so search_rank — their internal
    ordering, which drives the app's own draft screens — is the closest proxy
    available. Labelled as "Rank" in the UI rather than "ADP" for that reason.
    """
    import time as _t
    if _POOL_CACHE["rows"] and _t.time() - _POOL_CACHE["at"] < POOL_TTL:
        return _POOL_CACHE["rows"]
    pool = sleeper.all_players()
    rows = []
    for pid, p in pool.items():
        if not p:
            continue
        pos = p.get("position") or (p.get("fantasy_positions") or [None])[0]
        if pos not in ("QB", "RB", "WR", "TE", "K", "DEF"):
            continue
        rank = p.get("search_rank")
        # Sleeper does not rank team defenses at all, but they are draftable.
        # Sort them after every ranked player rather than dropping them.
        unranked = pos == "DEF" and not rank
        if unranked:
            rank = 10000
        elif not rank or rank >= 9999:
            continue
        if not p.get("team") and pos != "DEF":
            continue                                  # unsigned / inactive
        name = p.get("full_name") or " ".join(
            x for x in (p.get("first_name"), p.get("last_name")) if x) or str(pid)
        rows.append({
            "player_id": str(pid),
            "name": ("%s D/ST" % p.get("team")) if pos == "DEF" else name,
            "position": pos,
            "nfl_team": p.get("team"),
            "rank": rank,
            "unranked": unranked,
            "bye": p.get("bye_week"),
            "injury": p.get("injury_status"),
            "years_exp": p.get("years_exp"),
        })
    # search_rank has ties; settle them so the order is stable between loads.
    rows.sort(key=lambda r: (r["rank"], r["position"], r["name"]))
    for i, r in enumerate(rows, 1):
        r["board_rank"] = i
    _POOL_CACHE.update({"at": _t.time(), "rows": rows})
    return rows


# --- signup / login throttle -------------------------------------------------
# In-memory and per-process, which is fine for a single Render instance. It is
# there to stop trivial scripted abuse, not as a serious DDoS defence.
_attempts = {}
_attempts_guard = threading.Lock()
RATE_WINDOW = 300          # seconds
RATE_MAX = {"signup": 5, "login": 20}


def rate_ok(kind, ip):
    import time as _t
    now = _t.time()
    key = (kind, ip)
    with _attempts_guard:
        hits = [t for t in _attempts.get(key, []) if now - t < RATE_WINDOW]
        if len(hits) >= RATE_MAX.get(kind, 20):
            _attempts[key] = hits
            return False
        hits.append(now)
        _attempts[key] = hits
        # Keep the dict from growing without bound on a long-lived process.
        if len(_attempts) > 5000:
            for k in [k for k, v in _attempts.items() if not any(now - t < RATE_WINDOW for t in v)]:
                _attempts.pop(k, None)
    return True

class Handler(BaseHTTPRequestHandler):
    server_version = "GameChanger"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("GAME_CHANGER_VERBOSE"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def handle_one_request(self):
        try:
            BaseHTTPRequestHandler.handle_one_request(self)
        except (ConnectionResetError, BrokenPipeError):
            self.close_connection = True

    # ---------- plumbing ----------

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code=200, cookies=None):
        self._send(code, json.dumps(obj), "application/json", cookies)

    def _err(self, msg, code=400):
        self._json({"error": str(msg)}, code)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return {}

    def _session_token(self):
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        try:
            jar = SimpleCookie()
            jar.load(raw)
            return jar[COOKIE_NAME].value if COOKIE_NAME in jar else None
        except Exception:
            return None

    def _user(self):
        return auth.user_for_token(self._session_token())

    def _set_session_cookie(self, token):
        # HttpOnly keeps the token out of reach of page JavaScript; SameSite=Lax
        # blocks it from riding along on cross-site requests.
        return [("Set-Cookie",
                 "%s=%s; HttpOnly; SameSite=Lax; Path=/; Max-Age=%d%s"
                 % (COOKIE_NAME, token, auth.SESSION_DAYS * 86400,
                    "; Secure" if SECURE_COOKIES else ""))]

    def _clear_session_cookie(self):
        return [("Set-Cookie", "%s=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0%s"
                 % (COOKIE_NAME, "; Secure" if SECURE_COOKIES else ""))]

    def _sse_open(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

    def _sse(self, obj):
        try:
            self.wfile.write(("data: %s\n\n" % json.dumps(obj)).encode("utf-8"))
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    # ---------- routing ----------

    def do_GET(self):
        try:
            self.route_get()
        except Exception as e:
            traceback.print_exc()
            try:
                self._err(e, 500)
            except OSError:
                pass

    def do_HEAD(self):
        # `_send` already suppresses the body for HEAD; without this method
        # BaseHTTPRequestHandler answers 501 for every HEAD request.
        self.do_GET()

    def do_POST(self):
        try:
            self.route_post()
        except Exception as e:
            traceback.print_exc()
            try:
                self._err(e, 500)
            except OSError:
                pass

    def route_get(self):
        parsed = urllib.parse.urlparse(self.path)
        path, q = parsed.path, urllib.parse.parse_qs(parsed.query)
        user_id = self._user()

        # The front door: the app if you're signed in, the landing page if not.
        if path in ("/", "/index.html"):
            return self.serve_static("index.html" if user_id else "landing.html")
        if path == "/app":
            if not user_id:
                return self._send(302, b"", "text/html", [("Location", "/")])
            return self.serve_static("index.html")
        if path.startswith("/static/"):
            return self.serve_static(path[len("/static/"):])

        if path == "/healthz":
            # Must sit ahead of the auth gate — Render polls it unauthenticated,
            # and a 401 here marks the instance unhealthy and restarts it.
            return self._json({"ok": True, "accounts": auth.user_count()})

        if path == "/api/auth/me":
            if not user_id:
                return self._json({"authenticated": False, "has_accounts": auth.user_count() > 0})
            u = auth.get_user(user_id)
            return self._json({"authenticated": True, "user": u})

        if not user_id:
            return self._err("Not signed in", 401)

        if path == "/api/status":
            s = db.all_settings(user_id)
            teams = db.my_teams(user_id)
            return self._json({
                "configured": {k: bool(s.get(k)) for k in SETTING_KEYS},
                "settings": {k: ("••••••••" if k in SECRET_KEYS and s.get(k) else s.get(k, ""))
                             for k in SETTING_KEYS},
                "ai_ready": ai.has_key(user_id),
                "team_count": len(teams),
                "league_count": len({t["league_pk"] for t in teams}),
                "season": current_season(user_id),
                "user": auth.get_user(user_id),
                "models": {
                    "choices": ai.MODEL_CHOICES,
                    "fast": ai.model_for(user_id, "chat"),
                    "deep": ai.model_for(user_id, "trade"),
                    "fast_modes": sorted(ai.FAST_MODES),
                },
            })

        if path == "/api/nfl_state":
            return self._json(sleeper.nfl_state())

        if path == "/api/teams":
            return self._json({"teams": db.my_teams(user_id)})

        if path == "/api/team":
            pk = (q.get("pk") or [""])[0]
            t = db.team_detail(user_id, pk)
            if not t:
                return self._err("No such team", 404)
            t["league_standings"] = db.league_teams(user_id, t["league_pk"])
            return self._json(t)


        if path == "/api/player":
            pid = (q.get("id") or [""])[0]
            platform = (q.get("platform") or ["sleeper"])[0]
            name = (q.get("name") or [""])[0]
            return self._json(player_detail(user_id, platform, pid, name))



        if path == "/api/draft/pool":
            return self._json({"players": draft_pool()})

        if path == "/api/mocks":
            return self._json({"mocks": db.mock_list(user_id)})

        if path == "/api/mock":
            mid = (q.get("id") or [""])[0]
            m = db.mock_get(user_id, mid)
            if not m:
                return self._err("No such mock draft", 404)
            return self._json(m)

        if path == "/api/chat/history":
            thread = (q.get("thread") or ["main"])[0]
            return self._json({"messages": db.chat_history(user_id, thread)})

        return self._err("Not found", 404)

    def route_post(self):
        path = urllib.parse.urlparse(self.path).path
        body = self._body()

        # ---- auth (no session required) ----
        if path == "/api/auth/signup":
            if not rate_ok("signup", self.client_address[0]):
                return self._err("Too many signup attempts. Try again in a few minutes.", 429)
            try:
                uid = auth.signup(body.get("email"), body.get("password"),
                                  body.get("display_name"))
            except auth.AuthError as e:
                return self._err(e, 400)
            token = auth.create_session(uid)
            return self._json({"ok": True, "user": auth.get_user(uid)},
                              cookies=self._set_session_cookie(token))

        if path == "/api/auth/login":
            if not rate_ok("login", self.client_address[0]):
                return self._err("Too many login attempts. Try again in a few minutes.", 429)
            try:
                uid = auth.login(body.get("email"), body.get("password"))
            except auth.AuthError as e:
                return self._err(e, 401)
            token = auth.create_session(uid)
            return self._json({"ok": True, "user": auth.get_user(uid)},
                              cookies=self._set_session_cookie(token))

        if path == "/api/auth/logout":
            auth.destroy_session(self._session_token())
            return self._json({"ok": True}, cookies=self._clear_session_cookie())

        user_id = self._user()
        if not user_id:
            return self._err("Not signed in", 401)

        if path == "/api/settings":
            blob = (body.get("espn_cookie_blob") or "").strip()
            if blob:
                for k, v in parse_cookie_blob(blob).items():
                    if not (body.get(k) or "").strip():
                        body[k] = v
                body.pop("espn_cookie_blob", None)
            for k in SETTING_KEYS:
                if k in body:
                    v = (body[k] or "").strip()
                    if k in SECRET_KEYS and v == "••••••••":
                        continue
                    if k == "espn_swid":
                        v = clean_cookie("SWID", v)
                    elif k == "espn_s2":
                        v = clean_cookie("espn_s2", v)
                    db.set_setting(user_id, k, v)
            return self._json({"ok": True})

        if path == "/api/sync":
            return self.do_sync(user_id, body)

        if path == "/api/ai/stream":
            return self.do_ai_stream(user_id, body)


        if path == "/api/mock/save":
            try:
                teams = int(body.get("teams") or 0)
                rounds = int(body.get("rounds") or 0)
            except (TypeError, ValueError):
                return self._err("Teams and rounds must be numbers")
            if not (2 <= teams <= 20):
                return self._err("Teams must be between 2 and 20")
            if not (1 <= rounds <= 30):
                return self._err("Rounds must be between 1 and 30")
            mid = db.mock_save(user_id, body.get("name"), teams, rounds,
                               body.get("league_pk"), body.get("team_names"),
                               body.get("picks"), body.get("id"))
            return self._json({"ok": True, "id": mid})

        if path == "/api/mock/delete":
            ok = db.mock_delete(user_id, body.get("id"))
            return self._json({"ok": ok})

        if path == "/api/chat/clear":
            db.chat_clear(user_id, body.get("thread") or "main")
            return self._json({"ok": True})

        if path == "/api/cache/clear":
            db.cache_clear(user_id, body.get("prefix") or "")
            return self._json({"ok": True})

        return self._err("Not found", 404)

    # ---------- static ----------

    def serve_static(self, rel):
        rel = urllib.parse.unquote(rel)
        target = os.path.normpath(os.path.join(STATIC, rel))
        if not target.startswith(STATIC + os.sep) and target != STATIC:
            return self._err("Forbidden", 403)
        if not os.path.isfile(target):
            return self._err("Not found", 404)
        ctype = MIME.get(os.path.splitext(target)[1], "application/octet-stream")
        with open(target, "rb") as f:
            self._send(200, f.read(), ctype)

    # ---------- sync ----------

    def do_sync(self, user_id, body):
        lock = sync_lock(user_id)
        if not lock.acquire(blocking=False):
            return self._err("A sync is already running.", 409)
        self._sse_open()
        try:
            season = (body.get("season") or current_season(user_id)).strip()
            db.set_setting(user_id, "season", season)
            platforms = body.get("platforms") or ["sleeper", "espn"]
            totals = {"leagues": 0, "teams": 0}
            warnings = []

            def progress(msg):
                self._sse({"type": "progress", "message": msg})

            if "sleeper" in platforms:
                user = db.get_setting(user_id, "sleeper_username")
                if user:
                    try:
                        db.clear_platform(user_id, "sleeper")
                        r = sleeper.sync(user_id, user, season, progress)
                        totals["leagues"] += r.get("leagues", 0)
                        totals["teams"] += r.get("teams", 0)
                        if r.get("warning"):
                            warnings.append(r["warning"])
                    except Exception as e:
                        warnings.append("Sleeper: %s" % e)
                        self._sse({"type": "progress", "message": "Sleeper failed: %s" % e})
                else:
                    self._sse({"type": "progress",
                               "message": "Sleeper username not set — skipping"})

            if "espn" in platforms:
                swid = db.get_setting(user_id, "espn_swid")
                s2 = db.get_setting(user_id, "espn_s2")
                ids = [x.strip() for x in (db.get_setting(user_id, "espn_league_ids") or "")
                       .replace("\n", ",").split(",") if x.strip()]
                names = [x.strip() for x in (db.get_setting(user_id, "espn_team_names") or "")
                         .replace("\n", ",").split(",") if x.strip()]
                if swid and s2:
                    try:
                        db.clear_platform(user_id, "espn")
                        r = espn.sync(user_id, ids, season, swid, s2, progress,
                                      my_team_names=names)
                        totals["leagues"] += r.get("leagues", 0)
                        totals["teams"] += r.get("teams", 0)
                        if r.get("warning"):
                            warnings.append(r["warning"])
                    except Exception as e:
                        warnings.append("ESPN: %s" % e)
                        self._sse({"type": "progress", "message": "ESPN failed: %s" % e})
                else:
                    self._sse({"type": "progress",
                               "message": "ESPN not connected — skipping"})

            self._sse({"type": "done", "totals": totals, "warnings": warnings,
                       "my_teams": len(db.my_teams(user_id))})
        except Exception as e:
            traceback.print_exc()
            self._sse({"type": "error", "message": str(e)})
        finally:
            lock.release()

    # ---------- AI ----------

    def do_ai_stream(self, user_id, body):
        mode = body.get("mode") or "chat"
        prompt = (body.get("prompt") or "").strip()
        team_pk = body.get("team_pk") or ""
        thread = body.get("thread") or "main"
        use_history = bool(body.get("use_history"))
        force = bool(body.get("force"))
        cache_ttl = body.get("cache_ttl")

        self._sse_open()
        try:
            if not ai.has_key(user_id):
                # `code` lets the page render the full setup walkthrough
                # instead of a dead-end error string.
                self._sse({"type": "error", "code": "no_api_key",
                           "message": "This feature needs your own Anthropic API key."})
                return
            if not db.my_teams(user_id):
                self._sse({"type": "error", "code": "no_teams",
                           "message": "Connect a league first so there's a roster to analyze."})
                return

            cache_key = "%s:%s" % (mode, team_pk or "global")
            if cache_ttl and not force:
                hit = db.cache_get(user_id, cache_key, int(cache_ttl))
                if hit:
                    self._sse({"type": "text", "text": hit.get("text", "")})
                    if hit.get("sources"):
                        self._sse({"type": "sources", "sources": hit["sources"]})
                    prior = hit.get("usage") or {}
                    self._sse({"type": "usage", "cached": True, "cost_usd": 0.0,
                               "model_label": prior.get("model_label", ""),
                               "original_cost_usd": prior.get("cost_usd")})
                    self._sse({"type": "done", "cached": True,
                               "generated_at": hit.get("generated_at")})
                    return

            if mode in ("advice", "targets", "trade") and team_pk:
                context = ai.team_context(user_id, team_pk, depth="full")
            elif team_pk:
                context = ai.team_context(user_id, team_pk, depth="league")
            else:
                context = ai.all_teams_context(user_id)

            if not prompt:
                prompt = {
                    "news": "Give me today's NFL briefing.",
                    "advice": "Analyze my team and tell me what to do.",
                    "targets": "Who should I be targeting on waivers and in trades this week?",
                }.get(mode, "What should I do?")

            history = db.chat_history(user_id, thread, limit=20) if use_history else []
            if mode == "chat":
                db.chat_add(user_id, thread, "user", prompt)

            text_parts, sources, usage = [], [], None
            for kind, payload in ai.stream(user_id, mode, prompt, context, history):
                if kind == "usage":
                    usage = payload
                    self._sse({"type": "usage", **payload})
                elif kind == "text":
                    text_parts.append(payload)
                    if not self._sse({"type": "text", "text": payload}):
                        return
                elif kind == "thinking":
                    if not self._sse({"type": "thinking", "text": payload}):
                        return
                elif kind == "search":
                    self._sse({"type": "search", **payload})
                elif kind == "sources":
                    sources.extend(payload)
                    self._sse({"type": "sources", "sources": payload})
                elif kind == "error":
                    self._sse({"type": "error", "message": payload})
                    return

            full = "".join(text_parts)
            if mode == "chat":
                db.chat_add(user_id, thread, "assistant", full)
            if cache_ttl:
                import datetime
                db.cache_put(user_id, cache_key, {
                    "text": full, "sources": sources, "usage": usage,
                    "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
                })
            self._sse({"type": "done", "cached": False})

        except ai.MissingKey as e:
            self._sse({"type": "error", "message": str(e)})
        except Exception as e:
            traceback.print_exc()
            self._sse({"type": "error", "message": str(e)})


def main():
    db.init()
    auth.init()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    httpd.daemon_threads = True
    print("\n  Game Changer: a Will Sachs Production")
    print("  running at http://%s:%s" % (HOST, PORT))
    print("  accounts: %d | data: %s" % (auth.user_count(), db.DB_PATH))
    print("  Ctrl-C to stop\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  Shutting down.")
        httpd.shutdown()


if __name__ == "__main__":
    main()
