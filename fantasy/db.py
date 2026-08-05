"""SQLite storage for Game Changer. Stdlib only.

Every row that belongs to a person carries a `user_id`. The NFL player pool is
deliberately global — it's public data and identical for everyone.
"""
import json
import os
import sqlite3
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# In production this points at a mounted persistent disk; without one the
# database lives inside the container and is lost on every restart.
DATA_DIR = os.environ.get("GAME_CHANGER_DATA") or os.path.join(ROOT, "data")
DB_PATH = os.path.join(DATA_DIR, "fantasy.db")

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    user_id INTEGER,
    key     TEXT,
    value   TEXT,
    PRIMARY KEY (user_id, key)
);

CREATE TABLE IF NOT EXISTS leagues (
    pk         TEXT PRIMARY KEY,
    user_id    INTEGER,
    platform   TEXT NOT NULL,
    league_id  TEXT NOT NULL,
    season     TEXT,
    name       TEXT,
    logo       TEXT,
    team_count INTEGER,
    scoring    TEXT,
    raw        TEXT,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS teams (
    pk         TEXT PRIMARY KEY,
    user_id    INTEGER,
    league_pk  TEXT NOT NULL,
    platform   TEXT NOT NULL,
    team_id    TEXT NOT NULL,
    name       TEXT,
    logo       TEXT,
    owner      TEXT,
    wins       INTEGER DEFAULT 0,
    losses     INTEGER DEFAULT 0,
    ties       INTEGER DEFAULT 0,
    points_for REAL DEFAULT 0,
    points_against REAL DEFAULT 0,
    rank       INTEGER,
    is_mine    INTEGER DEFAULT 0,
    raw        TEXT,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS roster_slots (
    team_pk    TEXT NOT NULL,
    player_id  TEXT NOT NULL,
    slot       TEXT,
    is_starter INTEGER DEFAULT 0,
    ordering   INTEGER DEFAULT 0,
    PRIMARY KEY (team_pk, player_id)
);

CREATE TABLE IF NOT EXISTS players (
    pk         TEXT PRIMARY KEY,
    platform   TEXT NOT NULL,
    player_id  TEXT NOT NULL,
    name       TEXT,
    position   TEXT,
    nfl_team   TEXT,
    status     TEXT,
    injury     TEXT,
    headshot   TEXT,
    proj_pts   REAL,
    actual_pts REAL,
    raw        TEXT,
    updated_at REAL
);

CREATE TABLE IF NOT EXISTS ai_cache (
    user_id    INTEGER,
    key        TEXT,
    payload    TEXT,
    created_at REAL,
    PRIMARY KEY (user_id, key)
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER,
    thread     TEXT NOT NULL DEFAULT 'main',
    role       TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at REAL
);

"""

# Indexes are applied only after migrate() has added the user_id columns —
# on an upgraded database those columns don't exist yet when tables are created.
INDEXES = """
CREATE INDEX IF NOT EXISTS idx_teams_league ON teams(league_pk);
CREATE INDEX IF NOT EXISTS idx_teams_user   ON teams(user_id);
CREATE INDEX IF NOT EXISTS idx_leagues_user ON leagues(user_id);
CREATE INDEX IF NOT EXISTS idx_roster_team  ON roster_slots(team_pk);
CREATE INDEX IF NOT EXISTS idx_chat_thread  ON chat_messages(user_id, thread, id);
"""


def conn():
    c = getattr(_local, "conn", None)
    if c is None:
        os.makedirs(DATA_DIR, exist_ok=True)
        c = sqlite3.connect(DB_PATH, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        _local.conn = c
    return c


def _columns(c, table):
    try:
        return {r["name"] for r in c.execute("PRAGMA table_info(%s)" % table)}
    except sqlite3.Error:
        return set()


def migrate():
    """Bring a pre-accounts database up to the multi-user schema in place."""
    c = conn()
    # 1. Add user_id where it's simply missing.
    for table in ("leagues", "teams", "chat_messages"):
        cols = _columns(c, table)
        if cols and "user_id" not in cols:
            c.execute("ALTER TABLE %s ADD COLUMN user_id INTEGER" % table)

    # 2. settings/ai_cache had `key` as the sole primary key, which cannot hold
    #    two users' values. SQLite can't alter a primary key, so rebuild.
    for table, extra in (("settings", "value TEXT"),
                         ("ai_cache", "payload TEXT, created_at REAL")):
        cols = _columns(c, table)
        if cols and "user_id" not in cols:
            names = [n for n in cols]
            c.execute("ALTER TABLE %s RENAME TO %s_old" % (table, table))
            c.execute(
                "CREATE TABLE %s (user_id INTEGER, key TEXT, %s, PRIMARY KEY (user_id, key))"
                % (table, extra))
            c.execute("INSERT INTO %s (user_id, %s) SELECT NULL, %s FROM %s_old"
                      % (table, ", ".join(names), ", ".join(names), table))
            c.execute("DROP TABLE %s_old" % table)
    c.commit()


def init():
    os.makedirs(DATA_DIR, exist_ok=True)
    c = conn()
    c.executescript(SCHEMA)   # no-op for tables that already exist
    c.commit()
    migrate()                 # add user_id / rebuild composite keys
    c.executescript(INDEXES)  # now safe to index those columns
    c.executescript(MOCK_SCHEMA)
    c.commit()
    try:
        os.chmod(DB_PATH, 0o600)
    except OSError:
        pass


def scope(user_id, platform=None):
    """Prefix for keys owned by one user, so two people in the same league
    don't collide on a shared primary key."""
    return "u%s" % user_id


# ---------- settings (per user) ----------

def set_setting(user_id, key, value):
    c = conn()
    c.execute(
        "INSERT INTO settings(user_id, key, value) VALUES(?,?,?) "
        "ON CONFLICT(user_id, key) DO UPDATE SET value=excluded.value",
        (user_id, key, value if value is not None else ""),
    )
    c.commit()


def get_setting(user_id, key, default=None):
    row = conn().execute(
        "SELECT value FROM settings WHERE user_id=? AND key=?", (user_id, key)).fetchone()
    if row is None or row["value"] == "":
        return default
    return row["value"]


def all_settings(user_id):
    return {r["key"]: r["value"] for r in
            conn().execute("SELECT key, value FROM settings WHERE user_id=?", (user_id,))}


# ---------- upserts ----------

def upsert_league(d):
    conn().execute(
        """INSERT INTO leagues(pk, user_id, platform, league_id, season, name, logo,
                               team_count, scoring, raw, updated_at)
           VALUES(:pk,:user_id,:platform,:league_id,:season,:name,:logo,
                  :team_count,:scoring,:raw,:updated_at)
           ON CONFLICT(pk) DO UPDATE SET
             season=excluded.season, name=excluded.name, logo=excluded.logo,
             team_count=excluded.team_count, scoring=excluded.scoring,
             raw=excluded.raw, updated_at=excluded.updated_at""", d)
    conn().commit()


def upsert_team(d):
    conn().execute(
        """INSERT INTO teams(pk, user_id, league_pk, platform, team_id, name, logo, owner,
                             wins, losses, ties, points_for, points_against, rank,
                             is_mine, raw, updated_at)
           VALUES(:pk,:user_id,:league_pk,:platform,:team_id,:name,:logo,:owner,
                  :wins,:losses,:ties,:points_for,:points_against,:rank,
                  :is_mine,:raw,:updated_at)
           ON CONFLICT(pk) DO UPDATE SET
             name=excluded.name, logo=excluded.logo, owner=excluded.owner,
             wins=excluded.wins, losses=excluded.losses, ties=excluded.ties,
             points_for=excluded.points_for, points_against=excluded.points_against,
             rank=excluded.rank, is_mine=excluded.is_mine,
             raw=excluded.raw, updated_at=excluded.updated_at""", d)
    conn().commit()


def upsert_players(rows):
    if not rows:
        return
    c = conn()
    c.executemany(
        """INSERT INTO players(pk, platform, player_id, name, position, nfl_team, status,
                               injury, headshot, proj_pts, actual_pts, raw, updated_at)
           VALUES(:pk,:platform,:player_id,:name,:position,:nfl_team,:status,
                  :injury,:headshot,:proj_pts,:actual_pts,:raw,:updated_at)
           ON CONFLICT(pk) DO UPDATE SET
             name=excluded.name, position=excluded.position, nfl_team=excluded.nfl_team,
             status=excluded.status, injury=excluded.injury, headshot=excluded.headshot,
             proj_pts=excluded.proj_pts, actual_pts=excluded.actual_pts,
             raw=excluded.raw, updated_at=excluded.updated_at""", rows)
    c.commit()


def replace_roster(team_pk, slots):
    c = conn()
    c.execute("DELETE FROM roster_slots WHERE team_pk=?", (team_pk,))
    if slots:
        c.executemany(
            "INSERT OR REPLACE INTO roster_slots(team_pk, player_id, slot, is_starter, ordering) "
            "VALUES(:team_pk,:player_id,:slot,:is_starter,:ordering)", slots)
    c.commit()


def clear_platform(user_id, platform):
    c = conn()
    c.execute(
        "DELETE FROM roster_slots WHERE team_pk IN "
        "(SELECT pk FROM teams WHERE user_id=? AND platform=?)", (user_id, platform))
    c.execute("DELETE FROM teams WHERE user_id=? AND platform=?", (user_id, platform))
    c.execute("DELETE FROM leagues WHERE user_id=? AND platform=?", (user_id, platform))
    c.commit()


# ---------- reads (all user-scoped) ----------

def my_teams(user_id):
    rows = conn().execute(
        """SELECT t.*, l.name AS league_name, l.logo AS league_logo, l.season,
                  l.scoring, l.team_count
           FROM teams t JOIN leagues l ON l.pk = t.league_pk
           WHERE t.is_mine = 1 AND t.user_id = ?
           ORDER BY l.platform, l.name""", (user_id,)).fetchall()
    return [dict(r) for r in rows]


def team_detail(user_id, team_pk):
    t = conn().execute(
        """SELECT t.*, l.name AS league_name, l.logo AS league_logo, l.season,
                  l.scoring, l.team_count, l.league_id, l.raw AS league_raw
           FROM teams t JOIN leagues l ON l.pk = t.league_pk
           WHERE t.pk = ? AND t.user_id = ?""", (team_pk, user_id)).fetchone()
    if not t:
        return None
    team = dict(t)
    rows = conn().execute(
        """SELECT rs.slot, rs.is_starter, rs.ordering,
                  p.player_id, p.name, p.position, p.nfl_team, p.status, p.injury,
                  p.headshot, p.proj_pts, p.actual_pts
           FROM roster_slots rs
           LEFT JOIN players p ON p.pk = ? || ':' || rs.player_id
           WHERE rs.team_pk = ?
           ORDER BY rs.is_starter DESC, rs.ordering ASC""",
        (team["platform"], team_pk)).fetchall()
    team["roster"] = [dict(r) for r in rows]
    return team


def league_teams(user_id, league_pk):
    rows = conn().execute(
        "SELECT * FROM teams WHERE league_pk=? AND user_id=? "
        "ORDER BY rank IS NULL, rank, wins DESC, points_for DESC",
        (league_pk, user_id)).fetchall()
    return [dict(r) for r in rows]


def league_rosters(user_id, league_pk):
    return [team_detail(user_id, t["pk"]) for t in league_teams(user_id, league_pk)]


def free_agents(user_id, league_pk, limit=150):
    row = conn().execute(
        "SELECT platform FROM leagues WHERE pk=? AND user_id=?", (league_pk, user_id)).fetchone()
    if not row:
        return []
    rows = conn().execute(
        """SELECT p.player_id, p.name, p.position, p.nfl_team, p.status, p.injury, p.proj_pts
           FROM players p
           WHERE p.platform = ?
             AND p.position IN ('QB','RB','WR','TE','K','DEF','D/ST')
             AND p.player_id NOT IN (
               SELECT rs.player_id FROM roster_slots rs
               JOIN teams t ON t.pk = rs.team_pk
               WHERE t.league_pk = ?)
           ORDER BY p.proj_pts DESC NULLS LAST, p.name
           LIMIT ?""", (row["platform"], league_pk, limit)).fetchall()
    return [dict(r) for r in rows]


# ---------- AI cache ----------

def cache_get(user_id, key, max_age_seconds):
    row = conn().execute(
        "SELECT payload, created_at FROM ai_cache WHERE user_id=? AND key=?",
        (user_id, key)).fetchone()
    if not row or time.time() - (row["created_at"] or 0) > max_age_seconds:
        return None
    try:
        return json.loads(row["payload"])
    except ValueError:
        return None


def cache_put(user_id, key, payload):
    c = conn()
    c.execute(
        "INSERT INTO ai_cache(user_id, key, payload, created_at) VALUES(?,?,?,?) "
        "ON CONFLICT(user_id, key) DO UPDATE SET payload=excluded.payload, "
        "created_at=excluded.created_at",
        (user_id, key, json.dumps(payload), time.time()))
    c.commit()


def cache_clear(user_id, prefix=""):
    c = conn()
    c.execute("DELETE FROM ai_cache WHERE user_id=? AND key LIKE ?", (user_id, prefix + "%"))
    c.commit()


# ---------- chat ----------

def chat_add(user_id, thread, role, content):
    c = conn()
    c.execute(
        "INSERT INTO chat_messages(user_id, thread, role, content, created_at) VALUES(?,?,?,?,?)",
        (user_id, thread, role, content, time.time()))
    c.commit()


def chat_history(user_id, thread, limit=40):
    rows = conn().execute(
        "SELECT role, content, created_at FROM chat_messages "
        "WHERE user_id=? AND thread=? ORDER BY id DESC LIMIT ?",
        (user_id, thread, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


def chat_clear(user_id, thread):
    c = conn()
    c.execute("DELETE FROM chat_messages WHERE user_id=? AND thread=?", (user_id, thread))
    c.commit()


# ---------- mock drafts ----------

MOCK_SCHEMA = """
CREATE TABLE IF NOT EXISTS mock_drafts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    name        TEXT,
    teams       INTEGER NOT NULL,
    rounds      INTEGER NOT NULL,
    league_pk   TEXT,
    team_names  TEXT,      -- JSON array, one label per team slot
    picks       TEXT,      -- JSON {pickNumber: {player_id,name,position,nfl_team}}
    created_at  REAL,
    updated_at  REAL
);
CREATE INDEX IF NOT EXISTS idx_mocks_user ON mock_drafts(user_id, updated_at DESC);
"""


def init_mocks():
    c = conn()
    c.executescript(MOCK_SCHEMA)
    c.commit()


def mock_save(user_id, name, teams, rounds, league_pk, team_names, picks, mock_id=None):
    c = conn()
    now = time.time()
    payload = (name or "Untitled mock", int(teams), int(rounds), league_pk or None,
               json.dumps(team_names or []), json.dumps(picks or {}), now)
    if mock_id:
        cur = c.execute(
            """UPDATE mock_drafts SET name=?, teams=?, rounds=?, league_pk=?,
                      team_names=?, picks=?, updated_at=?
               WHERE id=? AND user_id=?""", payload + (mock_id, user_id))
        c.commit()
        if cur.rowcount:
            return mock_id
    cur = c.execute(
        """INSERT INTO mock_drafts(name, teams, rounds, league_pk, team_names, picks,
                                   updated_at, user_id, created_at)
           VALUES(?,?,?,?,?,?,?,?,?)""", payload + (user_id, now))
    c.commit()
    return cur.lastrowid


def mock_list(user_id):
    rows = conn().execute(
        """SELECT id, name, teams, rounds, league_pk, picks, created_at, updated_at
           FROM mock_drafts WHERE user_id=? ORDER BY updated_at DESC""", (user_id,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            picks = json.loads(d.pop("picks") or "{}")
        except ValueError:
            picks = {}
        d["pick_count"] = len(picks)
        d["total_picks"] = d["teams"] * d["rounds"]
        out.append(d)
    return out


def mock_get(user_id, mock_id):
    r = conn().execute(
        "SELECT * FROM mock_drafts WHERE id=? AND user_id=?", (mock_id, user_id)).fetchone()
    if not r:
        return None
    d = dict(r)
    for k in ("team_names", "picks"):
        try:
            d[k] = json.loads(d[k] or ("[]" if k == "team_names" else "{}"))
        except ValueError:
            d[k] = [] if k == "team_names" else {}
    return d


def mock_delete(user_id, mock_id):
    c = conn()
    cur = c.execute("DELETE FROM mock_drafts WHERE id=? AND user_id=?", (mock_id, user_id))
    c.commit()
    return cur.rowcount > 0
