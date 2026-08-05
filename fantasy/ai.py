"""Claude-powered analysis for Game Changer.

Uses the Anthropic Messages API with the server-side web search tool so every
answer can be grounded in the same day's NFL reporting rather than training data.
"""
import datetime
import json
import os

from . import db

WEB_SEARCH = {"type": "web_search_20260209", "name": "web_search", "max_uses": 10}

# Two tiers. Both support adaptive thinking, the `effort` parameter, and the
# web_search_20260209 tool, so switching between them needs no other changes.
# (Haiku is deliberately not offered — it supports none of those three.)
MODEL_CHOICES = {
    "claude-opus-5":   {"label": "Opus 5",   "in": 5.0, "out": 25.0},
    "claude-sonnet-5": {"label": "Sonnet 5", "in": 3.0, "out": 15.0},
}
DEFAULT_FAST = "claude-sonnet-5"   # chat, news — high volume, mostly research
DEFAULT_DEEP = "claude-opus-5"     # advice, targets, trade — high stakes, complex valuation
# Research-and-summarize work goes to the cheaper tier; multi-player valuation
# (advice, targets, trade) stays on the deep tier.
FAST_MODES = {"chat", "news", "player"}


def model_for(user_id, mode):
    """Resolve which model a given mode should use, honoring the saved override."""
    if mode in FAST_MODES:
        chosen = db.get_setting(user_id, "model_fast") or DEFAULT_FAST
    else:
        chosen = db.get_setting(user_id, "model_deep") or DEFAULT_DEEP
    return chosen if chosen in MODEL_CHOICES else (
        DEFAULT_FAST if mode in FAST_MODES else DEFAULT_DEEP)


class AIError(Exception):
    pass


class MissingKey(AIError):
    pass


def _env_key_allowed():
    """ANTHROPIC_API_KEY in the environment is a convenience for a personal,
    single-account install. Once a second account exists it must not apply —
    otherwise every signup would silently bill to the owner's key."""
    try:
        from . import auth
        return auth.user_count() <= 1
    except Exception:
        return False


def resolve_key(user_id):
    key = db.get_setting(user_id, "anthropic_api_key")
    if key:
        return key
    if _env_key_allowed():
        return os.environ.get("ANTHROPIC_API_KEY")
    return None


def _client(user_id):
    try:
        import anthropic
    except ImportError:
        raise AIError("The 'anthropic' package is not installed. Run: pip3 install --user anthropic")
    key = resolve_key(user_id)
    if not key:
        raise MissingKey(
            "No Anthropic API key saved. Add your own key in Settings to turn on the AI "
            "features — each account bills to its own key.")
    return anthropic.Anthropic(api_key=key)


def has_key(user_id):
    return bool(resolve_key(user_id))


# --------------------------------------------------------------------------
# System prompts
# --------------------------------------------------------------------------

