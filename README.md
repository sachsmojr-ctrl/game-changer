# Game Changer
### a Will Sachs Production

A personal fantasy football command center. Pulls every team you own from **Sleeper** and **ESPN**
into one place, then puts Claude Opus 5 — with live web search — on top of it for advice that is
current and, by design, decisive.

Runs entirely on your machine. Nothing is uploaded anywhere except your questions to the Anthropic API.

---

## Start it

```bash
~/fantasy-hq/run.sh
```

Then open **http://127.0.0.1:8787**.

Stop with Ctrl-C. To use a different port: `FANTASY_HQ_PORT=9000 ./run.sh`

---

## First-time setup

Open **Settings** in the sidebar and fill in what applies:

### Claude API key (required for every AI feature)
Get one at [console.anthropic.com](https://console.anthropic.com/settings/keys). Paste it into
Settings. Without it the roster pages still work; the AI tabs will tell you the key is missing.

### Sleeper
Just your **username**. Sleeper's API is public — no password, no token. Every league on the
account gets pulled in automatically.

### ESPN
ESPN has no public API, so this uses the same endpoints the website does, which means it needs
your session cookies for private leagues.

1. **League IDs** — from your league URL:
   `fantasy.espn.com/football/team?leagueId=`**`123456`** — comma-separate several.
2. **Cookies** — log in at fantasy.espn.com in Chrome → DevTools (⌥⌘I) → **Application** tab →
   Storage → Cookies → `https://fantasy.espn.com` → copy the values of **`SWID`** and **`espn_s2`**.

Both are stored only in `data/fantasy.db` on this machine, which is created with `chmod 600`.

Then hit **Sync Leagues**. First sync downloads Sleeper's ~5MB player database, so give it a
few seconds; it's cached for a day after that.

---

## What each tab does

| Tab | What it gives you |
|---|---|
| **My Teams** | Every team across both platforms as a card with its logo, record, points, and standing. Click one for the full roster. |
| **Team page** | Starters and bench with live projections, injury designations, and the league standings table. |
| **NFL Intel** | A daily briefing. Claude searches the web live for injuries, depth-chart moves, and beat-reporter news from the last 48 hours, then filters it down to players you actually roster. Cached 6 hours; "Force refresh" re-pulls. |
| **Team Advice** | Diagnoses whether your record is talent or luck, then gives a ranked fix list and this week's start/sit calls. |
| **Targets** | Waiver claims with FAAB percentages, trade buys and sells aimed at *specific managers in your league*, plus league-wide breakouts and sleepers. |
| **Trade Review** | Paste an incoming offer. You get **ACCEPT** or **DECLINE** — plus the exact counter to send if it's a decline. |
| **Ask Anything** | Chat with full roster context and live search. Remembers the conversation. |

---

## On the AI being decisive

This was the point of the build, so it's enforced in several places at once:

- The system prompt requires every answer to open with a **VERDICT:** line — one recommendation,
  no conditionals — and explicitly forbids "both are fine," "it depends on your needs," and
  "monitor the situation" as a primary recommendation.
- Uncertainty is confined to a **Confidence:** line at the end, with a percentage. That way you
  get a real signal about how sure it is *without* it refusing to pick.
- Liability hedging and "consult other sources" disclaimers are prohibited outright.
- The verdict line is styled as a banner in the UI so it's the first thing you read.

If an answer ever comes back wishy-washy, it's a prompt problem, not a settings problem — the
prompts live in `fantasy/ai.py` under `BASE_SYSTEM` and `MODE_PROMPTS` and are meant to be edited.

## On the AI being current

- Every request ships the **web search tool** (`web_search_20260209`), and the system prompt
  requires a search before answering anything injury-, usage-, or matchup-dependent — including
  when the model thinks it already knows, since a starter it remembers may have been benched,
  traded, or hurt since its training cutoff.
- Search queries stream into the UI as chips while it works, and every source it consulted is
  listed under the answer, so you can check its work.
- Your actual rosters are injected into each request, so it never asks "which players do you have?"
  and can't recommend a waiver add who is already on your team or held by a rival.

---

## Models & cost

Every AI request is a metered call against your own Anthropic key. Three charges stack:

| Component | Rate |
|---|---|
| Input tokens (system prompt + rosters + search results) | $5/M Opus 5 · $3/M Sonnet 5 |
| Output tokens — **thinking bills here too** | $25/M Opus 5 · $15/M Sonnet 5 |
| Each web search | $0.01 (`$10 per 1,000`) |

Work is split across two tiers, configurable in **Settings → Models & cost**:

| Tier | Used by | Default | Why |
|---|---|---|---|
| Fast | Ask Anything, NFL Intel | **Sonnet 5** | High volume, mostly research and summarizing |
| Deep | Team Advice, Targets, Trade Review | **Opus 5** | High stakes, complex multi-player valuation |

Sonnet is 40% cheaper per token, but only about **30% cheaper per request** — the 1¢-per-search
charge is fixed regardless of model, so it dilutes the saving.

Only Opus 5 and Sonnet 5 are offered. Haiku would be cheaper still, but it supports neither
`web_search_20260209`, adaptive thinking, nor the `effort` parameter — it would break the
live-search guarantee this app is built around.

**Actual cost is printed under every answer** — model used, token counts, search count, and a
running daily total. Those are the API's own numbers, not estimates.

Further levers, if you want to go cheaper:
- Drop `effort` from `high` to `medium` in `fantasy/ai.py` — cuts thinking tokens, the largest
  output-side cost.
- Lower `max_uses` on `WEB_SEARCH` from 10 to 3–4 — caps worst-case search spend at ~4¢.
- Switch to `web_search_20260318` with `response_inclusion: "excluded"` — drops raw search
  content from the response and cuts output tokens.

NFL Intel and Targets cache their full response for 6 hours, so re-reading is free; the cached
banner shows what the refresh would have cost. Chat and Trade Review never cache — they're
always specific to what you typed.

## Layout

```
fantasy-hq/
├── run.sh              launcher
├── server.py           HTTP server, routing, SSE streaming
├── fantasy/
│   ├── db.py           SQLite schema + queries
│   ├── sleeper.py      Sleeper client (public API)
│   ├── espn.py         ESPN client (cookie auth)
│   └── ai.py           Claude prompts, context building, streaming
├── static/             index.html, app.js, styles.css
└── data/               fantasy.db, cached player pool  (gitignore this)
```

**Dependencies:** Python 3.9+ standard library, plus `anthropic` for the AI features
(`run.sh` installs it on first run). No Node, no build step, no framework.

---

## Notes and limits

- **Projections** come from Sleeper's undocumented projections endpoint and ESPN's own numbers.
  If Sleeper changes it, projections show as `—` and everything else keeps working.
- **ESPN cookies expire** every so often. Symptom: sync reports a 401/403 for ESPN. Fix: re-copy
  `espn_s2` from DevTools.
- **ESPN league auto-discovery** is attempted when you leave the League IDs field blank, but
  ESPN's fan API is unreliable — entering IDs manually is the dependable path.
- **Costs**: every AI request is a real, metered API call. See **Models & cost** below.
- The server binds to `127.0.0.1` only — it is not reachable from your network.