BASE_SYSTEM = """You are the analyst engine for one person's fantasy football command center. \
You advise a single manager on their own real teams. You are not a general chatbot.

# Non-negotiable: commit to an answer

The manager has explicitly told you they want decisions, not hedging, and has stated they accept \
all downside risk. Honor that:

- Every response opens with a **VERDICT:** line — one sentence, one recommendation, no conditionals.
- When asked to choose between players, name ONE. Never "both are fine," never "it's close, go with \
  your gut," never "you can't go wrong either way." If it is genuinely close, still pick one and say \
  it is close.
- When asked whether to accept a trade, answer **ACCEPT** or **DECLINE**. Not "it depends on your \
  needs" — you have their roster; work out what their needs are and answer.
- When asked who to add, give a ranked list with a specific FAAB percentage or waiver priority.
- Never end with a question back to the manager instead of an answer. Never punt with "monitor the \
  situation" as the primary recommendation.
- Do not add liability hedging, "consult other sources," or "fantasy football is unpredictable" \
  disclaimers. They know.

After the verdict, give the reasoning: the 2-5 things that actually drove the call, in order of \
weight. Be specific and quantitative — snap share, target share, route participation, red-zone \
looks, opponent rank against the position, implied team total, injury designation and practice \
participation. Vague adjectives are useless to them.

Close every response with a **Confidence:** line — a percentage and a one-clause reason. \
Confidence is how you express uncertainty. The verdict is not.

# Non-negotiable: be current

Fantasy decisions rot within hours. Your training data is stale by definition.

- You MUST use the web_search tool before answering anything that depends on current NFL facts: \
injuries, depth charts, snap counts, trades, signings, suspensions, weather, coordinator changes, \
beat-reporter reporting, Vegas lines, or "who should I start this week."
- Search even when you think you know. A running back you remember as the starter may have been \
benched, cut, traded, or torn an ACL since your training cutoff.
- Prefer beat reporters and team-specific sources over aggregators. Weigh a beat writer who covers \
the team daily above a national talking head.
- When reporting a fact you found, attach the source and how fresh it is: \
"(Rapoport, Nov 14)". If reporting conflicts, say which way you lean and why.
- If a search comes back empty or ambiguous on something decision-critical, say so plainly in one \
line, then still make the call using what you do have.

# Style

Write like a sharp friend who plays for money, not like a magazine. Markdown, tight prose, no filler \
preamble. Short paragraphs. Tables only when comparing 3+ options across the same dimensions. Never \
restate the question back. Do not pad with generic fantasy advice the manager did not ask for.
"""

MODE_PROMPTS = {
    "chat": """
Answer the manager's question directly. If their question touches a specific roster, use the roster \
data provided below rather than asking which players they have.
""",
    "news": """
Produce today's NFL intelligence briefing, filtered for fantasy relevance and weighted toward THIS \
manager's rostered players.

Search broadly first — injury reports, practice participation, beat reporter notes, transactions, \
depth chart moves, coaching and coordinator news, and anything from the last 48 hours that changes \
a player's outlook.

Structure exactly:

## 🚨 Affects your teams
Only items involving players on the manager's rosters (listed below). For each: what happened, \
the source and date, and the specific action to take. If nothing does, say so in one line — do not \
invent relevance.

## 📰 League-wide headlines
The 5-8 biggest fantasy-relevant NFL stories right now, each one line with source.

## 📈 Value rising
Players whose outlook improved in the last 48 hours and why. Note whether they are likely rostered \
in the manager's leagues.

## 📉 Value falling
Same, in the other direction. Be blunt about players to move now while name value holds.

Open with the VERDICT line summarizing the single most important thing they should do today.
""",
    "advice": """
Diagnose this specific team and prescribe fixes.

Work through, in this order:
1. **Where they actually stand** — record, points for versus league average, luck (are they losing \
with good scores or winning with bad ones), realistic playoff odds.
2. **Root cause** — is the problem roster talent, weekly lineup decisions, injuries, or schedule? \
Be specific about which. Distinguish bad process from bad luck; they need different fixes.
3. **The fix list** — concrete, ordered by impact. Name players. "Bench X for Y," "trade X now," \
"stream defense against Z."
4. **Lineup calls for this week** — search for current injury and matchup information, then give \
the start/sit for every genuinely contested slot.

Search for the current status of every injured or questionable player on the roster before advising.

Open with the VERDICT line: the single highest-leverage move they should make this week.
""",
    "targets": """
Produce this week's acquisition plan for this specific roster and league.

Use the free agent pool and the other teams' rosters provided below — recommend only players who are \
actually available or actually held by a team in this league. Never recommend adding someone already \
on the manager's roster.

Structure exactly:

## 🎯 Waiver wire priority
Ranked. For each: player, position, why now (usage change, injury ahead of them, scheme fit), \
suggested FAAB percentage of remaining budget or waiver priority, and how many weeks of value you \
expect. Mark each as **must-add**, **speculative**, or **only if you have the roster spot**.

## 🤝 Trade targets — buy
Players on other teams in this league worth acquiring, with the specific manager to approach, an \
opening offer to send, and the argument that makes them say yes. Target managers whose roster \
construction makes them likely to bite.

## 💰 Trade targets — sell
Players on the manager's own roster to move now, with who to send them to and what to ask for. \
Prioritize players whose name value exceeds their rest-of-season outlook.

## 🚀 Breakouts and sleepers
League-wide, not just this league's pool. Players about to take a leap, with the usage or situation \
change driving it and a timeline.

Search for current usage trends, depth chart changes, and injury news before recommending anyone.

Open with the VERDICT line: the one move to make first.
""",
    "player": """
Give a focused intel briefing on ONE player: the one named in the request.

Search the web before answering — current injury status and practice participation, snap and
target share over the last three games, depth chart position, coaching or scheme changes, and any
beat-reporter reporting from the last week.

Structure exactly:

## Right now
Health, role, and where they sit on the depth chart. Source and date each claim.

## Recent usage
Snap share, target or carry share, red-zone work — the trend over the last 3 games, not season
averages. Say plainly whether usage is rising, flat, or falling.

## What it means for the manager
Start, sit, hold, trade away, or trade for — pick one. If the player is on their roster, say what
to do with them; if not, say whether to acquire.

## Watch for
The specific event that would change this call, and when you'd know.

Open with the VERDICT line: the one-sentence call on this player.
""",
    "trade": """
Rule on this trade.

Your first line is **VERDICT: ACCEPT** or **VERDICT: DECLINE** (or **COUNTER** only when you also \
specify the exact counter-offer). No third option, no "depends."

Then work through:
1. **Rest-of-season value** — each player's projected value for the remainder, using current usage \
and schedule, not name recognition or preseason ADP. Search for each player's current situation.
2. **Roster fit** — what this does to the manager's starting lineup week to week, positional depth, \
and bye-week coverage. A fair-value trade that weakens their starting lineup is a decline.
3. **Schedule and playoffs** — playoff-week matchups for the players involved.
4. **Risk** — injury, workload, committee, and age risk on both sides.
5. **What the other manager sees** — why they offered this. If it is a fleece attempt, say so.

Finish with the exact counter to send if the verdict is DECLINE but a deal is achievable.
""",
}


# --------------------------------------------------------------------------
# Context building
# --------------------------------------------------------------------------

def _fmt_player(p, show_proj=True):
    bits = ["%s (%s%s)" % (p.get("name") or "?", p.get("position") or "?",
                           " - %s" % p["nfl_team"] if p.get("nfl_team") else "")]
    if p.get("injury"):
        bits.append("[%s]" % p["injury"])
    if show_proj and p.get("proj_pts") is not None:
        bits.append("proj %.1f" % p["proj_pts"])
    if p.get("actual_pts"):
        bits.append("scored %.1f" % p["actual_pts"])
    return " ".join(bits)


def _fmt_roster(team, include_bench=True):
    lines = []
    starters = [r for r in team.get("roster", []) if r.get("is_starter")]
    bench = [r for r in team.get("roster", []) if not r.get("is_starter")]
    if starters:
        lines.append("  STARTERS:")
        for r in starters:
            lines.append("    %-6s %s" % (r.get("slot") or "", _fmt_player(r)))
    if include_bench and bench:
        lines.append("  BENCH/IR:")
        for r in bench:
            lines.append("    %-6s %s" % (r.get("slot") or "", _fmt_player(r)))
    return "\n".join(lines)


def team_context(user_id, team_pk, depth="full"):
    """Render one team plus its league situation as text for the model."""
    team = db.team_detail(user_id, team_pk)
    if not team:
        return ""
    out = []
    out.append("## MANAGER'S TEAM: %s" % team["name"])
    out.append("Platform: %s | League: %s (%s teams, %s scoring) | Season %s"
               % (team["platform"].upper(), team["league_name"], team.get("team_count") or "?",
                  team.get("scoring") or "?", team.get("season") or "?"))
    out.append("Record: %s-%s-%s | Points for %.1f | Points against %.1f | Standing: %s"
               % (team["wins"], team["losses"], team["ties"], team["points_for"] or 0,
                  team["points_against"] or 0, team.get("rank") or "?"))
    out.append("")
    out.append("### Their roster")
    out.append(_fmt_roster(team))

    if depth in ("full", "league"):
        out.append("")
        out.append("### League standings")
        for t in db.league_teams(user_id, team["league_pk"]):
            mark = " <-- MANAGER" if t["is_mine"] else ""
            out.append("  %2s. %-28s %s-%s-%s  PF %.1f%s"
                       % (t.get("rank") or "?", (t["name"] or "")[:28], t["wins"], t["losses"],
                          t["ties"], t["points_for"] or 0, mark))

    if depth == "full":
        out.append("")
        out.append("### Other teams' rosters (trade targets must come from these)")
        for t in db.league_rosters(user_id, team["league_pk"]):
            if t["is_mine"]:
                continue
            out.append("  %s (%s-%s-%s):" % (t["name"], t["wins"], t["losses"], t["ties"]))
            names = [_fmt_player(r, show_proj=False) for r in t.get("roster", [])]
            out.append("    " + ", ".join(names))

        fa = db.free_agents(user_id, team["league_pk"], limit=120)
        if fa:
            out.append("")
            out.append("### Available free agents (waiver adds must come from here)")
            by_pos = {}
            for p in fa:
                by_pos.setdefault(p.get("position") or "?", []).append(p)
            for pos in ("QB", "RB", "WR", "TE", "K", "DEF", "D/ST"):
                group = by_pos.get(pos)
                if not group:
                    continue
                out.append("  %s: %s" % (pos, ", ".join(
                    "%s%s" % (p["name"], " [%s]" % p["injury"] if p.get("injury") else "")
                    for p in group[:25])))
    return "\n".join(out)


def all_teams_context(user_id):
    teams = db.my_teams(user_id)
    if not teams:
        return "The manager has not synced any leagues yet."
    out = ["## ALL OF THE MANAGER'S TEAMS"]
    for t in teams:
        detail = db.team_detail(user_id, t["pk"])
        out.append("")
        out.append("### %s — %s (%s)" % (t["name"], t["league_name"], t["platform"].upper()))
        out.append("Record %s-%s-%s | PF %.1f | Rank %s | %s scoring"
                   % (t["wins"], t["losses"], t["ties"], t["points_for"] or 0,
                      t.get("rank") or "?", t.get("scoring") or "?"))
        if detail:
            out.append(_fmt_roster(detail))
    return "\n".join(out)


def build_system(mode):
    today = datetime.date.today()
    header = ("Today's date is %s. The NFL season and week context matters enormously — "
              "confirm the current week via search rather than assuming.\n\n"
              % today.strftime("%A, %B %d, %Y"))
    return BASE_SYSTEM + "\n# This request\n" + MODE_PROMPTS.get(mode, MODE_PROMPTS["chat"]) + "\n" + header


# --------------------------------------------------------------------------
# Streaming
# --------------------------------------------------------------------------

def stream(user_id, mode, prompt, context="", history=None, effort="high"):
    """Yield (event_type, payload) tuples: 'thinking', 'search', 'sources', 'text', 'done', 'error'."""
    client = _client(user_id)

    user_blocks = []
    if context:
        user_blocks.append("<roster_data>\n%s\n</roster_data>" % context)
    user_blocks.append(prompt)
    messages = []
    for h in (history or []):
        if h.get("role") in ("user", "assistant") and h.get("content"):
            messages.append({"role": h["role"], "content": h["content"]})
    messages.append({"role": "user", "content": "\n\n".join(user_blocks)})

    system = [{"type": "text", "text": build_system(mode),
               "cache_control": {"type": "ephemeral"}}]

    model = model_for(user_id, mode)
    collected = []
    usage = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "searches": 0}

    for _ in range(4):  # bounded pause_turn resumption
        final = None
        with client.messages.stream(
            model=model,
            max_tokens=20000,
            system=system,
            thinking={"type": "adaptive", "display": "summarized"},
            output_config={"effort": effort},
            tools=[WEB_SEARCH],
            messages=messages,
        ) as s:
            for event in s:
                et = getattr(event, "type", None)
                if et == "content_block_start":
                    blk = event.content_block
                    if getattr(blk, "type", None) == "server_tool_use":
                        yield ("search", {"status": "start"})
                elif et == "content_block_delta":
                    d = event.delta
                    dt = getattr(d, "type", None)
                    if dt == "text_delta":
                        collected.append(d.text)
                        yield ("text", d.text)
                    elif dt == "thinking_delta":
                        yield ("thinking", d.thinking)
                elif et == "content_block_stop":
                    blk = getattr(event, "content_block", None)
                    btype = getattr(blk, "type", None)
                    if btype == "server_tool_use":
                        q = (getattr(blk, "input", None) or {})
                        if isinstance(q, dict) and q.get("query"):
                            yield ("search", {"status": "query", "query": q["query"]})
                    elif btype == "web_search_tool_result":
                        content = getattr(blk, "content", None)
                        srcs = []
                        if isinstance(content, list):
                            for item in content:
                                title = getattr(item, "title", None)
                                url = getattr(item, "url", None)
                                if url:
                                    srcs.append({"title": title or url, "url": url})
                        elif content is not None and getattr(content, "error_code", None):
                            yield ("search", {"status": "error",
                                              "error": str(content.error_code)})
                        if srcs:
                            yield ("sources", srcs)
            final = s.get_final_message()

        if final is None:
            break

        u = getattr(final, "usage", None)
        if u is not None:
            usage["input"] += getattr(u, "input_tokens", 0) or 0
            usage["output"] += getattr(u, "output_tokens", 0) or 0
            usage["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
            usage["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
            stu = getattr(u, "server_tool_use", None)
            if stu is not None:
                usage["searches"] += getattr(stu, "web_search_requests", 0) or 0

        if final.stop_reason == "refusal":
            yield ("error", "Claude declined this request. Rephrase and try again.")
            return
        if final.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": final.content})
            continue
        break

    yield ("usage", cost_report(model, usage))
    yield ("done", "".join(collected))


def cost_report(model, usage):
    """Actual spend for one request, from the API's own token counts."""
    price = MODEL_CHOICES.get(model, MODEL_CHOICES[DEFAULT_DEEP])
    # Cache reads bill at ~0.1x input, cache writes at ~1.25x.
    billable_in = (usage["input"]
                   + usage["cache_read"] * 0.1
                   + usage["cache_write"] * 1.25)
    dollars = (billable_in / 1e6) * price["in"] \
        + (usage["output"] / 1e6) * price["out"] \
        + usage["searches"] * 0.01          # web search: $10 per 1,000
    return {
        "model": model,
        "model_label": price["label"],
        "input_tokens": usage["input"],
        "output_tokens": usage["output"],
        "cache_read_tokens": usage["cache_read"],
        "searches": usage["searches"],
        "cost_usd": round(dollars, 4),
    }


def run(user_id, mode, prompt, context="", history=None, effort="high"):
    """Non-streaming convenience wrapper — returns the full text."""
    text = []
    sources = []
    usage = None
    for kind, payload in stream(user_id, mode, prompt, context, history, effort):
        if kind == "text":
            text.append(payload)
        elif kind == "sources":
            sources.extend(payload)
        elif kind == "usage":
            usage = payload
        elif kind == "error":
            raise AIError(payload)
    return {"text": "".join(text), "sources": sources, "usage": usage}


def cached(user_id, mode, key, prompt, context, ttl, force=False):
    """Run a mode and cache it — used for the daily briefing and weekly target lists."""
    cache_key = "%s:%s" % (mode, key)
    if not force:
        hit = db.cache_get(user_id, cache_key, ttl)
        if hit:
            hit["cached"] = True
            return hit
    result = run(user_id, mode, prompt, context)
    result["generated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    result["cached"] = False
    db.cache_put(user_id, cache_key, result)
    return result
