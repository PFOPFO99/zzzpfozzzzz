"""
PFO WEBSITE

Runs inside the Discord bot on Railway and reads the bot's own
database, so every page is always up to date: log a result, move a
ranking or crown a champion and the website shows it straight away.
Nobody ever has to edit the website.

Pages
  /             Home: next event + countdown, champions, latest results,
                pound for pound, title history
  /rankings     Every division (tabs), with movement since the last
                rankings update
  /fighters     Every fighter, searchable
  /fighter/ID   A fighter's profile (record, how they win, fight
                history, title reigns, fight stats)
  /results      Every event's results, laid out like /recap
  /titles       Title history for every division
  /event/NAME   One event: the card in order, results, awards, odds
                vs result, fantasy
  /live         The card that's on now (or next): results appear as
                they're logged, the page refreshes itself
  /compare      Head to head: pick two fighters and compare them
  /sportsbook   Live odds for every open card (same as the Discord
                sportsbook post), betting leaderboards, big wins, upsets
  /fantasy      Fantasy PFO: standings with everyone's team, the price
                list, best performers, price movers, most picked

Railway Variables (all optional):
  DISCORD_INVITE   your Discord invite link, e.g. https://discord.gg/abc123
                   (the "Join Discord" buttons are hidden until it's set)
  TWITCH_URL       your Twitch channel (shows a "Watch live" button)
  WEBSITE          set to off to turn the website off
  PORT             Railway sets this itself, leave it alone

In Railway: open the bot's service → Settings → Networking →
Generate Domain. That's the website's address.
"""

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import time
import traceback
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

try:
    from aiohttp import web
except ImportError:  # only when testing without discord.py installed
    web = None


DISCORD_INVITE = os.getenv("DISCORD_INVITE", "").strip()
SITE_URL = os.getenv("SITE_URL", "").strip().rstrip("/")             # e.g. https://prestigefightingorg.com
DISCORD_CLIENT_ID = os.getenv("DISCORD_CLIENT_ID", "").strip()       # for "Log in with Discord"
DISCORD_CLIENT_SECRET = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
LOGIN_ON = bool(SITE_URL and DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET)
TWITCH_URL = os.getenv("TWITCH_URL", "").strip()
WEBSITE_ON = os.getenv("WEBSITE", "on").strip().lower() not in ("off", "no", "false", "0")
SITE_VERSION = "44"
_THEME_BANNERS = {}
COMMENTARY_ROLE = os.getenv("COMMENTARY_ROLE", "[COMMENTARY]").strip()    # who can open /commentary (plus Helper+)             # theme -> (made at, gif bytes); the bot only uses a themed banner once it's here            # bump if the styles change and browsers keep the old ones
CACHE_SECONDS = 60            # each page is rebuilt at most once a minute
MAX_BUILDS_AT_ONCE = 2        # pages built at the same time (keeps the bot responsive)
RESULTS_PER_PAGE = 6          # events per page on /results


def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


# ============================================================
# Talking to the bot
# ============================================================

class Ctx:
    """The bot's functions plus the server the site is about."""

    def __init__(self, g, guild):
        self.g = g
        self.guild = guild
        self.gid = guild.id

    MEMO = ("title_lineage", "all_title_outcomes", "get_fighter_stats", "recent_events",
            "get_division_rankings", "get_user_rankings", "fight_stat_totals")

    def __getattr__(self, name):
        try:
            fn = self.g[name]
        except KeyError:
            raise AttributeError(name)
        if name in self.MEMO and callable(fn):
            memo = self.__dict__.setdefault("_memo", {})
            def remembered(*args):
                key = (name, args)
                if key not in memo:
                    memo[key] = fn(*args)
                return memo[key]
            self.__dict__[name] = remembered
            return remembered
        return fn

    def q(self, sql, params=()):
        return self.g["discipline_query"](sql, params)


def pick_guild(bot, g):
    wanted = g.get("GUILD_ID")
    guilds = list(getattr(bot, "guilds", []))

    if wanted and str(wanted).isdigit():
        for guild in guilds:
            if guild.id == int(wanted):
                return guild

    return guilds[0] if guilds else None


def row_get(row, key, default=None):
    try:
        value = row[key]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


# ------------------------------------------------------------
# Fighters
# ------------------------------------------------------------

TAG_IN_NAME = re.compile(r"\s*\[[^\[\]]*\]")


def clean_name(ctx, name):
    """'Oliveira [C] / Pico (4-0-0)' -> 'Oliveira / Pico'."""
    name = ctx.name_without_record(name or "")
    name = TAG_IN_NAME.sub("", name)
    return " ".join(name.split()) or "Fighter"


def fighter_name(ctx, user_id, saved=None):
    return clean_name(ctx, _fighter_name(ctx, user_id, saved))


def _fighter_name(ctx, user_id, saved=None):
    member = ctx.guild.get_member(user_id) if user_id else None

    if member:
        return ctx.name_without_record(member.display_name)

    if saved and saved != "Unknown Fighter":
        return ctx.name_without_record(saved)

    if user_id:
        cached = ctx.g.get("DEPARTED_NAME_CACHE", {}).get(user_id)
        if cached:
            return cached
        rows = ctx.q("""
            SELECT winner_name AS name FROM fights WHERE guild_id = ? AND winner_id = ? AND winner_name != 'Unknown Fighter'
            UNION ALL
            SELECT loser_name AS name FROM fights WHERE guild_id = ? AND loser_id = ? AND loser_name != 'Unknown Fighter'
        """, (ctx.gid, user_id, ctx.gid, user_id))
        if rows:
            return ctx.name_without_record(rows[-1]["name"])

    return "Former fighter"


def avatar_url(ctx, user_id, size=256):
    member = ctx.guild.get_member(user_id) if user_id else None
    avatar = getattr(member, "display_avatar", None)

    if not avatar:
        return None

    try:
        return str(avatar.replace(size=size, static_format="png").url)
    except Exception:
        return str(getattr(avatar, "url", "")) or None


def initials(name):
    parts = [part for part in re.split(r"\s+", name or "") if part[:1].isalnum()]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def split_name(name):
    """'Joshua Van' -> ('JOSHUA', 'VAN'); 'Oliveira / Pico' -> ('OLIVEIRA', '/ PICO')."""
    if "/" in (name or ""):
        left, right = name.split("/", 1)
        if left.strip() and right.strip():
            return left.strip().upper(), "/ " + right.strip().upper()
    parts = (name or "").upper().split()
    if len(parts) < 2:
        return (name or "").upper(), ""
    return " ".join(parts[:-1]), parts[-1]


def fighter_url(user_id):
    return f"/fighter/{user_id}" if user_id else None


def stats_for(ctx, user_id, cache=None):
    if cache is not None and user_id in cache:
        return cache[user_id]
    try:
        stats = ctx.get_fighter_stats(ctx.gid, user_id)
    except Exception:
        stats = None
    if cache is not None:
        cache[user_id] = stats
    return stats


def rank_in(ctx, user_id, weight):
    if not weight or not user_id:
        return None
    row = ctx.get_user_ranking_in_division(ctx.gid, user_id, weight)
    return row["rank"] if row else None


def rank_label(rank):
    if rank is None:
        return None
    return "Champion" if rank == 0 else f"#{rank}"


def champ_tag_for(ctx, user_id):
    """DOUBLE CHAMP / TRIPLE CHAMP, or None."""
    belts = sum(1 for r in ctx.get_user_rankings(ctx.gid, user_id) if r["rank"] == 0 and r["weight"] != ctx.P4P_WEIGHT)
    return {2: "DOUBLE CHAMP", 3: "TRIPLE CHAMP"}.get(belts, f"{belts}x CHAMP" if belts > 3 else None)


def all_fighter_ids(ctx):
    ids = set()

    for row in ctx.q("SELECT winner_id AS id FROM fights WHERE guild_id = ? AND winner_id IS NOT NULL "
                     "UNION SELECT loser_id FROM fights WHERE guild_id = ? AND loser_id IS NOT NULL",
                     (ctx.gid, ctx.gid)):
        ids.add(row["id"])

    for row in ctx.q("SELECT discord_user_id AS id FROM starting_records WHERE guild_id = ?", (ctx.gid,)):
        ids.add(row["id"])

    for row in ctx.q("SELECT DISTINCT discord_user_id AS id FROM rankings WHERE guild_id = ?", (ctx.gid,)):
        ids.add(row["id"])

    return ids


def main_division(ctx, user_id):
    for row in ctx.get_user_rankings(ctx.gid, user_id):
        if row["weight"] != ctx.P4P_WEIGHT:
            return row["weight"]

    rows = ctx.q("""
        SELECT division, COUNT(*) AS n FROM fights
        WHERE guild_id = ? AND (winner_id = ? OR loser_id = ?) AND division IS NOT NULL
        GROUP BY division ORDER BY n DESC LIMIT 1
    """, (ctx.gid, user_id, user_id))

    return rows[0]["division"] if rows else None


# ------------------------------------------------------------
# Dates
# ------------------------------------------------------------

def uk_time(unix):
    moment = datetime.fromtimestamp(int(unix), timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return moment.astimezone(ZoneInfo("Europe/London"))
    except Exception:
        return moment


def event_when(unix):
    moment = uk_time(unix)
    return f"{moment:%a} {moment.day} {moment:%b} · {moment:%H:%M} UK"


def when_html(unix, upper=False):
    """A time that the visitor's browser turns into their own time zone (UK time stays as the fallback)."""
    text = event_when(unix)
    iso = datetime.fromtimestamp(int(unix), timezone.utc).isoformat()
    return (f'<time datetime="{iso}" data-utc="{int(unix)}"{" data-up=1" if upper else ""}>'
            f'{esc(text.upper() if upper else text)}</time>')


def nice_day(text):
    try:
        day = datetime.fromisoformat((text or "")[:10]).date()
        return f"{day.day} {day:%b %Y}"
    except Exception:
        return ""


def short_day(text):
    try:
        day = datetime.fromisoformat((text or "")[:10]).date()
        return f"{day.day} {day:%b}"
    except Exception:
        return ""


def fight_day(fight):
    return row_get(fight, "fight_date") or (row_get(fight, "created_at", "") or "")[:10]


def method_short(ctx, fight):
    """'KO/TKO · R2', 'SUB · R4', 'DECISION', 'DRAW'."""
    method = fight["method"]
    labels = {"KO/TKO": "KO/TKO", "SUB": "SUB", "DEC": "DECISION", "DQ": "DQ", "DRAW": "DRAW", "NC": "NO CONTEST"}
    text = labels.get(method, method)
    rnd = row_get(fight, "round")
    if rnd and method not in ("DEC", "DRAW", "NC"):
        text += f" · R{rnd}"
    return text


def method_plain(ctx, fight):
    """The same, without shouting: 'Decision', 'Draw', 'No contest'."""
    text = method_short(ctx, fight)
    return {"DECISION": "Decision", "DRAW": "Draw", "NO CONTEST": "No contest"}.get(text, text)


def method_class(method):
    return {"KO/TKO": "m-ko", "SUB": "m-sub", "DQ": "m-ko"}.get(method, "m-dec")


# ============================================================
# Page shell
# ============================================================

NAV = [
    ("home", "/", "Home"),
    ("rankings", "/rankings", "Rankings"),
    ("fighters", "/fighters", "Fighters"),
    ("results", "/results", "Results"),
    ("Play", [
        ("sportsbook", "/sportsbook", "Sportsbook", "Live odds, bet and cash out"),
        ("fantasy", "/fantasy", "Fantasy", "Your team, leagues and prices"),
        ("shop", "/shop", "Shop", "Spend your PFO Coins"),
    ]),
    ("League", [
        ("live", "/live", "Live", "Follow the card as it happens"),
        ("social", "/social", "Social", "Posts from PFO members"),
        ("teams", "/teams", "Teams", "Fighter teams and team records"),
        ("cards", "/cards", "Cards", "Every fighter's trading card"),
        ("how", "/how-pfo-works", "How PFO works", "New here? Start with this"),
        ("staffpage", "/staff", "Staff", "Who runs PFO and how to reach them"),
    ]),
    ("Stats", [
        ("week", "/week", "The week", "Weekly recap and past weeks"),
        ("records", "/records", "Records", "All-time records and milestones"),
        ("awards", "/awards", "Awards", "FOTN, POTN and KOTN"),
        ("leaderboards", "/leaderboards", "Leaderboards", "Top 10 in every category"),
        ("titles", "/titles", "Titles", "Every champion, every division"),
        ("halloffame", "/hall-of-fame", "Hall of Fame", "PFO legends"),
        ("compare", "/compare", "Head to head", "Compare any two fighters"),
    ]),
]


def nav_html(active, live=False):
    """Main links, the dropdowns, and the phone menu (same links). While a card is on, Live gets its own link."""
    out = []
    if live:
        out.append('<a class="nlink" href="/live"' + (' aria-current="page"' if active == "live" else '')
                   + '><span class="nlive" aria-hidden="true"></span>Live now</a>')
    for item in NAV:
        if isinstance(item[1], list):
            label, children = item
            current = any(key == active for key, *_ in children)
            links = "".join(
                f'<a href="{href}"' + (' aria-current="page"' if key == active else '') +
                f'><span class="nd-t">{esc(text)}</span><span class="nd-s">{esc(sub)}</span></a>'
                for key, href, text, sub in children
            )
            out.append(
                f'<details class="ndrop{" is-current" if current else ""}"><summary>{esc(label)}'
                f'<svg aria-hidden="true" width="10" height="6" viewBox="0 0 10 6"><path d="M1 1l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.6"/></svg>'
                f'</summary><div class="ndrop-menu">{links}</div></details>'
            )
        else:
            key, href, label = item
            out.append(f'<a class="nlink" href="{href}"' + (' aria-current="page"' if key == active else '') + f'>{esc(label)}</a>')
    return "".join(out)


def card_is_live(ctx):
    try:
        notice = live_notice(ctx)
        if not notice:
            return False
        logged, total = ctx.notice_fights(ctx.gid, notice)
        raw = str(row_get(notice, "event_date" if notice["kind"] == "live_card" else "deadline", ""))
        started = bool(logged) or (raw.isdigit() and int(raw) <= time.time())
        return started and len(logged) < total
    except Exception:
        return False




def logo_html(ctx, size_class="logo"):
    url = ctx.asset_url(ctx.LOGO_FILE)
    if url:
        return f'<img class="{size_class}" src="{esc(url)}" alt="">'
    return f'<span class="{size_class} logo-text" aria-hidden="true">PFO</span>'


def discord_button(label="Join Discord", extra=""):
    if not DISCORD_INVITE:
        return ""
    return (f'<a class="btn btn-ghost {extra}" href="{esc(DISCORD_INVITE)}" target="_blank" rel="noopener">'
            f'{esc(label)}</a>')


def preview_tags(image, logo):
    if image and SITE_URL:
        return (f'<meta property="og:image" content="{esc(SITE_URL + image)}"><meta property="og:image:width" content="1200">'
                '<meta property="og:image:height" content="630"><meta name="twitter:card" content="summary_large_image">')
    return f'<meta property="og:image" content="{esc(logo)}">' if logo else ""


SEARCH_BUTTON = ('<button type="button" class="sbtn" data-search aria-label="Search PFO"><svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" '
                 'fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg><span>Search</span></button>')


def page(ctx, title, active, body, description=None, solid_nav=True, image=None):
    """image: path of this page's own link preview picture (see the /og/ pictures). Without one it's the logo."""
    full_title = "PFO · Prestige Fighting Organisation" if active == "home" else f"{title} · PFO"
    description = description or "Rankings, fighters, results and champions of the Prestige Fighting Organisation, a UFC 6 league on Discord."
    logo = ctx.asset_url(ctx.LOGO_FILE)

    links = nav_html(active, card_is_live(ctx))

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(full_title)}</title>
<meta name="description" content="{esc(description)}">
<meta name="theme-color" content="#C9A24A">
<meta property="og:site_name" content="Prestige Fighting Organisation">
<meta property="og:title" content="{esc(title if active != 'home' else 'Prestige Fighting Organisation')}">
<meta property="og:description" content="{esc(description)}">
{preview_tags(image, logo)}{f'<link rel="icon" href="{esc(logo)}">' if logo else ''}
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@500;600;700;800&family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="apple-touch-icon" href="/icon-192.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="PFO">
<link rel="stylesheet" href="/assets/site.css?v={SITE_VERSION}">
<script src="/assets/site.js?v={SITE_VERSION}" defer></script>
</head>
<body class="pg-{active or 'other'}{'' if active == 'rankings' else ' mat'}{'' if solid_nav else ' over-hero'}">
<a class="skip" href="#main">Skip to content</a>
<header class="nav">
  <nav class="wrap nav-in" aria-label="Main">
    <a class="brand" href="/" aria-label="PFO home">{logo_html(ctx, 'logo-sm')}<span>PFO</span></a>
    <div class="nav-links" id="navlinks">{links}</div>
    {SEARCH_BUTTON}
    {discord_button(extra="nav-cta")}
    <div class="nav-user" id="nav-user" data-login="{1 if LOGIN_ON else 0}"></div>
    <button class="nav-burger" type="button" aria-label="Menu" aria-expanded="false" aria-controls="navlinks"><span></span><span></span><span></span></button>
  </nav>
</header>
{twitch_bar(ctx)}
<main id="main">
{body}
</main>
<footer class="foot">
  <div class="wrap foot-in">
    <span class="foot-brand">{logo_html(ctx, 'logo-xs')}© {datetime.now(timezone.utc).year} Prestige Fighting Organisation</span>
    <span class="foot-links"><a href="/app">Get the app</a><button type="button" class="tzbtn" id="tzbtn" hidden>Times: your time</button></span>
    <span class="live"><span class="dot" aria-hidden="true"></span>Live data from the PFO Discord</span>
  </div>
</footer>
</body>
</html>"""


def page_hero(eyebrow, title, mark, extra=""):
    return f"""
<section class="phero">
  <div class="phero-mark s-mark" aria-hidden="true">{esc(mark)}</div>
  <div class="wrap phero-in">
    <span class="eyebrow l-up"><span class="dot" aria-hidden="true"></span>{esc(eyebrow)}</span>
    <h1 class="d phero-title l-title">{esc(title)}</h1>
    {extra}
  </div>
</section>"""


def champion_ids(ctx):
    """Everyone holding a belt right now (looked up once per page)."""
    found = ctx.__dict__.get("_champion_ids")
    if found is None:
        try:
            found = {row["discord_user_id"] for row in ctx.q("SELECT discord_user_id FROM rankings WHERE guild_id = ? AND rank = 0 AND weight != ?",
                                                             (ctx.gid, ctx.P4P_WEIGHT))}
        except Exception:
            found = set()
        ctx.__dict__["_champion_ids"] = found
    return found


def avatar_html(ctx, user_id, name, cls="av"):
    url = avatar_url(ctx, user_id)
    if user_id in champion_ids(ctx):
        cls += " gd"
    if url:
        return f'<span class="{cls}"><img src="{esc(url)}" alt="" loading="lazy"></span>'
    return f'<span class="{cls}" aria-hidden="true">{esc(initials(name))}</span>'


def name_link(ctx, user_id, name, cls=""):
    url = fighter_url(user_id)
    if url:
        return f'<a class="{cls}" href="{url}">{esc(name)}</a>'
    return f'<span class="{cls}">{esc(name)}</span>'


def stagger(i, n=4):
    return ["rv", "rv2", "rv3", "rv4"][i % n]


# ============================================================
# Data for the home page
# ============================================================

def next_event(ctx):
    """{'name', 'when' (unix or None), 'bouts': [(a, b, weight)]} or None."""

    now = time.time()

    def card_for(event_name):
        key = ctx.event_key(event_name or "")
        for card in ctx.q("SELECT * FROM fight_cards WHERE guild_id = ? ORDER BY id DESC LIMIT 15", (ctx.gid,)):
            if ctx.event_key(card["event"]) == key:
                return [(b["fighter_a"], b["fighter_b"], row_get(b, "weight")) for b in ctx.get_fight_card_bouts(card["id"])]
        return None

    # 0) The newest card DMed with /dmlivecard or /dmfightnight that's still to come.
    #    These are typed Main Event first, with Main Card / Prelims / Early Prelims.
    layout_fn = getattr(ctx, "notice_layout", None)

    if layout_fn:
        for notice in ctx.q("SELECT * FROM card_notices WHERE guild_id = ? ORDER BY id DESC LIMIT 3", (ctx.gid,)):
            kind = row_get(notice, "kind")
            raw = str(row_get(notice, "event_date" if kind == "live_card" else "deadline", ""))
            if not raw.isdigit():
                continue
            when = int(raw)
            if kind == "live_card" and when < now - 4 * 3600:
                continue
            if kind != "live_card" and when < now - 12 * 3600:
                continue
            if when > now + 120 * 86400:
                continue          # a date typed without a year just after it passed gets saved as next year's
            name = row_get(notice, "event") or ("Live Card" if kind == "live_card" else "Fight Night")
            layout = layout_fn(notice)
            gone = card_cancelled(ctx, notice)
            layout = [x for x in layout if frozenset((x[0], x[1])) not in gone]
            if not layout:
                continue
            if row_get(notice, "event") and len(ctx.event_fights(ctx.gid, name)) >= len(layout):
                continue          # every fight's been logged: the event is over
            return {
                "name": name,
                "when": when,
                "kind": kind,
                "main_first": True,
                "bouts": [(a, b, ctx.auto_weight(ctx.gid, a, b)) for a, b, _ in layout],
                "spots": [spot for _, _, spot in layout],
            }

    # 1) A Live Card that's been DMed with a date that hasn't passed.
    for notice in ctx.q("SELECT * FROM card_notices WHERE guild_id = ? AND kind = 'live_card' ORDER BY id DESC LIMIT 3",
                        (ctx.gid,)):
        when = str(row_get(notice, "event_date", ""))
        if not when.isdigit() or int(when) < now - 4 * 3600 or int(when) > now + 120 * 86400:
            continue

        name = row_get(notice, "event") or "Live Card"
        bouts = card_for(name)

        if not bouts:
            fighters = ctx.get_card_fighters(notice["id"])
            seen, bouts = set(), []
            for row in fighters:
                if row["user_id"] in seen:
                    continue
                seen.add(row["user_id"])
                if row["opponent_id"]:
                    seen.add(row["opponent_id"])
                    bouts.append((row["user_id"], row["opponent_id"], None))
            bouts = [(a, b, ctx.auto_weight(ctx.gid, a, b)) for a, b, _ in bouts]

        gone = card_cancelled(ctx, notice)
        bouts = [x for x in bouts if frozenset((x[0], x[1])) not in gone]
        return {"name": name, "when": int(when), "bouts": bouts}

    # 2) The last saved card, if none of its fights have been logged yet.
    #    Private ones (saved, but the DMs haven't gone out yet) are passed over.
    cards = [card for card in ctx.q("SELECT * FROM fight_cards WHERE guild_id = ? ORDER BY id DESC LIMIT 5", (ctx.gid,))
             if ctx.fight_card_public(card)][:1]

    if cards:
        card = cards[0]
        try:
            age = now - datetime.fromisoformat(card["created_at"]).timestamp()
        except Exception:
            age = 0
        if age < 21 * 86400 and not ctx.event_fights(ctx.gid, card["event"]):
            when = None
            key = ctx.event_key(card["event"])
            for market in ctx.q("SELECT event, closes_at FROM bet_markets WHERE guild_id = ? ORDER BY id DESC LIMIT 10", (ctx.gid,)):
                if ctx.event_key(market["event"]) == key:
                    when = market["closes_at"]
                    break
            if when is None:
                for poll in ctx.q("SELECT event, deadline FROM vote_polls WHERE guild_id = ? ORDER BY id DESC LIMIT 10", (ctx.gid,)):
                    if ctx.event_key(poll["event"]) == key:
                        when = poll["deadline"]
                        break
            bouts = [(b["fighter_a"], b["fighter_b"], row_get(b, "weight")) for b in ctx.get_fight_card_bouts(card["id"])]
            gone = ctx.cancelled_pairs(ctx.gid, card["event"]) if getattr(ctx, "cancelled_pairs", None) else set()
            bouts = [x for x in bouts if frozenset((x[0], x[1])) not in gone]
            if bouts:
                found = {"name": card["event"], "when": when if when and when > now - 4 * 3600 else None, "bouts": bouts}
                # Cards with sections are saved Main Event first.
                sizes = ctx.saved_card_sizes(card)
                if sizes:
                    everyone = ctx.get_fight_card_bouts(card["id"])
                    spots = ctx.bout_spots(len(everyone), *sizes)
                    found["main_first"] = True
                    found["spots"] = [spot for b, spot in zip(everyone, spots) if frozenset((b["fighter_a"], b["fighter_b"])) not in gone]
                return found

    return None


def open_signups(ctx):
    found = []
    for signup_type in ("live_card", "fight_night"):
        session = ctx.get_active_session(ctx.gid, signup_type)
        if session:
            found.append((ctx.SIGNUP_INFO[signup_type]["title"], row_get(session, "closes_at")))
    return found


def champions(ctx, cache):
    rows = []
    for weight in ctx.DIVISION_NAMES:
        champ = next((r for r in ctx.get_division_rankings(ctx.gid, weight) if r["rank"] == 0), None)
        if not champ:
            continue
        user_id = champ["discord_user_id"]
        reigns = ctx.title_lineage(ctx.gid, weight)[0]
        reign = reigns[-1] if reigns and reigns[-1]["user_id"] == user_id else None
        rows.append({
            "weight": weight,
            "user_id": user_id,
            "name": fighter_name(ctx, user_id),
            "stats": stats_for(ctx, user_id, cache),
            "reign": reign,
        })
    return rows


def defences_text(reign):
    if not reign:
        return "Champion"
    if not reign["defences"]:
        return "New champion"
    return f"{reign['defences']} defence{'s' if reign['defences'] != 1 else ''}"


def latest_event_results(ctx):
    events = ctx.recent_events(ctx.gid)
    if events:
        name = events[0]
        fights = ctx.event_fights(ctx.gid, name)
        layout, title, _ = ctx.load_recap_layout(ctx.gid, name, fights)
        grouped = ctx.ordered_sections(layout)
        by_id = {f["id"]: f for f in fights}
        ordered = [by_id[fid] for section in ctx.RECAP_SECTIONS for fid in grouped.get(section, [])]
        when = fight_day(fights[-1]) if fights else ""
        return (title or name), when, ordered[:15]

    fights = ctx.q("SELECT * FROM fights WHERE guild_id = ? ORDER BY COALESCE(fight_date, substr(created_at,1,10)) DESC, id DESC LIMIT 6",
                   (ctx.gid,))
    return "Latest", fight_day(fights[0]) if fights else "", list(fights)


def title_moments(ctx, limit=4):
    """Recent title changes and defences across every division."""
    moments = []
    for weight in ctx.DIVISION_NAMES:
        reigns, outcomes = ctx.title_lineage(ctx.gid, weight)
        if not outcomes:
            continue
        for fight in ctx.q("SELECT * FROM fights WHERE guild_id = ? AND title_fight = 1 AND division = ?", (ctx.gid, weight)):
            outcome = outcomes.get(fight["id"])
            if outcome in ("new", "first", "defence"):
                moments.append((fight_day(fight), fight["id"], weight, outcome, fight))
    moments.sort(key=lambda m: (m[0], m[1]), reverse=True)
    return moments[:limit]


def moment_text(ctx, outcome, fight):
    loser = fighter_name(ctx, fight["loser_id"], fight["loser_name"])
    how = ctx.fight_method_text(fight)
    if outcome == "defence":
        return f"Defended against {loser} · {how}"
    if outcome == "first":
        return f"Won the first title vs {loser} · {how}"
    return f"Took the belt from {loser} · {how}"


# ============================================================
# HOME
# ============================================================

def render_home(ctx):
    cache = {}
    event = next_event(ctx)
    signups = open_signups(ctx)
    champs = champions(ctx, cache)
    results_title, results_day, results = latest_event_results(ctx)

    # ---------- hero chip ----------
    chip = ""
    if event:
        chip_text = esc(event["name"].upper()) + (f" · {when_html(event['when'], True)}" if event["when"] else "")
        chip = f'<a href="#event" class="chip l-chip btn"><span class="dot dot-red" aria-hidden="true"></span>{chip_text}</a>'
    elif signups:
        title, closes = signups[0]
        extra = f" · CLOSES {when_html(closes, True)}" if closes else ""
        target = esc(DISCORD_INVITE) if DISCORD_INVITE else "#join"
        chip = f'<a href="{target}" class="chip l-chip btn"><span class="dot" aria-hidden="true"></span>{esc(title.upper())} OPEN{extra}</a>'

    belt = pick = ""
    if champs:
        main = (event["bouts"][0] if event.get("main_first") else event["bouts"][-1]) if event and event["bouts"] else None
        shown = next((c["weight"] for c in champs if main and c["weight"] == main[2]), champs[0]["weight"])
        belt = '<canvas class="beltc" id="belt" role="img" aria-label="The PFO championship belt"></canvas>'
        pick = '<div class="bpick" role="group" aria-label="Whose belt">' + "".join(
            f'<button type="button" data-n="{esc(c["name"])}" data-d="{esc(c["weight"])}" aria-pressed="{str(c["weight"] == shown).lower()}">{esc(c["weight"])}</button>'
            for c in champs) + '</div>'
    if event:
        chip = '<div class="hero-cta"><a class="btn btn-gold" href="#event">See the next card</a>' + chip.replace("l-chip ", "") + '</div>'

    hero = f"""
<section class="hero{'' if champs else ' nobelt'}" aria-label="Prestige Fighting Organisation">
  <div class="hero-grid" aria-hidden="true"></div>
  <div class="hero-glow s-glow" aria-hidden="true"></div>
  <div class="hero-mark s-mark-par" aria-hidden="true">PFO</div>
  {belt}
  <div class="hero-in">
    {pick}
    <div class="s-hero"><div class="hero-logo l-logo">{logo_html(ctx, 'logo-hero')}</div></div>
    <h1 class="hero-name s-name">
      <span class="d hero-big l-name">PRESTIGE</span>
      <span class="hero-sub l-sub">FIGHTING ORGANISATION</span>
    </h1>
    <div class="hero-rule l-rule" aria-hidden="true"></div>
    {chip}
    <a href="#numbers" class="cue l-cue" aria-label="Scroll down">SCROLL<span aria-hidden="true" class="cue-line"><span class="cue-bar"></span></span></a>
  </div>
</section>"""

    # ---------- ticker: latest card's results, then pound for pound ----------
    parts = []

    def head(text, cls=""):
        return f'<span class="tick tick-head {cls}"><span class="tick-chip">{esc(text)}</span></span>'

    if event:
        parts.append(f'<span class="tick"><span class="tick-tag">NEXT</span>{esc(event["name"])}'
                     + (f'<span class="tick-dim">{when_html(event["when"])}</span>' if event["when"] else "")
                     + '</span>')

    if results:
        parts.append(head(f"{results_title} results"))
        for fight in results:
            w = fighter_name(ctx, fight["winner_id"], fight["winner_name"])
            l = fighter_name(ctx, fight["loser_id"], fight["loser_name"])
            joiner = "vs" if fight["method"] in ("DRAW", "NC") else "def."
            belt = (f'<span class="tick-belt">{"INTERIM" if row_get(fight, "interim") else "TITLE"}</span>'
                    if fight["title_fight"] else "")
            parts.append(
                f'<span class="tick">{belt}<b>{esc(w)}</b><span class="tick-dim">{joiner}</span>{esc(l)}'
                f'<span class="tick-m {method_class(fight["method"])}">{esc(method_short(ctx, fight))}</span></span>'
            )

    p4p = ctx.get_division_rankings(ctx.gid, ctx.P4P_WEIGHT)[:10]
    if p4p:
        parts.append(head("Pound for pound", "tick-head-alt"))
        for row in p4p:
            uid = row["discord_user_id"]
            stats = stats_for(ctx, uid, cache)
            parts.append(
                f'<span class="tick"><span class="tick-rank{" gold" if row["rank"] == 1 else ""}">#{row["rank"]}</span>'
                f'<b>{esc(fighter_name(ctx, uid))}</b>'
                + (f'<span class="tick-dim">{esc(ctx.stats_record(stats))}</span>' if stats else "")
                + '</span>'
            )

    for title, closes in signups:
        parts.append(f'<span class="tick"><span class="tick-tag">SIGN-UPS OPEN</span>{esc(title)}</span>')

    ticker = ""
    if parts:
        spans = "".join(parts)
        seconds = max(30, len(parts) * 4)   # same speed however long the card is
        ticker = (f'<div class="ticker" aria-label="Latest results and pound for pound rankings">'
                  f'<span class="tick-live"><span class="dot dot-red" aria-hidden="true"></span>LIVE</span>'
                  f'<div class="tick-win"><div class="track" style="animation-duration:{seconds}s">{spans}'
                  f'<span aria-hidden="true" class="track-copy">{spans}</span></div></div></div>')

    # ---------- numbers ----------
    total = ctx.q("SELECT COUNT(*) AS n FROM fights WHERE guild_id = ?", (ctx.gid,))[0]["n"]
    finishes = ctx.q("SELECT COUNT(*) AS n FROM fights WHERE guild_id = ? AND method IN ('KO/TKO','SUB')", (ctx.gid,))[0]["n"]
    roster = sum(1 for uid in all_fighter_ids(ctx) if ctx.guild.get_member(uid))
    events = len(ctx.recent_events(ctx.gid))
    numbers = [(total, "FIGHTS LOGGED"), (finishes, "FINISHES"), (roster, "FIGHTERS"), (events, "EVENTS")]
    numbers_html = "".join(
        f'<div class="num {stagger(i)}"><span class="d num-v" data-count="{v}">{v:,}</span><span class="num-l">{l}</span></div>'
        for i, (v, l) in enumerate(numbers)
    )

    # ---------- next event ----------
    event_html = ""
    if event and event["bouts"]:
        # Main Event first, with each fight's label and card section.
        if event.get("main_first"):
            ordered = []
            for (fa, fb, fw), spot in zip(event["bouts"], event["spots"]):
                label = (spot["slot"] or "").upper().replace("CO-MAIN EVENT", "CO-MAIN") or f"FIGHT {spot['number']}"
                ordered.append((fa, fb, fw, label, ctx.CARD_SECTION_NAMES[spot["section"]].upper()))
        else:
            total = len(event["bouts"])
            ordered = [
                (fa, fb, fw, "MAIN EVENT" if n == 1 else "CO-MAIN" if n == 2 else f"FIGHT {total - n + 1}", None)
                for n, (fa, fb, fw) in enumerate(reversed(event["bouts"]), start=1)
            ]
        a, b, weight = ordered[0][:3]
        title_fight = rank_in(ctx, a, weight) == 0 or rank_in(ctx, b, weight) == 0

        def corner(uid, side):
            name = fighter_name(ctx, uid)
            first, last = split_name(name)
            rank = rank_in(ctx, uid, weight)
            tag = (f'<span class="plate{" g" if rank == 0 else ""}">{esc(rank_label(rank))}</span>' if rank is not None
                   else '<span class="plate">Unranked</span>')
            return (f'<a class="tp {side}" href="{fighter_url(uid)}"><span class="ph">{avatar_html(ctx, uid, name)}</span>{tag}'
                    f'<span class="d tp-n">{esc(first)}<br>{esc(last)}</span></a>')

        def tape_rows():
            sa, sb = stats_for(ctx, a, cache) or {}, stats_for(ctx, b, cache) or {}

            def run(stats):
                text = stats.get("streak") or ""
                return (int(text[1:]) if text[:1] == "W" else -int(text[1:])) if text[1:].isdigit() else 0
            items = [
                ("Record", ctx.stats_record(sa) if sa else "0-0-0", ctx.stats_record(sb) if sb else "0-0-0",
                 sa.get("wins", 0) - sa.get("losses", 0), sb.get("wins", 0) - sb.get("losses", 0)),
                ("Streak", sa.get("streak") or "–", sb.get("streak") or "–", run(sa), run(sb)),
                ("Finishes", *(f"{x['finish_rate']}%" if x.get("finish_rate") is not None else "–" for x in (sa, sb)),
                 sa.get("finish_rate") or 0, sb.get("finish_rate") or 0),
            ]
            return "".join(f'<div class="tr"><b class="{"hi" if x > y else ""}">{esc(va)}</b><span>{label}</span><b class="{"hi" if y > x else ""}">{esc(vb)}</b></div>'
                           for label, va, vb, x, y in items)

        countdown = ""
        if event["when"] and event["when"] > time.time():
            countdown = f"""
        <div class="countdown" role="timer" aria-label="Time until {esc(event['name'])}" data-countdown="{event['when']}">
          <div><b class="d" data-unit="d">--</b><span>DAYS</span></div>
          <div><b class="d" data-unit="h">--</b><span>HRS</span></div>
          <div><b class="d" data-unit="m">--</b><span>MIN</span></div>
          <div><b class="d" data-unit="s">--</b><span>SEC</span></div>
        </div>"""

        if event.get("kind") == "fight_night" and event["when"]:
            when_line = f"FIGHT NIGHT · FIGHTS DUE BY {when_html(event['when'], True)}"
        else:
            when_line = f"NEXT EVENT · {when_html(event['when'], True)}" if event["when"] else "NEXT EVENT"
        detail = " · ".join(part for part in [
            f"{weight} championship" if title_fight and weight else (weight or ""),
            "main event",
        ] if part)

        card_rows = ""
        current_section = None
        for number, (fa, fb, fw, label, section) in enumerate(ordered, start=1):
            if section and section != current_section:
                current_section = section
                card_rows += f'<li class="card-sec rv">{esc(section)}</li>'
            ra = rank_label(rank_in(ctx, fa, fw))
            rb = rank_label(rank_in(ctx, fb, fw))
            def bout_side(uid, rank, cls):
                name = fighter_name(ctx, uid)
                text = f'<span>{esc(name)}{f"<small>{esc(rank)}</small>" if rank else ""}</span>'
                pic = avatar_html(ctx, uid, name)
                return f'<a class="f {cls}" href="{fighter_url(uid)}">{text + pic if cls == "l" else pic + text}</a>'
            card_rows += f"""
          <li class="bout slab {stagger(number)}{' main' if label == 'MAIN EVENT' else ''}"><span class="s">{esc(label.capitalize())}</span>{bout_side(fa, ra, 'l')}<span class="v">vs</span>{bout_side(fb, rb, 'r')}<span class="w">{esc(fw or '')}</span></li>"""

        buttons = '<a class="btn btn-gold" href="#card">FULL FIGHT CARD</a>'
        if TWITCH_URL:
            buttons += (f'<a class="btn btn-ghost" href="{esc(TWITCH_URL)}" target="_blank" rel="noopener">'
                        '<svg aria-hidden="true" width="14" height="14" viewBox="0 0 24 24" fill="currentColor"><polygon points="6 4 20 12 6 20"/></svg>WATCH LIVE</a>')

        event_html = f"""
    <section id="event" class="block" aria-labelledby="ev-title">
      <div class="drift" aria-hidden="true">MAIN EVENT</div>
      <div class="head rv">
        <div class="head-t">
          <span class="eyebrow">{when_line}</span>
          <h2 id="ev-title" class="d h-xl">{esc(event['name'].upper())}</h2>
        </div>
        {countdown}
      </div>
      <div class="tape slab rv">{corner(a, 'a')}<div class="tp-m"><span class="vsm" aria-hidden="true">VS</span>{tape_rows()}</div>{corner(b, 'b')}</div>
      <div class="ev-foot rv2">
        <p class="muted">{esc(detail.capitalize())}</p>
        <div class="btns">{buttons}</div>
      </div>
      <div id="card" class="card-list">
        <h3 class="eyebrow rv">FULL CARD · {len(event['bouts'])} FIGHT{'S' if len(event['bouts']) != 1 else ''}</h3>
        <ol class="list">{card_rows}</ol>
      </div>
    </section>"""
    elif signups:
        lines = "".join(
            f'<li class="row so-row rv2"><span class="d so-name">{esc(title)}</span>'
            f'<span class="muted">{("Closes " + when_html(closes)) if closes else "Open now"}</span></li>'
            for title, closes in signups
        )
        event_html = f"""
    <section id="event" class="block" aria-labelledby="ev-title">
      <div class="head rv"><div class="head-t">
        <span class="eyebrow"><span class="dot" aria-hidden="true"></span>SIGN-UPS OPEN</span>
        <h2 id="ev-title" class="d h-xl">GET ON THE CARD</h2>
      </div></div>
      <ul class="list">{lines}</ul>
      <div class="btns rv3">{discord_button('Sign up in the Discord', 'btn-gold-solid')}</div>
    </section>"""

    # ---------- spotlight (bought in the /shop) ----------
    spotlight_html = ""
    spot_fn = getattr(ctx, "active_spotlights", None)
    seen_spots = []
    for row in (spot_fn(ctx.gid) if spot_fn else []):
        if row["user_id"] in seen_spots:
            continue
        seen_spots.append(row["user_id"])
    if seen_spots:
        cards = ""
        for i, uid in enumerate(seen_spots[:3]):
            name = fighter_name(ctx, uid)
            stats = stats_for(ctx, uid, cache)
            cos = ctx.get_cosmetics(ctx.gid, uid) if getattr(ctx, "get_cosmetics", None) else {}
            sub = " · ".join(x for x in (f"“{cos['nickname']}”" if cos.get("nickname") else "", cos.get("badge") or "") if x)
            cards += f"""
        <a href="{fighter_url(uid)}" class="spot {stagger(i)}">
          {avatar_html(ctx, uid, name, 'av av-xl')}
          <span class="spot-meta"><span class="eyebrow">SPOTLIGHT</span><span class="d spot-name">{esc(name)}</span>{f'<span class="muted">{esc(sub)}</span>' if sub else ''}</span>
          <span class="d spot-rec">{esc(ctx.stats_record(stats) if stats else '')}</span>
        </a>"""
        spotlight_html = f"""
    <section class="block" aria-label="Spotlight">
      <div style="display:flex;flex-direction:column;gap:18px">{cards}</div>
    </section>"""

    # ---------- champions ----------
    champ_cards = ""
    for i, champ in enumerate(champs):
        record = ctx.stats_record(champ["stats"]) if champ["stats"] else ""
        champ_cards += f"""
        <a href="{fighter_url(champ['user_id'])}" class="champ {stagger(i)}">
          <span class="champ-div">{esc(champ['weight'].upper())}</span>
          <span class="champ-who">{avatar_html(ctx, champ['user_id'], champ['name'], 'av av-gold')}<span class="d champ-name">{esc(champ['name'])}</span></span>
          <span class="champ-foot"><span>{esc(record)}</span><span>{esc(defences_text(champ['reign']))}</span></span>
        </a>"""

    if not champ_cards:
        champ_cards = '<p class="empty">No champions crowned yet. Titles are won in the Discord.</p>'

    champs_html = f"""
    <section class="block bt" aria-labelledby="ch-title">
      <div class="drift" aria-hidden="true">CHAMPIONS</div>
      <div class="head rv">
        <div class="head-t"><span class="eyebrow">CURRENT TITLEHOLDERS</span><h2 id="ch-title" class="d h-l">CHAMPIONS</h2></div>
        <a class="more" href="/rankings">ALL RANKINGS →</a>
      </div>
      <div class="champ-grid">{champ_cards}</div>
    </section>"""

    # ---------- results + P4P ----------
    result_rows = "".join(result_row(ctx, fight, i) for i, fight in enumerate(results)) or '<p class="empty">No results logged yet.</p>'
    eyebrow = results_title.upper() + (f" · {short_day(results_day).upper()}" if results_day else "")

    p4p_rows = ""
    for i, row in enumerate(ctx.get_division_rankings(ctx.gid, ctx.P4P_WEIGHT)[:5]):
        uid = row["discord_user_id"]
        stats = stats_for(ctx, uid, cache)
        p4p_rows += f"""
          <li class="row p4p-row {stagger(i)}">
            <span class="d p4p-rank{' gold' if i == 0 else ''}">{row['rank']}</span>
            {avatar_html(ctx, uid, fighter_name(ctx, uid), 'av av-sm')}
            {name_link(ctx, uid, fighter_name(ctx, uid), 'd p4p-name')}
            <span class="muted tab">{esc(ctx.stats_record(stats) if stats else '')}</span>
          </li>"""
    p4p_rows = p4p_rows or '<li class="empty">Pound for pound rankings coming soon.</li>'

    results_html = f"""
    <section class="block bt split" aria-label="Results and pound for pound">
      <div class="drift drift-rev" aria-hidden="true">RESULTS</div>
      <div class="split-main">
        <div class="head-t rv"><span class="eyebrow">{esc(eyebrow)}</span><h2 class="d h-m">LATEST RESULTS</h2></div>
        <div class="list">{result_rows}</div>
        <a class="more rv" href="/results">ALL RESULTS →</a>
      </div>
      <div class="split-side">
        <div class="head-t rv"><span class="eyebrow">BEST IN PFO</span><h2 class="d h-m">POUND FOR POUND</h2></div>
        <ol class="list">{p4p_rows}</ol>
      </div>
    </section>"""

    # ---------- title history ----------
    moments = title_moments(ctx, 4)
    titles_html = ""
    if moments:
        items = ""
        for i, (day, _, weight, outcome, fight) in enumerate(moments):
            tag = {"defence": "DEFENCE", "first": "FIRST CHAMPION", "new": "NEW CHAMPION"}[outcome]
            items += f"""
            <li class="tl-item {stagger(i)}">
              <span class="tl-dot" aria-hidden="true"></span>
              <span class="tl-when">{esc(short_day(day).upper())} · {esc(weight.upper())} · {tag}</span>
              {name_link(ctx, fight['winner_id'], fighter_name(ctx, fight['winner_id'], fight['winner_name']), 'd tl-name')}
              <span class="muted tl-how">{esc(moment_text(ctx, outcome, fight))}</span>
            </li>"""
        titles_html = f"""
    <section class="block bt" aria-labelledby="th-title">
      <div class="drift" aria-hidden="true">LEGACY</div>
      <div class="head rv">
        <div class="head-t"><span class="eyebrow">THE BELT CHANGES HANDS</span><h2 id="th-title" class="d h-l">TITLE HISTORY</h2></div>
        <a class="more" href="/titles">EVERY CHAMPION →</a>
      </div>
      <div class="timeline"><div class="tl-line draw" aria-hidden="true"></div><ol class="tl">{items}</ol></div>
    </section>"""

    join = ""
    if DISCORD_INVITE:
        join = f"""
<section id="join" class="join" aria-label="Join PFO">
  <div class="wrap join-in">
    <h2 class="d join-big big">JOIN <span class="gold">PFO</span></h2>
    <p class="muted join-p rv2">Sign-ups, fight cards, results and betting all happen in the Discord.</p>
    <a class="btn btn-gold btn-lg rv3" href="{esc(DISCORD_INVITE)}" target="_blank" rel="noopener">JOIN THE DISCORD</a>
  </div>
</section>"""

    body = f"""{hero}
{ticker}
<div id="homepanel"></div>
<div class="wrap">
  <section id="numbers" class="nums" aria-label="PFO in numbers">{numbers_html}</section>
  {event_html}
  {home_replay(ctx)}
  {spotlight_html}
  {champs_html}
  {results_html}
  {titles_html}
  {IDEA_BOX}
</div>
{join}"""

    return page(ctx, "Home", "home", body, card_line(ctx, event) and f"Next: {event['name']}. {card_line(ctx, event)}" if event else None,
                solid_nav=False, image=og_path(ctx, "next", "card"))


def weight_name(ctx, user_id, weight, name):
    """Members with two fighters ("Strickland / Topuria") show the one for that weight."""
    if not user_id or not weight or "/" not in (name or ""):
        return name
    try:
        return ctx.name_for_weight(ctx.gid, user_id, weight, name) or name
    except Exception:
        return name


def result_row(ctx, fight, i=0, show_weight=True):
    w = weight_name(ctx, fight["winner_id"], fight["division"], fighter_name(ctx, fight["winner_id"], fight["winner_name"]))
    l = weight_name(ctx, fight["loser_id"], fight["division"], fighter_name(ctx, fight["loser_id"], fight["loser_name"]))
    joiner = "vs" if fight["method"] in ("DRAW", "NC") else "beat"
    if fight["title_fight"] and row_get(fight, "interim"):
        belt = '<span class="belt tbelt" title="Interim title fight">INTERIM</span>'
    else:
        belt = '<span class="belt tbelt" title="Title fight">TITLE</span>' if fight["title_fight"] else ""
    weight = f'<span class="res-w">{esc(fight["division"] or "")}</span>' if show_weight else ""
    award_fn = getattr(ctx, "awards_for_fight", None)
    awards = ""
    if award_fn:
        kinds = []
        for row in award_fn(ctx.gid, fight["id"]):
            if row["award"] not in kinds:
                kinds.append(row["award"])
        titles = {"fotn": "Fight of the Night", "potn": "Performance of the Night", "kotn": "Knockout of the Night"}
        awards = "".join(f'<span class="award award-{k}" title="{titles[k]}">{k.upper()}</span>' for k in kinds)
    return f"""
          <div class="row res {stagger(i)}" data-fight="{fight['id']}">
            {avatar_html(ctx, fight['winner_id'], w)}
            <span class="d res-who">{name_link(ctx, fight['winner_id'], w)}<span class="lo">{joiner} {name_link(ctx, fight['loser_id'], l, 'loser')}</span></span>
            {belt}{awards}
            <span class="how plate">{esc(method_plain(ctx, fight))}</span>
            {weight}
          </div>"""


# ============================================================
# RANKINGS
# ============================================================

def render_rankings(ctx, selected=None):
    cache = {}
    weights = [ctx.P4P_WEIGHT] + [w for w in ctx.WEIGHTS if w != ctx.P4P_WEIGHT]
    names = {ctx.P4P_WEIGHT: "Pound for Pound"}

    # Default tab: the division asked for, else the first one with anyone ranked.
    by_weight = {w: ctx.get_division_rankings(ctx.gid, w) for w in weights}
    if selected not in by_weight:
        filled = [w for w in weights if w != ctx.P4P_WEIGHT and by_weight[w]]
        if by_weight[ctx.P4P_WEIGHT]:
            selected = ctx.P4P_WEIGHT          # open on pound for pound
        else:
            selected = max(filled, key=lambda w: len(by_weight[w])) if filled else weights[0]

    settings = ctx.update_settings(ctx.gid)
    snapshot = ctx.saved_rankings(ctx.gid) if row_get(settings, "snapshot_at") else {}
    since = row_get(settings, "snapshot_at")

    tabs = ""
    panels = ""

    for weight in weights:
        rows = by_weight[weight]
        is_sel = weight == selected
        slug = quote(weight)
        label = "Pound for Pound" if weight == ctx.P4P_WEIGHT else weight
        tabs += (f'<a role="tab" class="tab" href="?d={slug}" data-tab="{esc(weight)}" '
                 f'aria-selected="{"true" if is_sel else "false"}">{esc(label.upper())}</a>')

        before = snapshot.get(weight, {}) if snapshot else None

        def move(uid, rank, row):
            if before is not None and since:
                old = before.get(uid)
                if old is None:
                    return '<span class="mv mv-new">NEW</span>'
                if old == 0 and rank != 0:
                    return f'<span class="mv mv-down">▼ {rank}</span>'
                diff = (old or 0) - rank
                if diff > 0:
                    return f'<span class="mv mv-up" aria-label="up {diff}">▲ {diff}</span>'
                if diff < 0:
                    return f'<span class="mv mv-down" aria-label="down {-diff}">▼ {-diff}</span>'
                return '<span class="mv mv-none" aria-label="no change">—</span>'
            m = row_get(row, "movement", 0)
            if m > 0:
                return '<span class="mv mv-up" aria-label="moved up">▲</span>'
            if m < 0:
                return '<span class="mv mv-down" aria-label="moved down">▼</span>'
            return '<span class="mv mv-none" aria-label="no change">—</span>'

        champ = next((r for r in rows if r["rank"] == 0), None)
        champ_html = ""

        if weight != ctx.P4P_WEIGHT:
            if champ:
                uid = champ["discord_user_id"]
                name = fighter_name(ctx, uid)
                first, last = split_name(name)
                stats = stats_for(ctx, uid, cache)
                reigns = ctx.title_lineage(ctx.gid, weight)[0]
                reign = reigns[-1] if reigns and reigns[-1]["user_id"] == uid else None
                days = ctx.reign_days(reign) if reign else None
                champ_html = f"""
      <a href="{fighter_url(uid)}" class="feature rv" data-rank-uid="{uid}" data-rank-w="{esc(weight)}" data-rank="0">
        <span class="eyebrow">{esc(weight.upper())} CHAMPION{(" · " + champ_tag_for(ctx, uid)) if champ_tag_for(ctx, uid) else ""}</span>
        {avatar_html(ctx, uid, name, 'av av-xl')}
        <span class="d feature-name">{esc(first)}<br>{esc(last)}</span>
        <span class="feature-stats">
          <span><strong class="d">{esc(ctx.stats_record(stats) if stats else '–')}</strong>RECORD</span>
          <span><strong class="d">{reign['defences'] if reign else '–'}</strong>DEFENCES</span>
          {f'<span><strong class="d">{days}</strong>DAYS</span>' if days is not None else ''}
        </span>
      </a>"""
            else:
                champ_html = f"""
      <div class="feature feature-vacant rv">
        <span class="eyebrow">{esc(weight.upper())} CHAMPION</span>
        <span class="av av-xl" aria-hidden="true">?</span>
        <span class="d feature-name">VACANT</span>
        <span class="muted">The belt is up for grabs.</span>
      </div>"""

        list_rows = ""
        for i, row in enumerate(r for r in rows if r["rank"] >= 1):
            uid = row["discord_user_id"]
            name = fighter_name(ctx, uid)
            stats = stats_for(ctx, uid, cache)
            list_rows += f"""
          <li class="row rank-row {stagger(i, 3)}" data-rank-uid="{uid}" data-rank-w="{esc(weight)}" data-rank="{row['rank']}">
            <span class="d rank-n{' gold' if row['rank'] == 1 else ''}">{row['rank']}</span>
            {avatar_html(ctx, uid, name, 'av av-sm')}
            {name_link(ctx, uid, name, 'd rank-name')}
            <span class="muted tab">{esc(ctx.stats_record(stats) if stats else '')}</span>
            {move(uid, row['rank'], row)}
          </li>"""

        if not list_rows:
            list_rows = '<li class="empty">Nobody ranked here yet.</li>'

        # Interim champion, BMF and WMF (set with /belt in Discord).
        belts_html = ""
        unranked_html = ""

        if weight != ctx.P4P_WEIGHT:
            belt_fn = getattr(ctx, "get_division_belts", None)
            belts = belt_fn(ctx.gid, weight) if belt_fn else {}
            labels = [("interim", "INTERIM CHAMPION"), ("bmf", "BMF · BADDEST MOTHERF*CKER"), ("wmf", "WMF · WORST MOTHERF*CKER")]

            for i, (key, label) in enumerate(labels):
                if key not in belts:
                    continue
                uid = belts[key]
                name = fighter_name(ctx, uid)
                stats = stats_for(ctx, uid, cache)
                belts_html += f"""
        <a href="{fighter_url(uid)}" class="belt belt-{key} {stagger(i, 3)}">
          {avatar_html(ctx, uid, name, 'av av-sm')}
          <span class="belt-text"><span class="belt-label">{esc(label)}</span><span class="d belt-name">{esc(name)}</span></span>
          <span class="muted">{esc(ctx.stats_record(stats) if stats else '')}</span>
        </a>"""

            # Fighters with the division's role who aren't on the board.
            unranked_fn = getattr(ctx, "unranked_in_division", None)
            unranked = unranked_fn(ctx.guild, weight) if unranked_fn else []
            unranked_rows = ""

            for i, uid in enumerate(unranked):
                name = fighter_name(ctx, uid)
                stats = stats_for(ctx, uid, cache)
                unranked_rows += f"""
          <li class="row rank-row {stagger(i, 3)}" data-rank-uid="{uid}" data-rank-w="{esc(weight)}" data-rank="">
            <span class="d rank-n" aria-hidden="true">–</span>
            {avatar_html(ctx, uid, name, 'av av-sm')}
            {name_link(ctx, uid, name, 'd rank-name')}
            <span class="muted tab">{esc(ctx.stats_record(stats) if stats else '')}</span>
          </li>"""

            if unranked_rows:
                unranked_html = f"""
        <div class="unranked">
          <div class="list-head rv"><span>UNRANKED</span><span>RECORD</span></div>
          <ol class="list">{unranked_rows}</ol>
        </div>"""

        if belts_html:
            champ_html = f'<div class="champ-col">{champ_html}<div class="belts">{belts_html}</div></div>'

        note = (f"Movement since the last rankings update on {uk_time(since).day} {uk_time(since):%B}."
                if since else "Arrows show the latest move.")

        panels += f"""
    <div class="rank-panel{' p4p' if weight == ctx.P4P_WEIGHT else ''}" role="tabpanel" data-panel="{esc(weight)}" aria-label="{esc(names.get(weight, weight))}"{'' if is_sel else ' hidden'}>
      {champ_html}
      <section class="rank-list" aria-label="{esc(names.get(weight, weight))} contenders">
        <div class="list-head rv"><span>{'RANKED' if weight == ctx.P4P_WEIGHT else 'CONTENDER'}</span><span>RECORD · MOVE</span></div>
        <ol class="list">{list_rows}</ol>
        <p class="note rv">{esc(note)}</p>{unranked_html}
      </section>
    </div>"""

    extra = f'<div class="tabs l-up" role="tablist" aria-label="Weight classes">{tabs}</div>'
    body = page_hero("UPDATED LIVE FROM THE DISCORD", "RANKINGS", "#1", extra) + f'<div class="wrap rank-wrap">{panels}</div>'

    return page(ctx, "Rankings", "rankings", body, "The official PFO rankings for every division and pound for pound.", image=og_path(ctx, "page", "rankings"))


# ============================================================
# FIGHTERS
# ============================================================

def render_fighters(ctx):
    cache = {}
    current, former = [], []

    for uid in all_fighter_ids(ctx):
        member = ctx.guild.get_member(uid)
        if member and getattr(member, "bot", False):
            continue
        stats = stats_for(ctx, uid, cache)
        if not stats:
            continue
        entry = {
            "id": uid,
            "name": fighter_name(ctx, uid),
            "stats": stats,
            "division": main_division(ctx, uid),
            "ranks": {r["weight"]: r["rank"] for r in ctx.get_user_rankings(ctx.gid, uid)},
        }
        (current if member else former).append(entry)

    def order(e):
        champ = any(rank == 0 for w, rank in e["ranks"].items() if w != ctx.P4P_WEIGHT)
        return (not champ, -e["stats"]["wins"], e["stats"]["losses"], e["name"].casefold())

    current.sort(key=order)
    former.sort(key=lambda e: e["name"].casefold())

    def card(e, i):
        division = e["division"]
        rank = e["ranks"].get(division) if division else None
        badge = ""
        multi = champ_tag_for(ctx, e["id"])
        if multi:
            badge = f'<span class="badge badge-gold badge-double">{multi}</span>'
        elif rank == 0:
            badge = '<span class="badge badge-gold">CHAMPION</span>'
        elif rank:
            badge = f'<span class="badge">#{rank}</span>'
        streak = e["stats"]["streak"] or ""
        hot = ' <span class="hot">🔥</span>' if streak.startswith("W") and int(streak[1:] or 0) >= 3 else ""
        return f"""
        <a href="{fighter_url(e['id'])}" class="fcard{' gd' if multi or rank == 0 else ''} {stagger(i)}" data-name="{esc(e['name'].casefold())}" data-div="{esc(division or '')}">
          {avatar_html(ctx, e['id'], e['name'], 'av av-md')}
          <span class="fcard-t">
            <span class="d fcard-name">{esc(e['name'])}</span>
            <span class="fcard-sub">{esc((division or 'No division').upper())}</span>
          </span>
          <span class="fcard-r"><span class="d fcard-rec">{esc(ctx.stats_record(e['stats']))}</span>{badge}{f'<span class="fcard-streak">{esc(streak)}{hot}</span>' if streak and not badge else ''}</span>
        </a>"""

    chips = '<button type="button" class="fchip" data-filter="" aria-pressed="true">ALL</button>' + "".join(
        f'<button type="button" class="fchip" data-filter="{esc(w)}" aria-pressed="false">{esc(w.upper())}</button>'
        for w in ctx.DIVISION_NAMES if any(e["division"] == w for e in current)
    )

    grid = "".join(card(e, i) for i, e in enumerate(current)) or '<p class="empty">No fighters yet.</p>'
    prospects = [e for e in current if getattr(ctx, "is_prospect", None) and ctx.is_prospect(e["stats"])
                 and not any(rank == 0 for w, rank in e["ranks"].items() if w != ctx.P4P_WEIGHT)]
    prospect_html = ""
    if prospects:
        prospect_html = f"""
  <section class="block prospects" aria-labelledby="pwatch">
    <div class="head-t rv"><span class="eyebrow">🌱 UNBEATEN · 3 FIGHTS OR FEWER</span><h2 id="pwatch" class="d h-m">PROSPECT WATCH</h2></div>
    <div class="fgrid">{''.join(card(e, i) for i, e in enumerate(prospects[:8]))}</div>
  </section>"""
    former_html = ""
    if former:
        former_html = f"""
  <section class="block bt" aria-labelledby="former">
    <div class="head-t rv"><span class="eyebrow">NO LONGER IN THE SERVER</span><h2 id="former" class="d h-m">FORMER FIGHTERS</h2></div>
    <div class="fgrid fgrid-former">{''.join(card(e, i) for i, e in enumerate(former))}</div>
  </section>"""

    extra = f"""
    <div class="filters l-up">
      <label class="search"><span class="vh">Search fighters</span>
        <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
        <input type="search" id="fsearch" placeholder="Search {len(current)} fighters" autocomplete="off">
      </label>
      <a class="btn btn-ghost btn-sm" href="/compare">Head to head ⇄</a>
      <div class="fchips" role="group" aria-label="Filter by division">{chips}</div>
    </div>"""

    body = page_hero(f"{len(current)} ACTIVE FIGHTERS", "FIGHTERS", "PFO", extra) + f"""
<div class="wrap">
  {prospect_html}
  <section class="block fsec" aria-label="Fighters">
    <div class="fgrid" id="fgrid">{grid}</div>
    <p class="empty" id="fnone" hidden>No fighters match that search.</p>
  </section>
  {former_html}
</div>"""

    return page(ctx, "Fighters", "fighters", body, "Every fighter in the Prestige Fighting Organisation.")


# ============================================================
# FIGHTER PROFILE
# ============================================================

def render_fighter(ctx, user_id):
    stats = stats_for(ctx, user_id)

    if not stats or (not stats["fights"] and not ctx.get_starting_record(ctx.gid, user_id)
                     and not ctx.get_user_rankings(ctx.gid, user_id)):
        return None

    name = fighter_name(ctx, user_id)
    first, last = split_name(name)
    member = ctx.guild.get_member(user_id)
    ranks = {r["weight"]: r["rank"] for r in ctx.get_user_rankings(ctx.gid, user_id)}
    division = main_division(ctx, user_id)

    # Badge line
    badge_bits = []
    multi = champ_tag_for(ctx, user_id)
    if multi:
        badge_bits.append(multi)
    for weight in ctx.DIVISION_NAMES:
        if ranks.get(weight) == 0:
            badge_bits.append(f"{weight.upper()} CHAMPION")
    if not badge_bits and division and ranks.get(division):
        badge_bits.append(f"{division.upper()} #{ranks[division]}")
    elif not badge_bits and division:
        badge_bits.append(division.upper())
    if ranks.get(ctx.P4P_WEIGHT):
        badge_bits.append(f"P4P #{ranks[ctx.P4P_WEIGHT]}")
    if not member:
        badge_bits.append("FORMER FIGHTER")
    try:
        if ctx.is_prospect(stats) and not any(r == 0 for w, r in ranks.items() if w != ctx.P4P_WEIGHT):
            badge_bits.append("🌱 PROSPECT")
    except Exception:
        pass
    hof_fn = getattr(ctx, "hof_entry", None)
    if hof_fn and hof_fn(ctx.gid, user_id, name)[0]:
        badge_bits.insert(0, "HALL OF FAME")
    badge = " · ".join(badge_bits) or "PFO FIGHTER"

    fights = stats["fights"]
    debut = fights[0] if fights else None
    latest = fights[-1] if fights else None

    def event_of(fight):
        return fight["event"] or nice_day(fight_day(fight))

    meta = []
    if debut:
        meta.append(f"Debut: {event_of(debut)}")
    if latest and latest is not debut:
        meta.append(f"Last fight: {event_of(latest)}")
    if stats.get("starting_record"):
        meta.append(f"Includes earlier record {stats['starting_record']}")

    # Form (last 5, oldest → newest)
    form = ""
    for fight in fights[-5:]:
        if fight["method"] == "NC":
            r, cls = "NC", "pill-nc"
        elif fight["method"] == "DRAW":
            r, cls = "D", "pill-d"
        elif ctx.fight_is_win_for(fight, user_id):
            r, cls = "W", "pill-w"
        else:
            r, cls = "L", "pill-l"
        form += f'<span class="pill {cls}" title="{esc(event_of(fight))}">{r}</span>'

    # Their Discord username, e.g. @razorreyes
    username = getattr(member, "name", None) if member else None
    handle_html = (f'<span class="handle l-up"><span class="handle-l">DISCORD</span>@{esc(username)}</span>'
                   if username else "")

    # Their team
    team_html = ""
    try:
        team = ctx.team_of(ctx.gid, user_id)
        if team:
            team_html = (f'<a class="fteam l-up" href="/team/{team["id"]}"><span class="fformer-l">TEAM</span>'
                         f'{team_name_html(team)}{" · OWNER" if ctx.is_team_owner(team, user_id) else ""}</a>')
    except Exception:
        team_html = ""

    # Former UFC 6 fighters they used
    former_html = ""
    try:
        former = ctx.former_fighters(ctx.gid, user_id, member.display_name if member else name)
        if former:
            former_html = ('<p class="fformer l-up"><span class="fformer-l">FORMER FIGHTERS</span>'
                           + "".join(f'<span class="fformer-n">{esc(ctx.short_fighter(n))}</span>' for n in former[-8:]) + '</p>')
    except Exception:
        former_html = ""

    # Shop items: nickname, badge, quote and profile theme
    cos_fn = getattr(ctx, "get_cosmetics", None)
    cosmetics = cos_fn(ctx.gid, user_id) if cos_fn else {}
    nick_html = f'<span class="fnick l-up">“{esc(cosmetics["nickname"])}”</span>' if cosmetics.get("nickname") else ""
    quote_html = f'<blockquote class="fquote l-up">“{esc(cosmetics["quote"])}”</blockquote>' if cosmetics.get("quote") else ""
    badge_html = f'<span class="fshopbadge">{esc(cosmetics["badge"].upper())}</span>' if cosmetics.get("badge") else ""
    try:
        if "is_booster" in ctx.g and ctx.is_booster(ctx.gid, user_id):
            badge_html += '<span class="fboost" title="Server Booster">💎 BOOSTER</span>'
        if "get_profile_titles" in ctx.g:
            for title_name, title_emoji in ctx.get_profile_titles(ctx.gid, user_id):
                badge_html += f'<span class="ftitle">{esc(title_emoji)} {esc(title_name.upper())}</span>'
    except Exception:
        pass
    style_cls = f' fstyle-{esc(cosmetics["style"])}' if cosmetics.get("style") else ""

    # Fighter archetype (/archetype)
    arch_html = ""
    try:
        key = ctx.get_archetype(ctx.gid, user_id) if "get_archetype" in ctx.g else None
        if key:
            emoji, arch_name, _, about = ctx.ARCHETYPES[key]
            arch_html = (f'<p class="farch l-up"><span class="farch-tag">{esc(emoji)} {esc(arch_name.upper())}</span>'
                         f'<span class="farch-about">{esc(about)}</span></p>')
    except Exception:
        arch_html = ""

    hero = f"""
<section class="fhero{style_cls}" aria-label="{esc(name)}">
  <div class="fhero-mark s-mark" aria-hidden="true">{esc(last or first)}</div>
  <div class="wrap fhero-in s-fhero">
    <div class="fhero-main">
      <div class="fhero-top l-badge">{avatar_html(ctx, user_id, name, 'av av-hero')}<span class="fbadge">{esc(badge)}</span>{badge_html}</div>
      <h1 class="d fhero-name l-title">{esc(first)}{'<br>' + esc(last) if last else ''}</h1>
      {nick_html}
      {arch_html}
      {handle_html}
      {team_html}
      {former_html}
      {quote_html}
      <p class="muted l-up">{esc(' · '.join(meta))}</p>
      {leaderboard_badges(ctx, user_id)}
      <div class="btns l-up"><button class="btn btn-ghost btn-sm" type="button" data-follow="{user_id}" hidden>★ FOLLOW</button><a class="btn btn-ghost btn-sm" href="/compare?a={user_id}">Compare ⇄</a></div>
      <div class="staffbar" data-staff-fighter="{user_id}" hidden></div>
    </div>
    <div class="fhero-rec l-up2">
      <span class="eyebrow-grey">PFO RECORD</span>
      <span class="d fhero-record">{esc(ctx.stats_record(stats))}</span>
      {f'<span class="form" aria-label="Last {len(fights[-5:])} fights">{form}</span>' if form else ''}
    </div>
  </div>
</section>"""

    wins_by = stats["wins_by"]
    streak = stats["streak"] or "–"
    tiles = [
        ("KO / TKO", wins_by.get("KO/TKO", 0)),
        ("SUBMISSIONS", wins_by.get("SUB", 0)),
        ("DECISIONS", wins_by.get("DEC", 0)),
        ("FINISH RATE", f"{stats['finish_rate']}%" if stats["finish_rate"] is not None else "–"),
        ("TITLE WINS", stats["title_wins"]),
        ("STREAK", streak),
    ]
    tiles_html = ""
    for i, (label, v) in enumerate(tiles):
        gold = " gold" if label == "FINISH RATE" else ""
        count = f' data-count="{v}"' if isinstance(v, int) else ""
        tiles_html += (f'<div class="ftile {stagger(i, 3)}"><span class="d ftile-v{gold}"{count}>{esc(v)}</span>'
                       f'<span class="num-l">{label}</span></div>')

    # How they win
    logged_wins = sum(wins_by.values())
    bars = ""
    if logged_wins:
        for i, (key, label, cls) in enumerate([("KO/TKO", "KO / TKO", "bar-gold"), ("SUB", "SUBMISSION", "bar-silver"),
                                               ("DEC", "DECISION", "bar-dim"), ("DQ", "DQ", "bar-dim")]):
            count = wins_by.get(key, 0)
            if key == "DQ" and not count:
                continue
            pct = round(100 * count / logged_wins, 1)
            bars += f"""
        <div class="mbar {stagger(i, 3)}">
          <span class="mbar-l"><span>{label}</span><span>{count}</span></span>
          <span class="mbar-track"><span class="bar {cls}" style="width:{pct}%"></span></span>
        </div>"""
    how = ""
    if bars:
        how = f"""
  <section class="block bt" aria-labelledby="how">
    <div class="drift" aria-hidden="true">{esc((last or first))}</div>
    <h2 id="how" class="d h-m rv">HOW THEY WIN</h2>
    <div class="mbars">{bars}</div>
  </section>"""

    # Fight stats from /addstrikes
    numbers = ""
    total = None
    try:
        total = ctx.fight_stat_totals(ctx.gid).get(user_id)
    except Exception:
        total = None
    if total:
        def acc(a, b):
            return f"{round(100 * a / b)}%" if b else "–"
        mins, secs = divmod(total["control"] or 0, 60)
        stat_items = [
            ("STRIKES LANDED", f"{total['total_landed']:,}", f"of {total['total_thrown']:,} thrown"),
            ("SIG. STRIKES", f"{total['sig_landed']:,}", f"{acc(total['sig_landed'], total['sig_thrown'])} accuracy"),
            ("TAKEDOWNS", f"{total['td_landed']}", f"of {total['td_attempted']} attempts"),
            ("CONTROL TIME", f"{mins}:{secs:02d}", "minutes"),
            ("KNOCKDOWNS", f"{total['knockdowns']}", "landed"),
        ]
        numbers = f"""
  <section class="block bt" aria-labelledby="fstats">
    <div class="head-t rv"><span class="eyebrow">FROM {total['fights']} FIGHT{'S' if total['fights'] != 1 else ''} WITH STATS</span><h2 id="fstats" class="d h-m">FIGHT STATS</h2></div>
    <div class="sgrid">{''.join(f'<div class="stile {stagger(i)}"><span class="num-l">{l}</span><span class="d stile-v">{esc(v)}</span><span class="muted">{esc(s)}</span></div>' for i, (l, v, s) in enumerate(stat_items))}</div>
  </section>"""

    # Fight history
    rival_fn_rows = getattr(ctx, "rivalries_for", None)
    rival_ids_for_rows = {r["opponent_id"] for r in rival_fn_rows(ctx.gid, user_id)} if rival_fn_rows else set()
    rows = ""
    for i, fight in enumerate(reversed(fights)):
        if fight["method"] == "NC":
            r, cls = "NC", "pill-nc"
        elif fight["method"] == "DRAW":
            r, cls = "D", "pill-d"
        elif ctx.fight_is_win_for(fight, user_id):
            r, cls = "W", "pill-w"
        else:
            r, cls = "L", "pill-l"
        if fight["winner_id"] == user_id:
            opp_id, opp_saved = fight["loser_id"], fight["loser_name"]
        else:
            opp_id, opp_saved = fight["winner_id"], fight["winner_name"]
        method = method_short(ctx, fight) + ((" · INTERIM" if row_get(fight, "interim") else " · TITLE") if fight["title_fight"] else "")
        if rival_ids_for_rows and opp_id in rival_ids_for_rows:
            method += " · RIVALRY"
        rows += f"""
          <tr class="row {stagger(i, 3)}">
            <td><span class="pill {cls}">{r}</span></td>
            <td class="d td-opp">{name_link(ctx, opp_id, fighter_name(ctx, opp_id, opp_saved))}</td>
            <td class="td-m">{esc(method)}</td>
            <td class="td-e">{esc(fight['event'] or '')}<span>{esc(nice_day(fight_day(fight)))}</span></td>
          </tr>"""

    history = f"""
    <section class="hist" aria-labelledby="history">
      <h2 id="history" class="d h-m rv">FIGHT HISTORY</h2>
      {f'''<div class="tscroll"><table class="ftable">
        <thead><tr><th scope="col">RESULT</th><th scope="col">OPPONENT</th><th scope="col">METHOD</th><th scope="col" class="r">EVENT</th></tr></thead>
        <tbody>{rows}</tbody></table></div>''' if rows else '<p class="empty">No fights logged yet.</p>'}
    </section>"""

    # Title reigns
    reign_tiles = ""
    for weight in ctx.DIVISION_NAMES:
        for reign in reversed(ctx.title_lineage(ctx.gid, weight)[0]):
            if reign["user_id"] != user_id:
                continue
            won = reign["won_fight"]
            opp = fighter_name(ctx, won["loser_id"], won["loser_name"]) if won else None
            days = ctx.reign_days(reign)
            current = reign["end"] is None
            d = reign["defences"]
            reign_tiles += f"""
        <div class="reign{' reign-now' if current else ''} rv2">
          <span class="reign-tag">{esc(weight.upper())} · {'CURRENT' if current else 'FORMER'}</span>
          <span class="d reign-t">{f"Won vs {esc(opp)}" if opp else "Became champion"}</span>
          <span class="muted">{esc(short_day(reign['start']))} · {d} defence{'s' if d != 1 else ''}{f' · {days} days' if days is not None else ''}</span>
        </div>"""

    # Rivalries and awards
    side_blocks = ""
    rival_fn = getattr(ctx, "rivalries_for", None)
    rival_tiles = ""
    for rival in (rival_fn(ctx.gid, user_id) if rival_fn else [])[:3]:
        opp = fighter_name(ctx, rival["opponent_id"], rival["opponent_name"])
        rec = f"{rival['wins']}-{rival['losses']}" + (f"-{rival['draws']}" if rival["draws"] else "")
        state = "LEADS" if rival["wins"] > rival["losses"] else "TRAILS" if rival["wins"] < rival["losses"] else "LEVEL"
        rival_tiles += f"""
        <div class="reign rv2">
          <span class="reign-tag">RIVALRY · {state}</span>
          <span class="d reign-t">vs {name_link(ctx, rival['opponent_id'], opp)}</span>
          <span class="muted">{esc(rec)} · {rival['fights']} fights · last: {esc(rival['last']['event'] or nice_day(fight_day(rival['last'])))}</span>
        </div>"""
    if rival_tiles:
        side_blocks += f'<h2 id="rivals" class="d h-m rv">RIVALRIES</h2>{rival_tiles}'

    award_fn = getattr(ctx, "awards_for_member", None)
    award_rows = award_fn(ctx.gid, user_id) if award_fn else []
    if award_rows:
        counts = {"fotn": 0, "potn": 0, "kotn": 0}
        for row in award_rows:
            counts[row["award"]] += 1
        labels = {"fotn": "FIGHT OF THE NIGHT", "potn": "PERFORMANCE OF THE NIGHT", "kotn": "KNOCKOUT OF THE NIGHT"}
        award_tiles = "".join(
            f'<div class="reign rv2"><span class="reign-tag">{labels[k]}</span><span class="d reign-t">×{v}</span></div>'
            for k, v in counts.items() if v
        )
        side_blocks += f'<h2 id="awards" class="d h-m rv">AWARDS</h2>{award_tiles}'

    aside = ""
    if reign_tiles or side_blocks:
        aside = f"""
    <aside class="reigns" aria-labelledby="{'titles' if reign_tiles else 'rivals'}">
      {f'<h2 id="titles" class="d h-m rv">TITLE REIGNS</h2>{reign_tiles}' if reign_tiles else ''}
      {side_blocks}
    </aside>"""

    like_html = fights_like_block(ctx, user_id, stats) if member else ""
    has_card = bool(member) and bool(getattr(ctx, "card_eligible", lambda m: bool(fights))(member))
    card_html = ""
    card_info_now = None
    if has_card:
        try:
            card_info_now = ctx.fighter_card_data(ctx.guild, user_id, member)
        except Exception:
            card_info_now = None
        card_html = f"""
  <section class="block fcardsec" aria-label="Fighter card">
    <div class="fcard-in">{fighter_card_img(user_id, name, "cardimg cardimg-lg", lazy=True, info=card_info_now)}
      <div class="fcard-t"><span class="eyebrow">FIGHTER CARD</span><h2 class="d h-m">{esc(name.upper())}</h2>
        <p class="muted">The tier and numbers update as they fight. Pull their card from packs in the shop.</p>
        <div class="btns"><a class="btn btn-gold btn-sm" href="/cardimg/fighter/{user_id}.png?download=1" download="{esc(re.sub(r'[^A-Za-z0-9]+', '-', name).strip('-').lower() or 'pfo')}-card.png">DOWNLOAD</a>
        <a class="btn btn-ghost btn-sm" href="/cards">ALL CARDS</a></div></div></div>
  </section>"""
    stats_panel = numbers or '<section class="block"><p class="empty">No fight stats yet. Staff add them with /addstrikes after a fight.</p></section>'
    tabs = [("overview", "OVERVIEW"), ("stats", "STATS"), ("career", "CAREER")] + ([("card", "CARD")] if has_card else [])
    tab_nav = ('<nav class="ftabs" data-ftabs role="tablist" aria-label="Fighter sections" hidden>'
               + "".join(f'<button type="button" role="tab" data-ftab="{k}">{label}</button>' for k, label in tabs) + '</nav>')
    held = [weight for weight in ctx.DIVISION_NAMES if ranks.get(weight) == 0]
    belt_html = ""
    if held:
        belt_html = (f'<div class="fbeltw"><canvas class="fbelt" id="belt" data-n="{esc(name)}" data-d="{esc(held[0])}" role="img" '
                     f'aria-label="{esc(name)}, {esc(held[0])} champion belt"></canvas></div>')
    body = hero + belt_html + f"""
<div class="wrap">
  {tab_nav}
  <div data-fpanel="overview">
  <section class="tiles" aria-label="Career numbers">{tiles_html}</section>
  {like_html}
  {how}
  </div>
  <div data-fpanel="stats">{stats_panel}</div>
  <div data-fpanel="career"><div class="block bt hist-wrap">{history}{aside}</div></div>
  {f'<div data-fpanel="card">{card_html}</div>' if has_card else ''}
</div>"""

    # Profile Theme: the whole page takes the theme's colour (not just the top).
    theme = cosmetics.get("style") if cosmetics else None
    if theme in (getattr(ctx, "PROFILE_THEME_COLOURS", None) or {}):
        banner = (f'<div class="wrap"><img class="themebanner" src="/theme-banner/{esc(theme)}.gif" width="800" height="200" '
                  f'alt="" loading="lazy" onerror="this.remove()"></div>') if "themed_banner_gif" in ctx.g else ""
        body = f'<div class="ftheme ftheme-{esc(theme)}">{body}{banner}</div>'

    return page(ctx, name, "fighters", body, fighter_line(ctx, user_id, stats), image=og_path(ctx, "fighter", user_id))


# ============================================================
# RESULTS
# ============================================================

def render_results(ctx, page_no=1, filters=None):
    if filters and any(filters.values()):
        return render_filtered_results(ctx, filters, page_no)
    events = ctx.recent_events(ctx.gid)
    pages = max(1, -(-len(events) // RESULTS_PER_PAGE))
    page_no = max(1, min(page_no, pages))
    shown = events[(page_no - 1) * RESULTS_PER_PAGE: page_no * RESULTS_PER_PAGE]

    blocks = ""
    outcomes = ctx.all_title_outcomes(ctx.gid)
    for event in shown:
        fights = ctx.event_fights(ctx.gid, event)
        if not fights:
            continue
        layout, title, notes = ctx.load_recap_layout(ctx.gid, event, fights)
        grouped = ctx.ordered_sections(layout)
        by_id = {f["id"]: f for f in fights}

        sections = ""
        count = 0
        finishes = 0
        for section in ctx.RECAP_SECTIONS:
            ids = grouped.get(section, [])
            if not ids:
                continue
            rows = ""
            for i, fid in enumerate(ids):
                fight = by_id[fid]
                count += 1
                finishes += fight["method"] in ("KO/TKO", "SUB")
                rows += result_row(ctx, fight, i)
                outcome = outcomes.get(fid)
                if outcome in ("new", "first"):
                    rows += f'<div class="res-note gold">NEW {esc((fight["division"] or "").upper())} CHAMPION</div>'
                elif outcome == "defence":
                    rows += f'<div class="res-note">Retains the {esc(fight["division"] or "")} title</div>'
            sections += f'<h3 class="sec-h rv">{esc(section.upper())}</h3><div class="list">{rows}</div>'

        day = fight_day(fights[-1])
        blocks += f"""
  <section class="block bt event" aria-label="{esc(title or event)}">
    <div class="drift" aria-hidden="true">{esc((title or event).upper())}</div>
    <div class="head rv">
      <div class="head-t"><span class="eyebrow">{esc(nice_day(day).upper())}</span><h2 class="d h-l"><a class="ev-link" href="{event_url(event)}">{esc((title or event).upper())}</a></h2></div>
      <span class="muted ev-sum">{count} fight{'s' if count != 1 else ''} · {finishes} finish{'es' if finishes != 1 else ''} · <a href="{event_url(event)}">Full event →</a></span>
    </div>
    {f'<p class="ev-notes rv2">{esc(notes)}</p>' if notes else ''}
    {sections}
  </section>"""

    if not blocks:
        fights = ctx.q("SELECT * FROM fights WHERE guild_id = ? ORDER BY COALESCE(fight_date, substr(created_at,1,10)) DESC, id DESC LIMIT 30",
                       (ctx.gid,))
        rows = "".join(result_row(ctx, f, i) for i, f in enumerate(fights))
        blocks = f'<section class="block"><div class="list">{rows or "<p class=empty>No results logged yet.</p>"}</div></section>'

    pager = ""
    if pages > 1:
        prev_link = f'<a class="btn btn-ghost" href="?{urlencode({"page": page_no - 1})}">← NEWER</a>' if page_no > 1 else "<span></span>"
        next_link = f'<a class="btn btn-ghost" href="?{urlencode({"page": page_no + 1})}">OLDER →</a>' if page_no < pages else "<span></span>"
        pager = f'<nav class="pager" aria-label="Pages">{prev_link}<span class="muted">Page {page_no} of {pages}</span>{next_link}</nav>'

    body = page_hero("EVERY RESULT, STRAIGHT FROM THE BOT", "RESULTS", "DEF.", results_filter_form(ctx, {})) + f'<div class="wrap">{blocks}{pager}</div>'
    return page(ctx, "Results", "results", body, "Every PFO result, event by event.", image=og_path(ctx, "page", "results"))


# ============================================================
# EVENT PAGES  /event/NAME
# ============================================================

def event_url(event):
    return "/event/" + quote(" ".join((event or "").split()), safe="")


def find_event(ctx, slug):
    from urllib.parse import unquote
    wanted = ctx.event_key(unquote(slug or ""))
    for name in ctx.recent_events(ctx.gid):
        if ctx.event_key(name) == wanted:
            return name
    return None


def fight_odds(ctx, fight):
    """(favourite's id, favourite odds, winner odds, upset?) from the sportsbook, or None."""
    try:
        rows = ctx.q("SELECT * FROM bet_fights WHERE fight_id = ? ORDER BY market_id DESC LIMIT 1", (fight["id"],))
    except Exception:
        return None
    if not rows or not fight["winner_id"] or fight["method"] in ("DRAW", "NC"):
        return None
    bout = rows[0]
    odds = ctx.live_odds(bout)
    side = "a" if bout["fighter_a"] == fight["winner_id"] else "b"
    other = "b" if side == "a" else "a"
    fav = bout["fighter_a"] if odds["a"] <= odds["b"] else bout["fighter_b"]
    return fav, min(odds["a"], odds["b"]), odds[side], odds[side] > odds[other]


def chip(label, value, cls=""):
    if len(re.sub(r"<[^>]+>", "", str(value))) > 14:
        cls += " evchip-sm"
    return f'<div class="evchip {cls}"><span class="evchip-l">{esc(label)}</span><span class="d evchip-v">{value}</span></div>'


def venue_chip(venue):
    """📍 chip for a card's venue (from the sign-up), or nothing."""
    return chip("📍 VENUE", esc(venue), "gold") if venue else ""


def event_venue(ctx, name):
    try:
        rows = ctx.q("SELECT venue FROM card_notices WHERE guild_id = ? AND event = ? AND venue IS NOT NULL ORDER BY id DESC LIMIT 1",
                     (ctx.gid, name))
        return rows[0]["venue"] if rows else None
    except Exception:
        return None


def coming_event_page(ctx, slug):
    """A link to an event that hasn't happened yet shows its card."""
    from urllib.parse import unquote
    event = next_event(ctx)
    if not event or ctx.event_key(event["name"]) != ctx.event_key(unquote(slug or "")):
        return None
    return render_live(ctx) if live_notice(ctx) else render_home(ctx)


def render_event(ctx, slug):
    name = find_event(ctx, slug)
    if not name:
        return coming_event_page(ctx, slug)
    fights = ctx.event_fights(ctx.gid, name)
    if not fights:
        return coming_event_page(ctx, slug)

    layout, title, notes = ctx.load_recap_layout(ctx.gid, name, fights)
    grouped = ctx.ordered_sections(layout)
    by_id = {f["id"]: f for f in fights}
    outcomes = ctx.all_title_outcomes(ctx.gid)
    display = title or name

    finishes = sum(1 for f in fights if f["method"] in ("KO/TKO", "SUB"))
    titles = sum(1 for f in fights if f["title_fight"])
    r1 = sum(1 for f in fights if f["method"] in ("KO/TKO", "SUB") and row_get(f, "round") == 1)
    upsets = 0

    sections = ""
    for section in ctx.RECAP_SECTIONS:
        ids = grouped.get(section, [])
        if not ids:
            continue
        rows = ""
        for i, fid in enumerate(ids):
            fight = by_id[fid]
            rows += result_row(ctx, fight, i)
            extra = []
            outcome = outcomes.get(fid)
            if outcome in ("new", "first"):
                extra.append(f'<span class="gold">NEW {esc((fight["division"] or "").upper())} CHAMPION</span>')
            elif outcome == "defence":
                extra.append(f'Retains the {esc(fight["division"] or "")} title')
            odds = fight_odds(ctx, fight)
            if odds:
                fav, fav_odds, win_odds, upset = odds
                upsets += upset
                if upset:
                    extra.append(f'<span class="tag-upset">UPSET</span> won at <b>{win_odds:.2f}</b>')
                else:
                    extra.append(f'Favourite won at {win_odds:.2f}')
            if extra:
                rows += f'<div class="res-note">{" · ".join(extra)}</div>'
        sections += f'<h3 class="sec-h rv">{esc(section.upper())}</h3><div class="list">{rows}</div>'

    # Awards
    award_fn = getattr(ctx, "awards_for_fight", None)
    award_chips = ""
    if award_fn:
        names = {"fotn": "FIGHT OF THE NIGHT", "potn": "PERFORMANCE OF THE NIGHT", "kotn": "KNOCKOUT OF THE NIGHT"}
        for fight in fights:
            for row in award_fn(ctx.gid, fight["id"]):
                if row["award"] == "fotn":
                    who = f'{esc(fighter_name(ctx, fight["winner_id"], fight["winner_name"]))} vs {esc(fighter_name(ctx, fight["loser_id"], fight["loser_name"]))}'
                else:
                    uid = row_get(row, "user_id") or fight["winner_id"]
                    who = name_link(ctx, uid, fighter_name(ctx, uid))
                award_chips += f'<div class="awcard rv2"><span class="award award-{row["award"]}">{row["award"].upper()}</span><span class="awcard-l">{names[row["award"]]}</span><span class="d awcard-n">{who}</span></div>'

    # Fantasy
    fantasy_html = ""
    try:
        round_id = ctx.round_for_fights(ctx.gid, [f["id"] for f in fights])
        award_rows = ctx.q("SELECT * FROM fantasy_round_awards WHERE round_id = ?", (round_id,)) if round_id else []
        if award_rows:
            import json as _json
            winners = _json.loads(award_rows[0]["winners"])
            players, round_list, _ = ctx.fantasy_round_scores(ctx.gid, round_id)
            team, total = ctx.team_of_the_event(ctx.gid, round_list, ctx.round_prices(round_id))
            left = ""
            if winners:
                left = (f'<div class="fan-box rv"><span class="eyebrow-grey">TOP SCORER</span>'
                        f'<span class="d fan-big">{" & ".join(esc(fighter_name(ctx, w)) for w in winners)}</span>'
                        f'<span class="muted">{award_rows[0]["points"]} points · won {award_rows[0]["amount"]:,} coins</span></div>')
            if team:
                picks = "".join(f'<li><span>{"★ " if i == 0 else ""}{name_link(ctx, fid, fighter_name(ctx, fid))}</span><span class="muted tab">{pts} pts · {price}</span></li>'
                                for i, (fid, pts, price) in enumerate(team))
                left += (f'<div class="fan-box rv2"><span class="eyebrow-grey">TEAM OF THE EVENT</span><ul class="fan-team">{picks}</ul>'
                         f'<span class="muted">{total} pts with ★ captain</span></div>')
            if left:
                fantasy_html = f'<section class="block bt" aria-labelledby="fan"><h2 id="fan" class="d h-m rv">FANTASY</h2><div class="fan-grid">{left}</div></section>'
    except Exception:
        fantasy_html = ""

    # Older / newer event
    events = ctx.recent_events(ctx.gid)
    index = next((i for i, e in enumerate(events) if ctx.event_key(e) == ctx.event_key(name)), None)
    newer = events[index - 1] if index not in (None, 0) else None
    older = events[index + 1] if index is not None and index + 1 < len(events) else None
    pager = (f'<nav class="pager" aria-label="Events">'
             + (f'<a class="btn btn-ghost" href="{event_url(newer)}">← {esc(newer.upper())}</a>' if newer else '<span></span>')
             + '<a class="btn btn-ghost" href="/results">ALL RESULTS</a>'
             + (f'<a class="btn btn-ghost" href="{event_url(older)}">{esc(older.upper())} →</a>' if older else '<span></span>')
             + '</nav>')

    strip = "".join([
        venue_chip(event_venue(ctx, display)),
        chip("FIGHTS", len(fights)),
        chip("FINISHES", finishes, "gold"),
        chip("ROUND 1 FINISHES", r1),
        chip("TITLE FIGHTS", titles),
    ] + ([chip("UPSETS", upsets, "red")] if upsets else []))

    day = fight_day(fights[-1])
    body = page_hero(nice_day(day).upper() or "PFO EVENT", display.upper(), "PFO",
                     f'<div class="evchips l-up">{strip}</div>') + f"""
<div class="wrap">
  {f'<p class="ev-notes ev-notes-lg rv">{esc(notes)}</p>' if notes else ''}
  {replay_player(ctx, ctx.vod_for_event(ctx.gid, name), "REPLAY", show_results=False) if getattr(ctx, "vod_for_event", None) else ""}
  <section class="block ev-card" aria-label="Results">{sections}</section>
  {f'<section class="block bt" aria-labelledby="aw"><h2 id="aw" class="d h-m rv">AWARDS</h2><div class="awgrid">{award_chips}</div></section>' if award_chips else ''}
  {fantasy_html}
  {pager}
</div>"""
    return page(ctx, display, "results", body, f"{display}: every result, the awards and the upsets.", image=og_path(ctx, "event", name))


# ============================================================
# LIVE CARD  /live
# ============================================================

def card_cancelled(ctx, notice):
    """Fights called off on this card with /cancelfight."""
    by_card = getattr(ctx, "notice_cancelled", None)
    if by_card:
        try:
            return by_card(notice)
        except Exception:
            pass
    fn = getattr(ctx, "cancelled_pairs", None)
    if not fn or not row_get(notice, "event"):
        return set()
    try:
        return fn(ctx.gid, notice["event"])
    except Exception:
        return set()


def live_notice(ctx):
    """The card on now or next: the newest DMed card from the last 3 days that isn't finished
    (or finished less than 6 hours ago)."""
    now = time.time()
    fights_fn = getattr(ctx, "notice_fights", None)
    for notice in ctx.q("SELECT * FROM card_notices WHERE guild_id = ? ORDER BY id DESC LIMIT 3", (ctx.gid,)):
        try:
            created = datetime.fromisoformat(str(notice["created_at"]).replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if now - created > 4 * 86400:
            continue
        if not fights_fn:
            return notice
        logged, total = fights_fn(ctx.gid, notice)
        if total == 0:
            continue
        if len(logged) < total:
            return notice
        last = max((datetime.fromisoformat(str(f["created_at"]).replace("Z", "+00:00")).timestamp() for f in logged), default=0)
        if now - last < 6 * 3600:
            return notice
    return None


def spot_label(spot):
    """'MAIN EVENT', 'CO-MAIN EVENT', 'MAIN CARD', 'PRELIMS' or 'EARLY PRELIMS'."""
    if isinstance(spot, dict):
        if spot.get("slot"):
            return str(spot["slot"]).upper()
        return {"main": "MAIN CARD", "prelims": "PRELIMS", "early": "EARLY PRELIMS"}.get(spot.get("section"), "MAIN CARD")
    text = str(spot or "").lower()
    if "co-main" in text or "co_main" in text:
        return "CO-MAIN EVENT"
    if "main event" in text or "main_event" in text:
        return "MAIN EVENT"
    if "early" in text:
        return "EARLY PRELIMS"
    if "prelim" in text:
        return "PRELIMS"
    return "MAIN CARD"


def live_side(ctx, user_id, fight, cache):
    name = fighter_name(ctx, user_id)
    stats = stats_for(ctx, user_id, cache)
    record = ctx.stats_record(stats) if stats else ""
    cls = ""
    if fight:
        if fight["method"] in ("DRAW", "NC"):
            cls = " lv-draw"
        else:
            cls = " lv-win" if fight["winner_id"] == user_id else " lv-loss"
    return (f'<div class="lv-side{cls}">{avatar_html(ctx, user_id, name, "av")}'
            f'<span class="lv-n"><span class="d">{name_link(ctx, user_id, name)}</span><span class="muted tab">{esc(record)}</span></span></div>')


def live_tape(ctx, a, b, cache):
    """A simple tale of the tape for one fight on the Live page."""
    gid = ctx.gid
    sa, sb = stats_for(ctx, a, cache), stats_for(ctx, b, cache)
    na, nb = clean_name(ctx, fighter_name(ctx, a)), clean_name(ctx, fighter_name(ctx, b))
    ranks_a = ctx.get_user_rankings(gid, a) if a else []
    ranks_b = ctx.get_user_rankings(gid, b) if b else []
    weight = None
    try:
        weight = ctx.fighter_division(gid, a, ranks_a) or ctx.fighter_division(gid, b, ranks_b)
    except Exception:
        pass

    def rank(ranks):
        div = [r for r in ranks if r["weight"] == weight] if weight else []
        return ("C" if div[0]["rank"] == 0 else f"#{div[0]['rank']}") if div else "–"

    def wins(s, key):
        return (s or {}).get("wins_by", {}).get(key, 0)

    def form(uid, s):
        if not s or not s.get("fights"):
            return '<span class="muted">Debut</span>'
        out = ""
        for f in s["fights"][-5:]:
            if f["method"] == "NC":
                r, c = "NC", "pill-nc"
            elif f["method"] == "DRAW":
                r, c = "D", "pill-d"
            elif ctx.fight_is_win_for(f, uid):
                r, c = "W", "pill-w"
            else:
                r, c = "L", "pill-l"
            out += f'<span class="pill {c}">{r}</span>'
        return f'<span class="sbform">{out}</span>'

    def arch(uid):
        try:
            key = ctx.get_archetype(gid, uid) if "get_archetype" in ctx.g else None
            return ctx.ARCHETYPES[key][1] if key else "–"
        except Exception:
            return "–"

    def row(label, va, vb, better=None):
        ca = cb = ""
        try:
            fa, fb = float(str(va).rstrip("%")), float(str(vb).rstrip("%"))
            if better and fa != fb:
                ca, cb = (" better", "") if fa > fb else ("", " better")
        except (TypeError, ValueError):
            pass
        return f'<div class="lt-r"><span class="l{ca}">{va}</span><span class="c">{esc(label)}</span><span class="r{cb}">{vb}</span></div>'

    def rate(s):
        return f"{s['finish_rate']}%" if s and s.get("finish_rate") is not None else "–"

    short = ctx.WEIGHTS.get(weight, "") if weight else ""
    return ('<details class="lvtape" data-lvtape><summary>TALE OF THE TAPE</summary><div class="lt">'
            f'<div class="lt-r lt-h"><span class="l">{esc(na.upper())}</span><span class="c"></span><span class="r">{esc(nb.upper())}</span></div>'
            + row("RECORD", esc(ctx.stats_record(sa) if sa else "0-0-0"), esc(ctx.stats_record(sb) if sb else "0-0-0"))
            + row(f"RANK{f' ({short})' if short else ''}", rank(ranks_a), rank(ranks_b))
            + row("STREAK", esc((sa or {}).get("streak") or "–"), esc((sb or {}).get("streak") or "–"))
            + row("LAST 5", form(a, sa), form(b, sb))
            + row("KO / TKO WINS", wins(sa, "KO/TKO"), wins(sb, "KO/TKO"), True)
            + row("SUB WINS", wins(sa, "SUB"), wins(sb, "SUB"), True)
            + row("DECISION WINS", wins(sa, "DEC"), wins(sb, "DEC"), True)
            + row("FINISH RATE", rate(sa), rate(sb), True)
            + row("STYLE", esc(arch(a)), esc(arch(b)))
            + f'<p class="lt-f"><a href="/compare?a={a}&amp;b={b}">Full head to head →</a></p></div></details>')


def render_live(ctx):
    notice = live_notice(ctx)

    if not notice:
        events = ctx.recent_events(ctx.gid)
        last = (f'<a class="btn btn-gold" href="{event_url(events[0])}">LAST EVENT: {esc(events[0].upper())}</a>' if events else "")
        body = page_hero("NOTHING ON RIGHT NOW", "LIVE", "LIVE") + f"""
<div class="wrap">{twitch_player(ctx) or home_replay(ctx)}<section class="block live-empty rv">
  <p class="muted">There's no PFO card on right now. When a card is sent out, it shows here and results appear as they're logged.</p>
  <div class="btns">{last}<a class="btn btn-ghost" href="/results">ALL RESULTS</a></div>
</section></div>"""
        return page(ctx, "Live", "live", body, "Live PFO results.", image=og_path(ctx, "next", "card"))

    name = row_get(notice, "event") or ("Live Card" if notice["kind"] == "live_card" else "Fight Night")
    layout = ctx.notice_layout(notice)
    called_off = card_cancelled(ctx, notice)
    logged, total = ctx.notice_fights(ctx.gid, notice) if getattr(ctx, "notice_fights", None) else ([], len(layout))
    by_pair = {}
    for f in logged:
        by_pair.setdefault(frozenset((f["winner_id"], f["loser_id"])), f)     # the first fight logged for each pair

    raw = str(row_get(notice, "event_date" if notice["kind"] == "live_card" else "deadline", ""))
    when = int(raw) if raw.isdigit() else None
    now = time.time()
    on_card = [x for x in layout if frozenset((x[0], x[1])) not in called_off]
    done = len(by_pair) >= len(on_card) and on_card
    started = bool(by_pair) or (when is not None and when <= now)
    status = "FINISHED" if done else ("LIVE NOW" if started else "UP NEXT")

    # The next fight to happen: the lowest one on the card without a result (cards run bottom up).
    pending = [i for i, (a, b, _) in enumerate(layout) if frozenset((a, b)) not in by_pair and frozenset((a, b)) not in called_off]
    up_next = pending[-1] if pending and started and not done else None

    cache = {}
    rows = ""
    last_spot = None
    for i, (a, b, spot) in enumerate(layout):
        label = spot_label(spot)
        group = "MAIN CARD" if label in ("MAIN EVENT", "CO-MAIN EVENT") else label
        if group != last_spot:
            rows += f'<h3 class="sec-h rv">{esc(group)}</h3>'
            last_spot = group
        fight = by_pair.get(frozenset((a, b)))
        cancelled = not fight and frozenset((a, b)) in called_off
        if cancelled:
            middle = '<span class="lv-cancel">CANCELLED</span>'
        elif fight:
            middle = f'<span class="lv-res {method_class(fight["method"])}">{esc(method_short(ctx, fight))}</span>'
        elif i == up_next:
            middle = '<span class="lv-next"><span class="dot dot-red" aria-hidden="true"></span>UP NEXT</span>'
        else:
            middle = '<span class="lv-vs d">VS</span>'
        tag = f'<span class="lv-spot">{esc(label)}</span>' if label in ("MAIN EVENT", "CO-MAIN EVENT") else ""
        rows += f"""
  <div class="lvbout{' lvbout-done' if fight else ''}{' lvbout-cancel' if cancelled else ''}{' lvbout-next' if i == up_next else ''} {stagger(i)}">
    {tag}
    {live_side(ctx, a, fight, cache)}
    <div class="lv-mid">{middle}</div>
    {live_side(ctx, b, fight, cache).replace('lv-side', 'lv-side lv-right', 1)}
  </div>{live_tape(ctx, a, b, cache) if not cancelled else ''}"""

    extra = (f'<div class="evchips l-up">{chip("STATUS", esc(status), "red" if status == "LIVE NOW" else "gold")}'
             f'{venue_chip(row_get(notice, "venue"))}'
             f'{chip("RESULTS IN", f"{len(by_pair)}/{len(on_card)}")}'
             + (chip("CANCELLED", str(len(layout) - len(on_card)), "red") if len(on_card) < len(layout) else "")
             + (chip("STARTS" if not started else "STARTED", when_html(when)) if when else "") + '</div>')
    refresh = '' if done else '<script>setTimeout(function(){location.reload()},60000)</script>'
    body = page_hero(status, name.upper(), "LIVE", extra) + f"""
<div class="wrap">
  {twitch_player(ctx)}
  <section class="block live-card" aria-label="The card">{rows}</section>
  {home_replay(ctx)}
  <p class="note">{'This page updates by itself every minute.' if not done else f'All results are in. <a href="{event_url(name)}">See the full event →</a>'}</p>
</div>{refresh}"""
    return page(ctx, f"{name} · Live", "live", body, (card_line(ctx, coming) if (coming := next_event(ctx)) and coming["name"] == name else "") or f"Live results from {name}.",
                image=og_path(ctx, "next", "card") or og_path(ctx, "event", name))


# ============================================================
# COMMENTARY DESK  /commentary   (Helper+ and the [COMMENTARY] role)
#
# The card in running order (prelims first, main event last; only on
# this page). Each fight opens a tale of the tape for commentators:
# talking points, record, last 5, strike stats from /addstrikes, head to
# head, sportsbook odds and bet split, and shared notes that every
# commentator can see and edit. ?card=<id> picks a past card.
# ============================================================

def _comm_pct(a, b):
    return round(100 * a / b) if b else None


def _comm_points(ctx, a, b, na, nb, sa, sb, h2h, title_holder, arch_a, arch_b, odds):
    """Talking points worked out from the data, most interesting first."""
    out = []
    if h2h:
        last = h2h[-1]
        if last["method"] in ("DRAW", "NC"):
            result = "draw" if last["method"] == "DRAW" else "no contest"
            out.append(f"Rematch: their last fight ended in a {result}" + (f" at {last['event']}." if last["event"] else "."))
        else:
            winner = na if last["winner_id"] == a else nb
            loser = nb if last["winner_id"] == a else na
            how = method_short(ctx, last)
            out.append(f"Rematch: {winner} beat {loser} by {how}" + (f" at {last['event']}" if last["event"] else "") + "."
                       + (f" That's {len(h2h)} meetings between them." if len(h2h) > 1 else ""))
    if title_holder:
        holder = na if title_holder == a else nb
        out.append(f"Title fight: {holder} puts the belt on the line.")
    for name, s in ((na, sa), (nb, sb)):
        if not s:
            continue
        total = s["wins"] + s["losses"] + s["draws"]
        streak = s.get("streak") or ""
        if total == 0:
            out.append(f"{name} makes their PFO debut.")
            continue
        if streak.startswith("W") and streak[1:].isdigit() and int(streak[1:]) >= 3:
            out.append(f"{name} is on a {streak[1:]}-fight win streak.")
        elif streak.startswith("L") and streak[1:].isdigit() and int(streak[1:]) >= 3:
            out.append(f"{name} has lost {streak[1:]} in a row and needs this one.")
        rate = s.get("finish_rate")
        ko = s.get("wins_by", {}).get("KO/TKO", 0)
        sub = s.get("wins_by", {}).get("SUB", 0)
        if rate is not None and rate >= 70 and s["wins"] >= 3:
            out.append(f"{name} finishes {rate}% of their wins ({ko} KO, {sub} SUB).")
        if s.get("title_wins"):
            out.append(f"{name} has won {s['title_wins']} title fight{'s' if s['title_wins'] != 1 else ''} in PFO.")
    if arch_a and arch_b and arch_a != arch_b:
        out.append(f"Style clash: {arch_a} vs {arch_b}.")
    if odds:
        oa, ob = odds
        if abs(oa - ob) >= 0.6:
            fav, dog = (na, nb) if oa < ob else (nb, na)
            out.append(f"{fav} is the favourite on the sportsbook ({min(oa, ob):.2f}), {dog} is the underdog ({max(oa, ob):.2f}).")
        else:
            out.append(f"The sportsbook has this close: {oa:.2f} vs {ob:.2f}.")
    return out[:6]


def render_commentary(ctx, viewer, query):
    gid = ctx.gid
    notices = ctx.q("SELECT * FROM card_notices WHERE guild_id = ? ORDER BY id DESC LIMIT 20", (gid,))
    if not notices:
        body = page_hero("COMMENTARY DESK", "NO CARDS YET", "MIC") + (
            '<div class="wrap"><section class="block"><p class="muted">Cards show here once one has been sent out with the bot.</p></section></div>')
        return page(ctx, "Commentary", "", body)
    wanted = _int(query.get("card"), 0)
    notice = next((n for n in notices if n["id"] == wanted), None) or live_notice(ctx) or notices[0]
    name = row_get(notice, "event") or ("Live Card" if notice["kind"] == "live_card" else "Fight Night")

    layout = list(ctx.notice_layout(notice))
    called_off = card_cancelled(ctx, notice)
    logged, total = ctx.notice_fights(gid, notice) if getattr(ctx, "notice_fights", None) else ([], len(layout))
    by_pair = {}
    for f in logged:
        by_pair.setdefault(frozenset((f["winner_id"], f["loser_id"])), f)
    pending = [i for i, (a, b, _) in enumerate(layout) if frozenset((a, b)) not in by_pair and frozenset((a, b)) not in called_off]
    started = bool(by_pair)
    up_next = pending[-1] if pending and started else None

    try:
        strikes = ctx.fight_stat_totals(gid)
    except Exception:
        strikes = {}
    try:
        notes = {r["pair"]: r for r in ctx.q("SELECT * FROM commentary_notes WHERE guild_id = ? AND card_id = ?", (gid, notice["id"]))}
    except Exception:
        notes = {}
    try:
        titles = {r["pair"] for r in ctx.q("SELECT pair FROM commentary_titles WHERE guild_id = ? AND card_id = ?", (gid, notice["id"]))}
    except Exception:
        titles = set()
    can_mark = viewer.levels.get("staff")
    markets = ctx.q("SELECT * FROM bet_markets WHERE guild_id = ? ORDER BY (status = 'open') DESC, id DESC LIMIT 6", (gid,))
    market_bouts = []
    for m in markets:
        try:
            market_bouts += list(ctx.market_bouts(m["id"]))
        except Exception:
            pass

    cache = {}
    rows = ""
    last_group = None
    count = len(layout)
    # Prelims first, main event last (this page only).
    for shown, i in enumerate(reversed(range(count)), 1):
        a, b, spot = layout[i]
        label = spot_label(spot)
        group = "MAIN CARD" if label in ("MAIN EVENT", "CO-MAIN EVENT") else label
        if group != last_group:
            rows += f'<div class="cm-sec"><h2 class="d">{esc(group)}</h2><span></span></div>'
            last_group = group
        pair = frozenset((a, b))
        fight = by_pair.get(pair)
        cancelled = not fight and pair in called_off
        na, nb = clean_name(ctx, fighter_name(ctx, a)), clean_name(ctx, fighter_name(ctx, b))
        sa, sb = stats_for(ctx, a, cache), stats_for(ctx, b, cache)

        # Division and belts
        ranks_a = ctx.get_user_rankings(gid, a) if a else []
        ranks_b = ctx.get_user_rankings(gid, b) if b else []
        weight = None
        try:
            weight = ctx.fighter_division(gid, a, ranks_a) or ctx.fighter_division(gid, b, ranks_b)
        except Exception:
            pass

        def rank_text(ranks):
            div = [r for r in ranks if r["weight"] == weight] if weight else []
            if div:
                return "C" if div[0]["rank"] == 0 else f"#{div[0]['rank']}"
            return "–"

        def p4p(ranks):
            p = [r for r in ranks if r["weight"] == ctx.P4P_WEIGHT]
            return f"#{p[0]['rank']}" if p else "–"

        # Title fights are marked by staff on this page (main card only).
        pair_key = "-".join(str(x) for x in sorted((a or 0, b or 0)))
        on_main = group == "MAIN CARD"
        is_title = on_main and pair_key in titles
        title_holder = None
        if is_title:
            for uid, ranks in ((a, ranks_a), (b, ranks_b)):
                if any(r["rank"] == 0 and r["weight"] == weight for r in ranks):
                    title_holder = uid
        short = ctx.WEIGHTS.get(weight, "") if weight else ""

        # Head to head
        h2h = ctx.q("SELECT * FROM fights WHERE guild_id = ? AND ((winner_id = ? AND loser_id = ?) OR (winner_id = ? AND loser_id = ?)) "
                    "ORDER BY id", (gid, a, b, b, a)) if a and b else []
        if fight:
            h2h = [f for f in h2h if f["id"] != fight["id"]]

        # Sportsbook
        odds = pools = None
        for bout in market_bouts:
            if {bout["fighter_a"], bout["fighter_b"]} == {a, b}:
                try:
                    live = ctx.live_odds(bout)
                    pool = ctx.fight_pools(bout["market_id"], bout["position"])
                    flip = bout["fighter_a"] != a
                    odds = (live["b"], live["a"]) if flip else (live["a"], live["b"])
                    pools = (pool["b"], pool["a"]) if flip else (pool["a"], pool["b"])
                except Exception:
                    pass
                break

        arch_a = arch_b = None
        if "get_archetype" in ctx.g:
            ka, kb = ctx.get_archetype(gid, a), ctx.get_archetype(gid, b)
            arch_a = ctx.ARCHETYPES[ka][1] if ka else None
            arch_b = ctx.ARCHETYPES[kb][1] if kb else None

        points = _comm_points(ctx, a, b, na, nb, sa, sb, h2h, title_holder, arch_a, arch_b, odds)
        if is_title and not title_holder:
            points.insert(0, "Title fight: the belt is on the line.")

        def last5(uid, s, side):
            if not s or not s.get("fights"):
                return '<p class="muted">No logged PFO fights yet.</p>'
            out = ""
            for f in list(reversed(s["fights"]))[:5]:
                if f["method"] == "NC":
                    r = "NC"
                elif f["method"] == "DRAW":
                    r = "D"
                else:
                    r = "W" if ctx.fight_is_win_for(f, uid) else "L"
                opp = f["loser_id"] if f["winner_id"] == uid else f["winner_id"]
                opp_name = clean_name(ctx, fighter_name(ctx, opp, f["loser_name"] if f["winner_id"] == uid else f["winner_name"]))
                how = method_short(ctx, f) if r not in ("D", "NC") else r
                cls = {"W": "W", "L": "L"}.get(r, "D")
                cells = [f'<span class="cp {cls}">{r}</span>', f'<span class="o">{esc(opp_name)}</span>', f'<span class="m">{esc(how)}</span>']
                if side == "b":
                    cells.reverse()
                out += f'<div class="ch">{"".join(cells)}</div>'
            return out

        def like(s, uid, ranks):
            try:
                match = ctx.fights_like(s, ctx.fighter_division(gid, uid, ranks), top=1) if s else []
                return f"{esc(match[0][0])} <span class='muted'>({match[0][1]}%)</span>" if match else "<span class='muted'>Not enough fights</span>"
            except Exception:
                return "<span class='muted'>–</span>"

        def nick(uid):
            try:
                c = ctx.get_cosmetics(gid, uid) if uid else {}
                return f'<div class="cnick">“{esc(c["nickname"])}”</div>' if c.get("nickname") else ""
            except Exception:
                return ""

        def column(uid, nm, s, ranks, arch, side):
            arch_html = f'<span class="carch">{esc(arch.upper())}</span>' if arch else ""
            return (f'<div class="ccol {side}"><div class="chead {side}">{avatar_html(ctx, uid, nm, "av cav")}'
                    f'<div><div class="cname d">{esc(nm.upper())}</div>{nick(uid)}{arch_html}</div></div>'
                    f'<span class="clab">LAST 5 · NEWEST FIRST</span><div class="chist">{last5(uid, s, side)}</div>'
                    f'<span class="clab">FIGHTS LIKE</span><div>{like(s, uid, ranks)}</div>'
                    f'<div class="clinks"><a href="/fighter/{uid}" target="_blank" rel="noopener">Profile</a>'
                    f'<a href="/fighter/{uid}#history" target="_blank" rel="noopener">Fight history</a>'
                    f'<a href="/cardimg/fighter/{uid}.png" target="_blank" rel="noopener">Fighter card</a></div></div>')

        def per(uid, key, fights_key="fights", fmt="{:.1f}"):
            t = strikes.get(uid)
            if not t or not t.get(fights_key):
                return "–"
            return fmt.format((t.get(key) or 0) / t[fights_key])

        def acc(uid, landed, thrown):
            t = strikes.get(uid)
            value = _comm_pct(t.get(landed) or 0, t.get(thrown) or 0) if t else None
            return f"{value}%" if value is not None else "–"

        def ctrl(uid):
            t = strikes.get(uid)
            if not t or not t.get("fights"):
                return "–"
            secs = round((t.get("control") or 0) / t["fights"])
            return f"{secs // 60}:{secs % 60:02d}"

        def tape_row(label, va, vb, better=None):
            ca = cb = bars = ""
            try:
                fa, fb = float(str(va).rstrip("%")), float(str(vb).rstrip("%"))
                if better and fa != fb:
                    if (fa > fb) == (better == "up"):
                        ca = " better"
                    else:
                        cb = " better"
                if better and fa + fb > 0:
                    pa = round(100 * fa / (fa + fb))
                    bars = f'<div class="cbars"><i class="ba" style="width:{pa}%"></i><i class="bb" style="width:{100 - pa}%"></i></div>'
            except (TypeError, ValueError):
                pass
            return (f'<div class="ctr"><span class="l{ca}">{esc(str(va))}</span><span class="c">{esc(label)}{bars}</span>'
                    f'<span class="r{cb}">{esc(str(vb))}</span></div>')

        def wb(s, key):
            return (s or {}).get("wins_by", {}).get(key, 0)

        tape = (f'<div class="ctape"><div class="ctr chr"><span class="l">{esc(na.upper())}</span><span class="c">TALE OF THE TAPE</span>'
                f'<span class="r">{esc(nb.upper())}</span></div>'
                + tape_row("RECORD", ctx.stats_record(sa) if sa else "0-0-0", ctx.stats_record(sb) if sb else "0-0-0")
                + tape_row(f"RANK{f' ({short})' if short else ''}", rank_text(ranks_a), rank_text(ranks_b))
                + tape_row("P4P", p4p(ranks_a), p4p(ranks_b))
                + tape_row("STREAK", (sa or {}).get("streak") or "–", (sb or {}).get("streak") or "–")
                + tape_row("KO / TKO WINS", wb(sa, "KO/TKO"), wb(sb, "KO/TKO"), "up")
                + tape_row("SUB WINS", wb(sa, "SUB"), wb(sb, "SUB"), "up")
                + tape_row("DECISION WINS", wb(sa, "DEC"), wb(sb, "DEC"), "up")
                + tape_row("FINISH RATE", f"{sa['finish_rate']}%" if sa and sa.get("finish_rate") is not None else "–",
                           f"{sb['finish_rate']}%" if sb and sb.get("finish_rate") is not None else "–", "up")
                + tape_row("TITLE FIGHT WINS", (sa or {}).get("title_wins", 0), (sb or {}).get("title_wins", 0), "up")
                + tape_row("SIG. STRIKES / FIGHT", per(a, "sig_landed"), per(b, "sig_landed"), "up")
                + tape_row("STRIKING ACCURACY", acc(a, "sig_landed", "sig_thrown"), acc(b, "sig_landed", "sig_thrown"), "up")
                + tape_row("TAKEDOWNS / FIGHT", per(a, "td_landed"), per(b, "td_landed"), "up")
                + tape_row("TAKEDOWN ACCURACY", acc(a, "td_landed", "td_attempted"), acc(b, "td_landed", "td_attempted"), "up")
                + tape_row("CONTROL TIME / FIGHT", ctrl(a), ctrl(b))
                + tape_row("KNOCKDOWNS / FIGHT", per(a, "knockdowns"), per(b, "knockdowns"), "up")
                + '<p class="cfoot">Strike numbers come from fights logged with /addstrikes.</p></div>')

        if h2h:
            h2h_html = "".join(
                f'<div>{esc(f["event"] or (f["fight_date"] or str(f["created_at"]))[:10])} · '
                + (f'{esc(f["method"].title() if f["method"] == "DRAW" else f["method"])}' if f["method"] in ("DRAW", "NC")
                   else f'{esc(clean_name(ctx, fighter_name(ctx, f["winner_id"])))} def. {esc(clean_name(ctx, fighter_name(ctx, f["loser_id"])))} · {esc(method_short(ctx, f))}')
                + ('' if not f["title_fight"] else ' · title fight') + '</div>' for f in h2h)
        else:
            h2h_html = '<p class="muted">They haven\'t fought before in PFO.</p>'

        if odds:
            ta, tb = pools or (0, 0)
            pa = round(100 * ta / (ta + tb)) if ta + tb else 50
            book = (f'<div class="codds d"><span class="ca">{odds[0]:.2f}</span><span class="cb">{odds[1]:.2f}</span></div>'
                    f'<div class="csplit"><i style="width:{pa}%"></i><i style="width:{100 - pa}%"></i></div>'
                    f'<div class="muted small">{pa}% / {100 - pa}% of {ta + tb:,} coins bet</div>')
        else:
            book = '<p class="muted">This fight isn\'t on the sportsbook.</p>'

        note = notes.get(pair_key)
        note_meta = ""
        if note and note["updated_at"]:
            note_meta = f'Last edited by {esc(player_name(ctx, note["updated_by"]))} {when_html(note["updated_at"])}'
        notes_box = (f'<textarea class="cnotes" data-cnote="{esc(pair_key)}" data-card="{notice["id"]}" maxlength="3000" rows="4" '
                     f'aria-label="Commentator notes for {esc(na)} vs {esc(nb)}" placeholder="Notes every commentator can see…">'
                     f'{esc(note["text"]) if note else ""}</textarea><span class="small muted" data-cnote-status>{note_meta or "Saves by itself as you type"}</span>')

        points_html = "".join(f"<li>{esc(p)}</li>" for p in points) or "<li>No standout facts found yet. Check the tape below.</li>"
        panel = (f'<div class="ctalk"><h3 class="d">🎙️ TALKING POINTS</h3><ul>{points_html}</ul></div>'
                 f'<div class="cgrid">{column(a, na, sa, ranks_a, arch_a, "a")}{tape}{column(b, nb, sb, ranks_b, arch_b, "b")}</div>'
                 f'<div class="cextra"><div class="cbox"><h3 class="d">HEAD TO HEAD</h3>{h2h_html}</div>'
                 f'<div class="cbox"><h3 class="d">SPORTSBOOK</h3>{book}</div>'
                 f'<div class="cbox"><h3 class="d">COMMENTATOR NOTES</h3>{notes_box}</div></div>'
                 f'<p class="clink"><a href="/compare?a={a}&amp;b={b}" target="_blank" rel="noopener">Open the full head-to-head page →</a></p>'
                 + (f'<div class="ctitlebar"><span class="muted small">{"This is marked as a title fight." if is_title else "Staff: mark this as a title fight so commentators know before the result."}</span>'
                    f'<button class="btn btn-sm {"btn-ghost" if is_title else "btn-gold"}" type="button" data-ctitle="{esc(pair_key)}" data-card="{notice["id"]}" '
                    f'data-on="{0 if is_title else 1}">{"REMOVE TITLE FIGHT" if is_title else "MARK AS TITLE FIGHT"}</button></div>'
                    if can_mark and on_main and not fight else ""))

        if cancelled:
            status = '<span class="cst cancel">CANCELLED</span>'
        elif fight:
            status = f'<span class="cst done">✓ {esc(clean_name(ctx, fighter_name(ctx, fight["winner_id"])) if fight["method"] not in ("DRAW", "NC") else "")} {esc(method_short(ctx, fight))}</span>'
        elif i == up_next:
            status = '<span class="cst now">● UP NEXT</span>'
        else:
            status = ""
        main = label == "MAIN EVENT"
        tags = (f'<span class="cw">{"MAIN EVENT · " if main else "CO-MAIN · " if label == "CO-MAIN EVENT" else ""}{esc(weight.upper() if weight else "")}</span>'
                + ('<span class="ctitle">TITLE FIGHT</span>' if is_title else "") + status)
        sub_a = f'{ctx.stats_record(sa) if sa else "0-0-0"} · {rank_text(ranks_a)}{f" {short}" if short and rank_text(ranks_a) != "–" else ""}'
        sub_b = f'{ctx.stats_record(sb) if sb else "0-0-0"} · {rank_text(ranks_b)}{f" {short}" if short and rank_text(ranks_b) != "–" else ""}'
        rows += (f'<div class="cbout{" main" if main else ""}{" next" if i == up_next else ""}{" cancelled" if cancelled else ""}"'
                 f'{" id=up-next" if i == up_next else ""}>'
                 f'<button class="cbout-h" type="button" aria-expanded="false">'
                 f'<span class="cnum d">{shown}</span>'
                 f'<span class="cside a">{avatar_html(ctx, a, na, "av")}<span class="cmin"><span class="cn d">{esc(na)}</span><span class="cs">{esc(sub_a)}</span></span></span>'
                 f'<span class="cvs">{tags}</span>'
                 f'<span class="cside b"><span class="cmin"><span class="cn d">{esc(nb)}</span><span class="cs">{esc(sub_b)}</span></span>{avatar_html(ctx, b, nb, "av")}</span>'
                 f'<span class="cchev" aria-hidden="true">▾</span></button>'
                 f'<div class="cpanel" hidden>{panel}</div></div>')

    options = "".join(
        f'<option value="{n["id"]}"{" selected" if n["id"] == notice["id"] else ""}>'
        f'{esc(row_get(n, "event") or ("Live Card" if n["kind"] == "live_card" else "Fight Night"))} · {esc(str(n["created_at"])[:10])}</option>'
        for n in notices)
    status = "FINISHED" if not pending else ("LIVE NOW" if started else "UP NEXT")
    extra = (f'<div class="evchips l-up">{chip("STATUS", esc(status), "red" if status == "LIVE NOW" else "gold")}'
             f'{venue_chip(row_get(notice, "venue"))}'
             f'{chip("FIGHTS", str(count))}{chip("RESULTS IN", f"{len(by_pair)}/{count - len(called_off)}")}</div>')
    body = page_hero("COMMENTARY DESK", name.upper(), "MIC", extra) + f"""
<div class="wrap">
  <section class="block ctools">
    <form method="get" action="/commentary" class="cpick"><label class="eyebrow-grey" for="cardpick">CARD</label>
      <select id="cardpick" name="card" onchange="this.form.submit()">{options}</select></form>
    <div class="btns"><button class="btn btn-ghost btn-sm" type="button" data-copen>OPEN ALL</button>
      {'<a class="btn btn-gold btn-sm" href="#up-next">JUMP TO THE FIGHT UP NEXT</a>' if up_next is not None else ''}</div>
  </section>
  <section class="block ccard" aria-label="The card, prelims first">{rows}</section>
  {overlay_controls(ctx, notice, layout, by_pair, called_off)}
  <p class="note">Only Helpers and above and the [COMMENTARY] role can see this page. Results show as they're logged; refresh for the latest.</p>
</div>"""
    return page(ctx, f"{name} · Commentary", "", body, f"Commentary desk for {name}.")


# ============================================================
# STREAM OVERLAYS  /overlay  (OBS browser source, 1920x1080)
#
# One link for OBS. It shows whatever staff pick on the commentary desk:
# lower third (red or blue corner), tale of the tape, the full card, the
# result, or nothing. Fights can be picked in any order. With "auto
# result" on, the result pops up by itself when it's logged.
# /overlay?only=card keeps the card on screen whatever is picked (for a
# scene of its own). Everything fills itself from the bot.
# ============================================================

OVERLAY_SHOWS = ("lt-a", "lt-b", "tt", "card", "result", "off")
_OVERLAY_CACHE = {}


def overlay_state(ctx):
    try:
        rows = ctx.q("SELECT * FROM overlay_state WHERE guild_id = ?", (ctx.gid,))
    except Exception:
        rows = []
    if rows:
        r = rows[0]
        return {"card_id": r["card_id"], "pair": r["pair"] or "", "show": r["show"] or "lt-a", "swap": bool(r["swap"]),
                "auto": bool(r["auto"]), "at": r["updated_at"] or 0}
    return {"card_id": None, "pair": "", "show": "lt-a", "swap": False, "auto": True, "at": 0}


def _ov_pair_key(a, b):
    return "-".join(str(x) for x in sorted((a or 0, b or 0)))


def overlay_card(ctx, card_id=None):
    """(notice, layout) for the card the overlay follows."""
    notice = None
    if card_id:
        found = ctx.q("SELECT * FROM card_notices WHERE guild_id = ? AND id = ?", (ctx.gid, card_id))
        notice = found[0] if found else None
    if notice is None:
        notice = live_notice(ctx)
    if notice is None:
        found = ctx.q("SELECT * FROM card_notices WHERE guild_id = ? ORDER BY id DESC LIMIT 1", (ctx.gid,))
        notice = found[0] if found else None
    return notice, (list(ctx.notice_layout(notice)) if notice else [])


def overlay_payload(ctx):
    """Everything the overlay draws, as JSON. Cached for a couple of seconds."""
    state = overlay_state(ctx)
    key = (ctx.gid, state["at"])
    hit = _OVERLAY_CACHE.get(ctx.gid)
    if hit and hit[0] == key and time.time() - hit[1] < 2.5:
        return hit[2]
    gid = ctx.gid
    notice, layout = overlay_card(ctx, state["card_id"])
    out = {"show": state["show"], "auto": state["auto"], "swap": state["swap"], "event": "", "venue": "", "fight_no": 0,
           "total": 0, "now": None, "card": []}
    if not notice or not layout:
        _OVERLAY_CACHE[gid] = (key, time.time(), out)
        return out
    out["event"] = row_get(notice, "event") or ("Live Card" if notice["kind"] == "live_card" else "Fight Night")
    out["venue"] = row_get(notice, "venue") or ""
    out["card_id"] = notice["id"]
    called_off = card_cancelled(ctx, notice)
    logged, _ = ctx.notice_fights(gid, notice) if getattr(ctx, "notice_fights", None) else ([], len(layout))
    by_pair = {}
    for f in logged:
        by_pair.setdefault(frozenset((f["winner_id"], f["loser_id"])), f)
    count = len(layout)
    pending = [i for i, (a, b, _) in enumerate(layout) if frozenset((a, b)) not in by_pair and frozenset((a, b)) not in called_off]
    keys = [_ov_pair_key(a, b) for a, b, _ in layout]
    now_i = keys.index(state["pair"]) if state["pair"] in keys else (pending[-1] if pending else 0)
    try:
        titles = {r["pair"] for r in ctx.q("SELECT pair FROM commentary_titles WHERE guild_id = ? AND card_id = ?", (gid, notice["id"]))}
    except Exception:
        titles = set()

    # Sportsbook odds for the card
    odds_by_pair = {}
    try:
        for m in ctx.q("SELECT * FROM bet_markets WHERE guild_id = ? ORDER BY (status = 'open') DESC, id DESC LIMIT 6", (gid,)):
            for bout in ctx.market_bouts(m["id"]):
                pair = frozenset((bout["fighter_a"], bout["fighter_b"]))
                if pair in odds_by_pair:
                    continue
                try:
                    live = ctx.live_odds(bout)
                    odds_by_pair[pair] = {bout["fighter_a"]: live["a"], bout["fighter_b"]: live["b"]}
                except Exception:
                    pass
    except Exception:
        pass

    cache = {}

    def odds_of(pair, uid):
        value = odds_by_pair.get(pair, {}).get(uid)
        return f"{value:.2f}" if value else ""

    # The card, main event first
    for i, (a, b, spot) in enumerate(layout):
        label = spot_label(spot)
        pair = frozenset((a, b))
        fight = by_pair.get(pair)
        sa, sb = stats_for(ctx, a, cache), stats_for(ctx, b, cache)
        res_side = res_text = ""
        if fight:
            if fight["method"] in ("DRAW", "NC"):
                res_text = method_short(ctx, fight)
            else:
                res_side = "a" if fight["winner_id"] == a else "b"
                res_text = method_short(ctx, fight).replace(" · ", " ").replace("KO/TKO", "KO").replace("DECISION", "DEC")
        out["card"].append({
            "a": clean_name(ctx, fighter_name(ctx, a)), "b": clean_name(ctx, fighter_name(ctx, b)),
            "ar": ctx.stats_record(sa) if sa else "0-0-0", "br": ctx.stats_record(sb) if sb else "0-0-0",
            "oa": odds_of(pair, a), "ob": odds_of(pair, b),
            "sec": "MAIN CARD" if label in ("MAIN EVENT", "CO-MAIN EVENT", "MAIN CARD") else label,
            "now": i == now_i, "done": bool(fight), "cancelled": pair in called_off and not fight,
            "res_side": res_side, "res": res_text, "pair": keys[i],
        })

    # The fight on now, in detail
    a, b, spot = layout[now_i]
    label = spot_label(spot)
    pair = frozenset((a, b))
    ranks_a = ctx.get_user_rankings(gid, a) if a else []
    ranks_b = ctx.get_user_rankings(gid, b) if b else []
    weight = None
    try:
        weight = ctx.fighter_division(gid, a, ranks_a) or ctx.fighter_division(gid, b, ranks_b)
    except Exception:
        pass
    short = ctx.WEIGHTS.get(weight, "") if weight else ""
    is_title = label in ("MAIN EVENT", "CO-MAIN EVENT", "MAIN CARD") and keys[now_i] in titles
    try:
        strikes = ctx.fight_stat_totals(gid)
    except Exception:
        strikes = {}

    def fighter(uid, ranks, odds):
        s = stats_for(ctx, uid, cache) or {}
        bits = []
        div = [r for r in ranks if r["weight"] == weight] if weight else []
        if div:
            bits.append(("C " if div[0]["rank"] == 0 else f"#{div[0]['rank']} ") + short)
        p4p = [r for r in ranks if r["weight"] == ctx.P4P_WEIGHT]
        if p4p:
            bits.append(f"#{p4p[0]['rank']} P4P")
        champ = bool(div and div[0]["rank"] == 0)
        arch = ""
        if "get_archetype" in ctx.g and uid:
            k = ctx.get_archetype(gid, uid)
            arch = ctx.ARCHETYPES[k][1] if k else ""
        strip = []
        if "get_profile_titles" in ctx.g and uid:
            try:
                strip += [f"★ {name.upper()}" for name, _ in ctx.get_profile_titles(gid, uid)]
            except Exception:
                pass
        if champ:
            strip.insert(0, f"★ {(weight or '').upper()} CHAMPION")
        total = s.get("wins", 0) + s.get("losses", 0) + s.get("draws", 0)
        if total == 0:
            strip.append("PFO DEBUT")
        if s.get("finish_rate") is not None and s.get("wins"):
            strip.append(f"{s['finish_rate']}% FINISH RATE")
        ko, sub = s.get("wins_by", {}).get("KO/TKO", 0), s.get("wins_by", {}).get("SUB", 0)
        if ko:
            strip.append(f"{ko} KO WIN{'S' if ko != 1 else ''}")
        if sub:
            strip.append(f"{sub} SUB WIN{'S' if sub != 1 else ''}")
        t = strikes.get(uid) or {}
        n = t.get("fights") or 0
        last = []
        for f in list(reversed(s.get("fights") or []))[:3]:
            if f["method"] in ("DRAW", "NC"):
                last.append("D")
            else:
                last.append("W" if ctx.fight_is_win_for(f, uid) else "L")
        return {
            "name": clean_name(ctx, fighter_name(ctx, uid)), "record": ctx.stats_record(s) if s else "0-0-0",
            "ranks": " · ".join(bits) or ("CHAMPION" if champ else "UNRANKED"), "arch": arch, "streak": s.get("streak") or "",
            "odds": odds, "strip": "   ·   ".join(strip[:4]), "avatar": avatar_url(ctx, uid, 256) or "",
            "last": " ".join(last),
            "tape": {
                "odds": odds or "–",
                "streak": s.get("streak") or "–",
                "finish": f"{s['finish_rate']}%" if s.get("finish_rate") is not None else "–",
                "ko": str(ko),
                "acc": f"{round(100 * (t.get('sig_landed') or 0) / t['sig_thrown'])}%" if t.get("sig_thrown") else "–",
                "td": f"{(t.get('td_landed') or 0) / n:.1f}" if n else "–",
            },
        }

    fa, fb = fighter(a, ranks_a, odds_of(pair, a)), fighter(b, ranks_b, odds_of(pair, b))
    fight = by_pair.get(pair)
    h2h = ctx.q("SELECT id, winner_id, method FROM fights WHERE guild_id = ? AND ((winner_id = ? AND loser_id = ?) OR (winner_id = ? AND loser_id = ?))",
                (gid, a, b, b, a)) if a and b else []
    if fight:
        h2h = [f for f in h2h if f["id"] != fight["id"]]
    wins_a = sum(1 for f in h2h if f["winner_id"] == a and f["method"] not in ("DRAW", "NC"))
    wins_b = sum(1 for f in h2h if f["winner_id"] == b and f["method"] not in ("DRAW", "NC"))
    result = None
    if fight:
        if fight["method"] in ("DRAW", "NC"):
            result = {"id": fight["id"], "side": "", "name": "DRAW" if fight["method"] == "DRAW" else "NO CONTEST",
                      "how": method_short(ctx, fight), "chips": []}
        else:
            side = "a" if fight["winner_id"] == a else "b"
            ws = stats_for(ctx, fight["winner_id"], cache) or {}
            how = method_short(ctx, fight).replace("KO/TKO", "KO / TKO").replace(" · R", " · ROUND ")
            chips = [f"NOW {ctx.stats_record(ws)}" if ws else ""]
            if ws.get("streak", "").startswith("W"):
                chips.append(f"{ws['streak']} STREAK")
            if fight["title_fight"] and weight:
                chips.append(f"{weight.upper()} CHAMPION")
            result = {"id": fight["id"], "side": side, "name": (fa if side == "a" else fb)["name"], "how": how, "chips": [c for c in chips if c]}
    out["fight_no"] = count - now_i
    out["total"] = count
    out["now"] = {
        "pair": keys[now_i], "label": label, "main": label == "MAIN EVENT", "weight": (weight or "").upper(), "title": is_title,
        "a": fa, "b": fb, "h2h": (f"{wins_a}-{wins_b}" if h2h else ""), "result": result,
    }
    _OVERLAY_CACHE[gid] = (key, time.time(), out)
    return out


def overlay_controls(ctx, notice, layout, by_pair, called_off):
    """The overlay control panel on the commentary desk."""
    state = overlay_state(ctx)
    keys = [_ov_pair_key(a, b) for a, b, _ in layout]
    pending = [i for i, (a, b, _) in enumerate(layout) if frozenset((a, b)) not in by_pair and frozenset((a, b)) not in called_off]
    same_card = state["card_id"] == notice["id"]
    now_key = state["pair"] if same_card and state["pair"] in keys else (keys[pending[-1]] if pending else (keys[0] if keys else ""))
    if not same_card and state["card_id"]:
        now_key = ""
    rows = ""
    for shown, i in enumerate(reversed(range(len(layout))), 1):
        a, b, _ = layout[i]
        na, nb = clean_name(ctx, fighter_name(ctx, a)), clean_name(ctx, fighter_name(ctx, b))
        pair = frozenset((a, b))
        note = "result logged" if pair in by_pair else ("cancelled" if pair in called_off else "")
        on = keys[i] == now_key
        rows += (f'<div class="ovf{" on" if on else ""}{" done" if note else ""}"><span class="ovn d">{shown}</span>'
                 f'<span class="ovm">{esc(na)} vs {esc(nb)}{f"<small>{note}</small>" if note else ""}</span>'
                 f'<button class="btn btn-sm {"btn-gold" if on else "btn-ghost"}" type="button" data-ovnow="{esc(keys[i])}" data-card="{notice["id"]}">'
                 f'{"NOW" if on else "SET AS NOW"}</button></div>')
    shows = [("lt-a", "Lower third · red"), ("lt-b", "Lower third · blue"), ("tt", "Tale of the Tape"), ("card", "Full card"),
             ("result", "Result"), ("off", "Hide all")]
    show_btns = "".join(f'<button class="btn btn-sm {"btn-gold" if state["show"] == k else "btn-ghost"}" type="button" data-ovshow="{k}" '
                        f'data-card="{notice["id"]}">{esc(t)}</button>' for k, t in shows)
    other = ('<p class="small muted">The overlay is following a different card. Press SET AS NOW on a fight here to switch it to this one.</p>'
             if state["card_id"] and not same_card else "")
    base = (SITE_URL or "").rstrip("/")
    link = f"{base}/overlay" if base else "/overlay"
    return f"""
  <section class="block ovctl" id="overlay">
    <div class="cm-sec"><h2 class="d">STREAM OVERLAY</h2><span></span></div>
    <p class="small muted">Add <code class="ovlink">{esc(link)}</code> to OBS as a Browser source (1920×1080). It shows what you pick here,
      straight away. <code class="ovlink">{esc(link)}?only=card</code> always shows the card.</p>
    {other}
    <div class="ovgrid">
      <div><span class="eyebrow-grey">THE CARD · PICK WHAT'S ON NOW, IN ANY ORDER</span><div class="ovlist">{rows}</div></div>
      <div><span class="eyebrow-grey">SHOW ON STREAM</span><div class="ovshow">{show_btns}</div>
        <label class="ovtog"><input type="checkbox" data-ovopt="auto" data-card="{notice["id"]}"{" checked" if state["auto"] else ""}> Auto: show the result when it's logged</label>
        <label class="ovtog"><input type="checkbox" data-ovopt="swap" data-card="{notice["id"]}"{" checked" if state["swap"] else ""}> Swap red and blue corners</label>
        <p class="small muted">SET AS NOW only changes what the overlay shows. Results are still logged the normal way.</p>
      </div>
    </div>
  </section>"""


OVERLAY_CSS = """
.ovctl code.ovlink{font:600 12px ui-monospace,Menlo,monospace;background:rgba(127,127,127,.14);padding:2px 6px;border-radius:6px;overflow-wrap:anywhere}
.ovgrid{display:grid;grid-template-columns:1.4fr 1fr;gap:20px;margin-top:12px}
@media (max-width:760px){.ovgrid{grid-template-columns:1fr}}
.ovlist{display:flex;flex-direction:column;gap:8px;margin-top:8px}
.ovf{display:flex;align-items:center;gap:10px;padding:9px 12px;border:1px solid var(--line2,#24242A);border-radius:10px}
.ovf.on{border-color:var(--gold,#C9A24A);background:rgba(201,162,74,.10)}
.ovf.done .ovm{opacity:.6}
.ovn{width:26px;color:var(--muted,#9a9aa5);font-weight:800}
.ovm{flex:1;min-width:0;font-weight:600;font-size:14px}
.ovm small{display:block;color:var(--muted,#9a9aa5);font-size:12px;margin-top:2px}
.ovshow{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:8px 0 12px}
.ovtog{display:flex;align-items:center;gap:10px;font-size:14px;font-weight:600;margin:8px 0}
.ovtog input{width:18px;height:18px;accent-color:#C9A24A}
"""

OVERLAY_CTRL_JS = r"""
(function () {
  function send(data, done) {
    P.post('/api/overlay/set', data).then(function (d) {
      if (!d || !d.ok) { P.toast((d && d.error) || 'Could not change the overlay.'); return; }
      P.toast(d.message || 'Overlay updated');
      if (done) done();
    });
  }
  document.addEventListener('click', function (e) {
    var t = e.target.closest('[data-ovnow]');
    if (t) {
      send({ card_id: t.getAttribute('data-card'), pair: t.getAttribute('data-ovnow') }, function () {
        document.querySelectorAll('[data-ovnow]').forEach(function (b) {
          var on = b === t;
          b.textContent = on ? 'NOW' : 'SET AS NOW';
          b.classList.toggle('btn-gold', on); b.classList.toggle('btn-ghost', !on);
          b.closest('.ovf').classList.toggle('on', on);
        });
      });
      return;
    }
    t = e.target.closest('[data-ovshow]');
    if (t) {
      send({ card_id: t.getAttribute('data-card'), show: t.getAttribute('data-ovshow') }, function () {
        document.querySelectorAll('[data-ovshow]').forEach(function (b) {
          var on = b === t;
          b.classList.toggle('btn-gold', on); b.classList.toggle('btn-ghost', !on);
        });
      });
    }
  });
  document.addEventListener('change', function (e) {
    var t = e.target.closest('[data-ovopt]');
    if (!t) return;
    var data = { card_id: t.getAttribute('data-card') };
    data[t.getAttribute('data-ovopt')] = t.checked;
    send(data);
  });
})();
"""

OVERLAY_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>PFO Overlay</title>
<meta name="robots" content="noindex">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Barlow+Condensed:ital,wght@0,600;0,700;0,800;1,800&family=Inter:wght@500;600;700;800&display=swap" rel="stylesheet">
<style>
:root{--gold:#C9A24A;--gold2:#E9C878;--red:#E5484D;--blue:#3E8BFF;--panel:rgba(10,10,14,.92);--line:rgba(201,162,74,.35);--muted:#a3a6b0}
*{box-sizing:border-box;margin:0;padding:0}
html,body{background:transparent;overflow:hidden}
body{width:1920px;height:1080px;position:relative;font-family:Inter,sans-serif;color:#fff}
.ov{position:absolute;inset:0;display:none}.ov.on{display:block}
.logo{width:58px;height:58px;border-radius:50%;background:#050505 center/cover no-repeat;border:3px solid var(--gold);display:grid;place-items:center;font:800 italic 20px "Barlow Condensed";color:#fff}
.bug{position:absolute;right:48px;top:40px;display:flex;align-items:center;gap:14px;background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:10px 18px 10px 10px}
.bug .t{font:800 30px/1 "Barlow Condensed";letter-spacing:.04em;text-transform:uppercase}
.bug .s{font:700 15px Inter;color:var(--gold2);letter-spacing:.14em;margin-top:4px}
.live{display:inline-flex;align-items:center;gap:7px;background:#E5484D;color:#fff;font:800 14px Inter;letter-spacing:.12em;padding:4px 9px;border-radius:6px}
.live i{width:8px;height:8px;border-radius:50%;background:#fff;animation:blink 1.2s infinite}
@keyframes blink{50%{opacity:.25}}
.lt{position:absolute;left:90px;bottom:110px;display:flex;align-items:stretch;filter:drop-shadow(0 18px 40px rgba(0,0,0,.6))}
.lt .corner{width:22px;background:linear-gradient(var(--red),#8f1d22)}
.lt.blue .corner{background:linear-gradient(var(--blue),#1f4f9c)}
.lt .av{width:150px;background:#111 center/cover no-repeat;border-right:2px solid var(--line)}
.lt .main{background:var(--panel);padding:20px 34px 18px 28px;min-width:760px;border-top:1px solid var(--line)}
.lt .tag{font:800 16px Inter;letter-spacing:.2em;color:var(--gold2)}
.lt .name{font:800 italic 96px/0.95 "Barlow Condensed";text-transform:uppercase;letter-spacing:.01em;margin:4px 0 6px;white-space:nowrap}
.lt .meta{display:flex;gap:26px;font:700 26px "Barlow Condensed";letter-spacing:.04em;color:#dfe1e6;text-transform:uppercase}
.lt .meta b{color:var(--gold2)}
.lt .side{background:linear-gradient(135deg,#1a1408,#0b0906);border-left:2px solid var(--gold);padding:22px 30px;display:flex;flex-direction:column;justify-content:center;align-items:center;min-width:190px}
.lt .side .o{font:800 64px/1 "Barlow Condensed";color:var(--gold2)}
.lt .side .l{font:800 14px Inter;letter-spacing:.2em;color:var(--muted);margin-top:6px}
.lt .strip{position:absolute;left:22px;right:0;bottom:-34px;height:34px;background:var(--gold);color:#111;display:flex;align-items:center;padding:0 24px;font:800 16px Inter;letter-spacing:.12em;white-space:pre;overflow:hidden}
.tt{position:absolute;inset:0;background:radial-gradient(ellipse at 50% 40%,rgba(10,10,14,.80),rgba(5,5,8,.95))}
.tt .head{position:absolute;top:62px;left:0;right:0;text-align:center}
.tt .kick{font:800 18px Inter;letter-spacing:.32em;color:var(--gold2)}
.tt .title{font:800 italic 74px/1 "Barlow Condensed";text-transform:uppercase;margin-top:6px}
.tt .belt{display:inline-block;margin-top:12px;padding:6px 16px;border:2px solid var(--gold);border-radius:999px;font:800 16px Inter;letter-spacing:.2em;color:var(--gold2)}
.tt .fighters{position:absolute;top:260px;left:110px;right:110px;display:grid;grid-template-columns:1fr 720px 1fr;align-items:start}
.ft{text-align:center}
.ft .av{width:250px;height:250px;margin:0 auto 22px;border-radius:50%;background:#333 center/cover no-repeat;box-shadow:0 0 0 8px #0a0a0e,0 0 0 14px var(--red)}
.ft.b .av{box-shadow:0 0 0 8px #0a0a0e,0 0 0 14px var(--blue)}
.ft .n{font:800 italic 60px/0.95 "Barlow Condensed";text-transform:uppercase}
.ft .r{font:700 30px "Barlow Condensed";color:var(--gold2);margin-top:6px;letter-spacing:.04em}
.ft .rk{font:700 18px Inter;color:#cfd2da;margin-top:8px;letter-spacing:.08em;text-transform:uppercase}
.rows{margin-top:24px}
.row{display:grid;grid-template-columns:1fr 260px 1fr;align-items:center;height:64px;border-bottom:1px solid rgba(255,255,255,.08)}
.row .v{font:800 38px "Barlow Condensed"}.row .v.l{text-align:right;padding-right:26px}.row .v.r{text-align:left;padding-left:26px}
.row .v.win{color:var(--gold2)}
.row .k{text-align:center;font:800 16px Inter;letter-spacing:.18em;color:var(--muted)}
.tt .foot{position:absolute;left:0;right:0;bottom:56px;display:flex;justify-content:center;gap:40px;font:800 22px Inter;letter-spacing:.14em;color:#d8dbe2}
.tt .foot b{color:var(--gold2)}
.fc{position:absolute;right:60px;top:150px;width:640px;max-height:860px;background:var(--panel);border:1px solid var(--line);border-radius:18px;overflow:hidden;filter:drop-shadow(0 20px 50px rgba(0,0,0,.6))}
.fc .top{padding:24px 28px 18px;background:linear-gradient(135deg,#1a1408,#0a0a0e);border-bottom:2px solid var(--gold)}
.fc .top .e{font:800 italic 52px/1 "Barlow Condensed";text-transform:uppercase}
.fc .top .d{font:700 16px Inter;letter-spacing:.16em;color:var(--gold2);margin-top:6px;text-transform:uppercase}
.fc .sec{font:800 15px Inter;letter-spacing:.24em;color:var(--muted);padding:14px 28px 4px}
.bout{display:grid;grid-template-columns:1fr 64px 1fr;align-items:center;padding:10px 28px;border-bottom:1px solid rgba(255,255,255,.06)}
.bout .a,.bout .b{font:800 28px/1.05 "Barlow Condensed";text-transform:uppercase}
.bout .b{text-align:right}
.bout small{display:block;font:700 15px Inter;color:var(--muted);letter-spacing:.06em;text-transform:none;margin-top:3px}
.bout .vs{text-align:center;font:800 16px Inter;color:var(--gold2)}
.bout.now{background:linear-gradient(90deg,rgba(201,162,74,.22),transparent);border-left:5px solid var(--gold)}
.bout.done{opacity:.55}.bout.cancelled{opacity:.35;text-decoration:line-through}
.bout .res{display:block;font:800 14px Inter;color:#3DD68C;letter-spacing:.1em;margin-top:3px}
.rs{position:absolute;left:50%;bottom:110px;transform:translateX(-50%);width:1240px;text-align:center}
.rs .w{font:800 22px Inter;letter-spacing:.4em;color:var(--gold2)}
.rs .box{margin-top:14px;background:var(--panel);border:2px solid var(--gold);border-radius:20px;padding:26px 40px 30px;position:relative;overflow:hidden;box-shadow:0 0 80px rgba(201,162,74,.25)}
.rs .box::before{content:"";position:absolute;inset:0;background:linear-gradient(115deg,transparent 30%,rgba(233,200,120,.18) 50%,transparent 70%);transform:translateX(-100%);animation:shine 2.6s 1s ease-out infinite}
@keyframes shine{to{transform:translateX(100%)}}
.rs .n{font:800 italic 120px/0.95 "Barlow Condensed";text-transform:uppercase}
.rs .how{font:800 46px "Barlow Condensed";color:var(--gold2);letter-spacing:.06em;margin-top:6px}
.rs .chips{display:flex;justify-content:center;gap:14px;margin-top:18px}
.rs .chip{font:800 18px Inter;letter-spacing:.1em;padding:9px 16px;border-radius:10px;background:#15151b;border:1px solid rgba(255,255,255,.12)}
.rs .chip.g{border-color:var(--gold);color:var(--gold2)}
.anim .lt{animation:ltIn .8s cubic-bezier(.2,.8,.2,1) both}.anim .lt .strip{animation:fadeUp .5s .6s both}
@keyframes ltIn{from{transform:translateX(-120%);opacity:0}}
@keyframes fadeUp{from{transform:translateY(20px);opacity:0}}
.anim .tt{animation:fade .5s both}.anim .tt .ft.a{animation:slideL .7s .2s both}.anim .tt .ft.b{animation:slideR .7s .2s both}
.anim .tt .row{animation:fadeUp .4s both}
.anim .tt .row:nth-child(2){animation-delay:.1s}.anim .tt .row:nth-child(3){animation-delay:.2s}.anim .tt .row:nth-child(4){animation-delay:.3s}.anim .tt .row:nth-child(5){animation-delay:.4s}.anim .tt .row:nth-child(6){animation-delay:.5s}
@keyframes slideL{from{transform:translateX(-80px);opacity:0}}
@keyframes slideR{from{transform:translateX(80px);opacity:0}}
@keyframes fade{from{opacity:0}}
.anim .fc{animation:slideR .7s cubic-bezier(.2,.8,.2,1) both}
.anim .rs{animation:pop .7s cubic-bezier(.2,1.4,.4,1) both}
@keyframes pop{from{transform:translateX(-50%) scale(.6);opacity:0}}
.anim .bug{animation:fade .6s both}
</style></head>
<body>
<div class="ov" data-k="lt"><div class="bug"><div class="logo" style="background-image:url('__LOGO__')"></div><div><div class="t" data-ev></div><div class="s"><span class="live"><i></i>LIVE</span>&nbsp; <span data-fno></span></div></div></div>
  <div class="lt" id="lt"><div class="corner"></div><div class="av" id="ltAv"></div><div class="main"><div class="tag" id="ltTag"></div><div class="name" id="ltName"></div><div class="meta" id="ltMeta"></div></div>
  <div class="side" id="ltSide"><div class="o" id="ltOdds"></div><div class="l">ODDS</div></div><div class="strip" id="ltStrip"></div></div></div>
<div class="ov" data-k="tt"><div class="tt"><div class="head"><div class="kick" id="ttKick"></div><div class="title" id="ttTitle"></div><div class="belt" id="ttBelt"></div></div>
  <div class="fighters"><div class="ft a"><div class="av" id="ttAav"></div><div class="n" id="ttA"></div><div class="r" id="ttAr"></div><div class="rk" id="ttAk"></div></div>
  <div class="rows" id="ttRows"></div>
  <div class="ft b"><div class="av" id="ttBav"></div><div class="n" id="ttB"></div><div class="r" id="ttBr"></div><div class="rk" id="ttBk"></div></div></div>
  <div class="foot" id="ttFoot"></div></div></div>
<div class="ov" data-k="card"><div class="bug" style="left:48px;right:auto"><div class="logo" style="background-image:url('__LOGO__')"></div><div><div class="t" data-ev></div><div class="s"><span class="live"><i></i>LIVE</span></div></div></div>
  <div class="fc"><div class="top"><div class="e" data-ev></div><div class="d" id="fcVenue"></div></div><div id="fcList"></div></div></div>
<div class="ov" data-k="result"><div class="bug"><div class="logo" style="background-image:url('__LOGO__')"></div><div><div class="t" data-ev></div><div class="s"><span class="live"><i></i>LIVE</span>&nbsp; <span data-fno></span></div></div></div>
  <div class="rs"><div class="w">★ WINNER ★</div><div class="box"><div class="n" id="rsName"></div><div class="how" id="rsHow"></div><div class="chips" id="rsChips"></div></div></div></div>
<script>
(function(){
var only=new URLSearchParams(location.search).get('only');
var cur=null,lastSig='',seenResult=null,popUntil=0,first=true;
function $(id){return document.getElementById(id)}
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function bg(el,url){el.style.backgroundImage=url?'url("'+url+'")':'none'}
function anim(){document.body.classList.remove('anim');void document.body.offsetWidth;document.body.classList.add('anim')}
function showOv(k){document.querySelectorAll('.ov').forEach(function(o){o.classList.toggle('on',o.getAttribute('data-k')===k)})}
function draw(d){
  document.querySelectorAll('[data-ev]').forEach(function(e){e.textContent=d.event||''});
  document.querySelectorAll('[data-fno]').forEach(function(e){e.textContent=d.total?('FIGHT '+d.fight_no+' OF '+d.total):''});
  $('fcVenue').textContent=d.venue?('📍 '+d.venue):'';
  var h='',sec='';
  (d.card||[]).forEach(function(x){
    if(x.sec!==sec){sec=x.sec;h+='<div class="sec">'+esc(sec)+'</div>'}
    function side(n,r,o,won){return esc(n)+(won?'<span class="res">✓ '+esc(x.res)+'</span>':'<small>'+esc(r)+(o?' · '+esc(o):'')+'</small>')}
    h+='<div class="bout'+(x.now?' now':'')+(x.done&&!x.now?' done':'')+(x.cancelled?' cancelled':'')+'"><div class="a">'+side(x.a,x.ar,x.oa,x.res_side==='a')+'</div><div class="vs">'+(x.now?'NOW':(x.done&&!x.res_side?esc(x.res):'VS'))+'</div><div class="b">'+side(x.b,x.br,x.ob,x.res_side==='b')+'</div></div>';
  });
  $('fcList').innerHTML=h;
  var n=d.now; if(!n) return;
  var A=d.swap?n.b:n.a,B=d.swap?n.a:n.b;
  var blue=d.show==='lt-b',f=blue?B:A;
  $('lt').classList.toggle('blue',blue);bg($('ltAv'),f.avatar);$('ltAv').style.display=f.avatar?'block':'none';
  $('ltTag').textContent=(blue?'BLUE':'RED')+' CORNER'+(n.weight?' · '+n.weight:'')+(n.title?' · TITLE FIGHT':'');
  $('ltName').textContent=f.name;
  $('ltMeta').innerHTML='<span><b>'+esc(f.record)+'</b></span><span>'+esc(f.ranks)+'</span>'+(f.arch?'<span>'+esc(f.arch)+'</span>':'')+(f.streak?'<span>'+esc(f.streak)+' streak</span>':'');
  $('ltOdds').textContent=f.odds;$('ltSide').style.display=f.odds?'flex':'none';
  $('ltStrip').textContent=f.strip;$('ltStrip').style.display=f.strip?'flex':'none';
  $('ttKick').textContent='UP NEXT'+(n.main?' · MAIN EVENT':n.label==='CO-MAIN EVENT'?' · CO-MAIN EVENT':'');
  function last(nm){var p=nm.split(' ');return p[p.length-1]}
  $('ttTitle').textContent=(d.event?d.event+': ':'')+last(A.name)+' vs '+last(B.name);
  $('ttBelt').style.display=n.title?'inline-block':'none';$('ttBelt').textContent='★ '+(n.weight||'')+' TITLE ★';
  bg($('ttAav'),A.avatar);bg($('ttBav'),B.avatar);
  $('ttA').textContent=A.name;$('ttAr').textContent=A.record;$('ttAk').textContent=A.ranks;
  $('ttB').textContent=B.name;$('ttBr').textContent=B.record;$('ttBk').textContent=B.ranks;
  var rows=[['ODDS','odds','down'],['STREAK','streak',''],['FINISH RATE','finish','up'],['KO WINS','ko','up'],['STRIKE ACC.','acc','up'],['TAKEDOWNS','td','up']];
  $('ttRows').innerHTML=rows.map(function(r){var va=A.tape[r[1]],vb=B.tape[r[1]],fa=parseFloat(va),fb=parseFloat(vb),ca='',cb='';
    if(r[2]&&!isNaN(fa)&&!isNaN(fb)&&fa!==fb){if((fa>fb)===(r[2]==='up'))ca=' win';else cb=' win'}
    return '<div class="row"><div class="v l'+ca+'">'+esc(va)+'</div><div class="k">'+r[0]+'</div><div class="v r'+cb+'">'+esc(vb)+'</div></div>'}).join('');
  var foot=[];if(A.last)foot.push('LAST 3 &nbsp;<b>'+esc(A.last)+'</b>');if(n.h2h)foot.push('HEAD TO HEAD &nbsp;<b>'+esc(d.swap?n.h2h.split('-').reverse().join('-'):n.h2h)+'</b>');if(B.last)foot.push('LAST 3 &nbsp;<b>'+esc(B.last)+'</b>');
  $('ttFoot').innerHTML=foot.join('<span>·</span>');
  var r=n.result;
  if(r){$('rsName').textContent=r.name;$('rsHow').textContent=r.how;$('rsChips').innerHTML=r.chips.map(function(c,i){return '<span class="chip'+(i!==1?' g':'')+'">'+esc(c)+'</span>'}).join('')}
}
var lastPair=null;
function want(d){
  if(only) return only;
  var r=d.now&&d.now.result,pair=d.now?d.now.pair:'';
  if(pair!==lastPair){lastPair=pair;seenResult=r?r.id:0;popUntil=0}
  else if(r&&r.id!==seenResult){seenResult=r.id;if(d.auto)popUntil=Date.now()+20000}
  if(Date.now()<popUntil) return 'result';
  if(d.show==='result') return r?'result':'off';
  if(d.show==='lt-a'||d.show==='lt-b') return 'lt';
  return d.show;
}
function tick(){
  fetch('/api/overlay/state',{cache:'no-store'}).then(function(r){return r.json()}).then(function(d){
    if(!d||!d.ok) return;
    draw(d);
    var k=want(d),sig=k+'|'+(d.now?d.now.pair:'')+'|'+d.show+'|'+d.swap;
    if(sig!==lastSig){lastSig=sig;showOv(k);anim()}
  }).catch(function(){});
}
tick();setInterval(tick,1500);
})();
</script></body></html>"""


# ============================================================
# HEAD TO HEAD  /compare?a=ID&b=ID
# ============================================================

def compare_options(ctx, selected):
    people = sorted(((fighter_name(ctx, uid), uid) for uid in all_fighter_ids(ctx)), key=lambda item: item[0].lower())
    return "".join(f'<option value="{uid}"{" selected" if uid == selected else ""}>{esc(n)}</option>' for n, uid in people)


def compare_numbers(ctx, user_id, totals):
    stats = stats_for(ctx, user_id) or {}
    fights = stats.get("wins", 0) + stats.get("losses", 0) + stats.get("draws", 0)
    ranks = [r["rank"] for r in ctx.get_user_rankings(ctx.gid, user_id) if r["weight"] != ctx.P4P_WEIGHT]
    total = totals.get(user_id) or {}
    wins_by = stats.get("wins_by", {})

    def acc(a, b):
        return round(100 * a / b) if b else None

    return {
        "record": ctx.stats_record(stats) if stats else "0-0-0",
        "Fights": fights,
        "Win rate": round(100 * stats.get("wins", 0) / fights) if fights else None,
        "Finish rate": stats.get("finish_rate"),
        "KO / TKO wins": wins_by.get("KO/TKO", 0),
        "Submission wins": wins_by.get("SUB", 0),
        "Decision wins": wins_by.get("DEC", 0),
        "Title fight wins": stats.get("title_wins", 0),
        "Streak": stats.get("streak") or "–",
        "Best rank": min(ranks) if ranks else None,
        "Sig. strike accuracy": acc(total.get("sig_landed", 0), total.get("sig_thrown", 0)) if total else None,
        "Takedowns": total.get("td_landed") if total else None,
        "Knockdowns": total.get("knockdowns") if total else None,
    }


def render_compare(ctx, a=None, b=None):
    ids = all_fighter_ids(ctx)
    a = a if a in ids else None
    b = b if b in ids else None

    form = f"""
<form class="cmp-form rv" method="get" action="/compare">
  <label><span class="eyebrow-grey">FIGHTER</span><select name="a" required><option value="">Pick a fighter</option>{compare_options(ctx, a)}</select></label>
  <span class="d cmp-vs" aria-hidden="true">VS</span>
  <label><span class="eyebrow-grey">FIGHTER</span><select name="b" required><option value="">Pick a fighter</option>{compare_options(ctx, b)}</select></label>
  <button class="btn btn-gold" type="submit">COMPARE</button>
</form>"""

    content = ""
    if a and b and a != b:
        try:
            totals = ctx.fight_stat_totals(ctx.gid)
        except Exception:
            totals = {}
        na, nb = compare_numbers(ctx, a, totals), compare_numbers(ctx, b, totals)
        better_low = {"Best rank"}
        rows = ""
        for i, key in enumerate(k for k in na if k != "record"):
            va, vb = na[key], nb[key]
            ca = cb = ""
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)) and va != vb:
                a_wins = (va < vb) if key in better_low else (va > vb)
                ca, cb = (" win", "") if a_wins else ("", " win")
            elif key == "Streak" and va != vb:
                def streak_score(v):
                    return int(v[1:]) if v.startswith("W") else -int(v[1:]) if v[:1] in ("L",) and v[1:].isdigit() else 0
                sa, sb = streak_score(va), streak_score(vb)
                if sa != sb:
                    ca, cb = (" win", "") if sa > sb else ("", " win")

            def show(v, k=key):
                if v is None:
                    return "–"
                if k in ("Win rate", "Finish rate", "Sig. strike accuracy"):
                    return f"{v}%"
                if k == "Best rank":
                    return "Champion" if v == 0 else f"#{v}"
                return esc(v)

            rows += (f'<div class="cmp-row {stagger(i, 3)}"><span class="d cmp-v{ca}">{show(va)}</span>'
                     f'<span class="cmp-l">{esc(key.upper())}</span><span class="d cmp-v r{cb}">{show(vb)}</span></div>')

        def side(uid, numbers, cls=""):
            name = fighter_name(ctx, uid)
            division = main_division(ctx, uid)
            rank = rank_label(rank_in(ctx, uid, division))
            return (f'<div class="cmp-head{cls}">{avatar_html(ctx, uid, name, "av av-lg")}'
                    f'<span class="d cmp-name">{name_link(ctx, uid, name)}</span>'
                    f'<span class="d cmp-rec">{esc(numbers["record"])}</span>'
                    f'<span class="muted">{esc((division or "").upper())}{" · " + esc(rank.upper()) if rank else ""}</span></div>')

        meetings = ctx.head_to_head(ctx.gid, a, b) if getattr(ctx, "head_to_head", None) else []
        wins_a = sum(1 for f in meetings if f["winner_id"] == a and f["method"] not in ("DRAW", "NC"))
        wins_b = sum(1 for f in meetings if f["winner_id"] == b and f["method"] not in ("DRAW", "NC"))
        meet_rows = "".join(result_row(ctx, f, i) for i, f in enumerate(reversed(meetings)))
        meet_head = (f"{len(meetings)} meeting{'s' if len(meetings) != 1 else ''} · "
                     f"{esc(fighter_name(ctx, a))} {wins_a} – {wins_b} {esc(fighter_name(ctx, b))}") if meetings else "They've never fought"

        content = f"""
  <section class="block bt cmp" aria-label="Comparison">
    <div class="cmp-top rv">{side(a, na)}<span class="d cmp-big" aria-hidden="true">VS</span>{side(b, nb, ' r')}</div>
    <div class="cmp-rows">{rows}</div>
  </section>
  <section class="block bt" aria-labelledby="h2h">
    <div class="head-t rv"><span class="eyebrow">{meet_head.upper()}</span><h2 id="h2h" class="d h-m">HEAD TO HEAD</h2></div>
    {f'<div class="list" style="margin-top:28px">{meet_rows}</div>' if meet_rows else ''}
  </section>"""
    elif a and b and a == b:
        content = '<p class="note">Pick two different fighters.</p>'

    body = page_hero("ANY TWO FIGHTERS, SIDE BY SIDE", "HEAD TO HEAD", "VS") + f'<div class="wrap"><section class="block cmp-pick">{form}</section>{content}</div>'
    title = f"{fighter_name(ctx, a)} vs {fighter_name(ctx, b)}" if a and b and a != b else "Head to head"
    return page(ctx, title, "compare", body, "Compare any two PFO fighters side by side.")


# ============================================================
# BETS & FANTASY  /sportsbook  /fantasy
# ============================================================

def play_tabs(active):
    tabs = [("sportsbook", "/sportsbook", "SPORTSBOOK"), ("fantasy", "/fantasy", "FANTASY"), ("shop", "/shop", "SHOP")]
    return '<nav class="ptabs l-up" aria-label="Bets and fantasy">' + "".join(
        f'<a href="{href}"' + (' aria-current="page"' if key == active else '') + f'>{label}</a>' for key, href, label in tabs
    ) + '</nav>'


def player_name(ctx, user_id):
    member = ctx.guild.get_member(user_id)
    if member:
        return clean_name(ctx, member.display_name)
    return "Former member"


def odds_cell(value, opening):
    move = ""
    if value < opening - 0.01:
        move = '<span class="omove down" title="Shortened from %.2f">▼</span>' % opening
    elif value > opening + 0.01:
        move = '<span class="omove up" title="Drifted from %.2f">▲</span>' % opening
    return f'<span class="d odds">{value:.2f}</span>{move}'


def market_card(ctx, market, cache):
    is_open = ctx.market_is_open(market)
    bouts = ctx.market_bouts(market["id"])
    if not bouts:
        return ""
    bettors = ctx.q("SELECT COUNT(DISTINCT user_id) AS n, COALESCE(SUM(stake), 0) AS total FROM bets WHERE market_id = ?",
                    (market["id"],))[0]

    spots = {}
    for bout in bouts:
        try:
            spots[bout["position"]] = ctx.card_spot_for(ctx.gid, market["event"], bout["fighter_a"], bout["fighter_b"])
        except Exception:
            spots[bout["position"]] = None
    if all(spots.values()):
        bouts = sorted(bouts, key=lambda bout: spots[bout["position"]]["number"])

    rows = ""
    for i, bout in enumerate(bouts):
        spot = spots.get(bout["position"])
        label = spot_label(spot) if spot else ctx.bout_slot(bout["position"], len(bouts)).upper()
        weight = f' · {esc(bout["weight"].upper())}' if row_get(bout, "weight") else ""
        head = f'<span class="sb-spot">{esc(label)}{weight}</span>'

        if bout["result"]:
            if bout["result"] == "void":
                verdict = "FIGHT CANCELLED · REFUNDED" if bout["method"] == "CANCELLED" else "DRAW / NO CONTEST · REFUNDED"
                rows += (f'<div class="sbfight sb-done {stagger(i)}">{head}<div class="sb-result">'
                         f'<span class="d">{esc(bout["name_a"])} vs {esc(bout["name_b"])}</span><span class="muted">{verdict}</span></div></div>')
                continue
            odds = ctx.live_odds(bout)
            winner = bout["result"]
            win_name = bout["name_a"] if winner == "a" else bout["name_b"]
            lose_name = bout["name_b"] if winner == "a" else bout["name_a"]
            upset = odds[winner] > odds["b" if winner == "a" else "a"]
            how = ctx.METHOD_NAMES.get(bout["method"], bout["method"] or "") if getattr(ctx, "METHOD_NAMES", None) else ""
            try:
                if how and bout["method"] in ("KO/TKO", "SUB") and bout["rnd"]:
                    how += f" R{bout['rnd']}"
            except (IndexError, KeyError):
                pass
            rows += (f'<div class="sbfight sb-done {stagger(i)}">{head}<div class="sb-result">'
                     f'<span class="d"><span class="gold">{esc(win_name)}</span> <span class="def">DEF.</span> {esc(lose_name)}</span>'
                     f'<span class="muted">{esc(how.upper())} · WON AT {odds[winner]:.2f}{" · " if upset else ""}'
                     f'{"<span class=tag-upset>UPSET</span>" if upset else ""}</span></div></div>')
            continue

        odds = ctx.live_odds(bout)
        pools = ctx.fight_pools(bout["market_id"], bout["position"])
        pool = odds["pool"]
        share_a = round(100 * pools["a"] / pool) if pool else 50

        def side(pick, fighter_id, name, cls=""):
            tag = ""
            try:
                tag = ctx.short_tag(ctx.ranking_tag(ctx.gid, fighter_id, bout["weight"]))
            except Exception:
                tag = ""
            methods = ""
            pos = bout["position"]
            plain = clean_name(ctx, name)
            try:
                parts = []
                round_picks = list(getattr(ctx, "ROUND_PICKS", {}) or {})
                for method, short in (("KO/TKO", "KO"), ("SUB", "SUB"), ("DEC", "DEC"), *((r, r) for r in round_picks)):
                    value = ctx.pick_odds(bout, pick, method)
                    if is_open:
                        label = (f"{plain} to finish in Round {ctx.ROUND_PICKS[method]}" if method in round_picks
                                 else f"{plain} by {ctx.METHOD_NAMES.get(method, method)}")
                        parts.append(f'<button type="button" class="obtn obtn-m" data-pos="{pos}" data-pick="{pick}" data-method="{method}" '
                                     f'data-o="{pos}:{pick}:{method}" data-label="{esc(label)}">{short} <b>{value:.2f}</b></button>')
                    else:
                        parts.append(f'<span>{short} <b>{value:.2f}</b></span>')
                methods = f'<span class="sb-methods">{"".join(parts)}</span>'
            except Exception:
                pass
            main = odds_cell(odds[pick], odds["open_" + pick])
            if is_open:
                main = (f'<button type="button" class="obtn" data-pos="{pos}" data-pick="{pick}" data-method="" data-o="{pos}:{pick}:" '
                        f'data-label="{esc(plain)} to win">{main}</button>')
            stats = stats_for(ctx, fighter_id, cache)
            record = ctx.stats_record(stats) if stats else ""
            # Form guide: last 5 results, newest on the right
            pills = ""
            recent = (stats["fights"] if stats else [])[-5:]
            for fight in recent:
                if fight["method"] == "NC":
                    r, pcls = "NC", "pill-nc"
                elif fight["method"] == "DRAW":
                    r, pcls = "D", "pill-d"
                elif ctx.fight_is_win_for(fight, fighter_id):
                    r, pcls = "W", "pill-w"
                else:
                    r, pcls = "L", "pill-l"
                pills += f'<span class="pill {pcls}">{r}</span>'
            letters = [p for p in re.findall(r">(W|L|D|NC)<", pills)]
            hot = " 🔥" if letters[-3:] == ["W", "W", "W"] else " 🧊" if letters[-3:] == ["L", "L", "L"] else ""
            if not pills and not (stats and (stats["wins"] + stats["losses"] + stats["draws"])):
                pills = '<span class="pill pill-nc">DEBUT</span>'
            form_html = f'<span class="sbform" title="Last 5 results, newest on the right">{pills}{hot}</span>' if pills else ""
            return (f'<div class="sb-side{cls}">{avatar_html(ctx, fighter_id, name, "av")}'
                    f'<span class="sb-who"><span class="d sb-name">{name_link(ctx, fighter_id, clean_name(ctx, name))}'
                    f'{f" <span class=sb-tag>{esc("Champion" if tag == "C" else tag)}</span>" if tag else ""}</span>'
                    f'<span class="muted tab">{esc(record)}</span>{form_html}</span>'
                    f'<span class="sb-price">{main}{methods}</span></div>')

        money = (f'<div class="sb-money"><span class="sb-bar"><span style="width:{share_a}%"></span></span>'
                 f'<span class="muted tab">{share_a}% · {pool:,} coins bet · {100 - share_a}%</span></div>'
                 if pool else '<div class="sb-money"><span class="muted">No bets yet</span></div>')
        rows += (f'<div class="sbfight {stagger(i)}">{head}<div class="sb-grid">'
                 f'{side("a", bout["fighter_a"], bout["name_a"])}<span class="d sb-vs">VS</span>'
                 f'{side("b", bout["fighter_b"], bout["name_b"], " r")}</div>{money}</div>')

    if is_open:
        state = (f'<span class="sb-state open"><span class="dot" aria-hidden="true"></span>OPEN</span>'
                 f'<span class="muted">Closes {when_html(market["closes_at"])}</span>')
    elif market["status"] == "settled":
        state = '<span class="sb-state done">SETTLED</span><span class="muted">Winnings paid out</span>'
    else:
        state = '<span class="sb-state locked">LOCKED</span><span class="muted">Paid out as results are logged</span>'

    return f"""
  <section class="block bt sbmarket" aria-label="{esc(market['event'])}" data-market="{market['id']}" data-event="{esc(market['event'])}"{' data-open="1"' if is_open else ''}>
    <div class="head rv">
      <div class="head-t"><div class="sb-states">{state}</div><h2 class="d h-l">{esc(market['event'].upper())}</h2></div>
      <span class="muted">{bettors['total']:,} coins staked by {bettors['n']} bettor{'s' if bettors['n'] != 1 else ''}</span>
    </div>
    <div class="sbfights">{rows}</div>
  </section>"""


def render_sportsbook(ctx):
    cache = {}
    markets = ctx.q("SELECT * FROM bet_markets WHERE guild_id = ? AND status != 'settled' ORDER BY id DESC LIMIT 3", (ctx.gid,))
    settled = ctx.q("SELECT * FROM bet_markets WHERE guild_id = ? AND status = 'settled' ORDER BY id DESC LIMIT 1", (ctx.gid,))
    cards = "".join(market_card(ctx, market, cache) + h2h_section(ctx, market) for market in markets)
    if not cards:
        cards = ('<section class="block"><p class="muted rv">No betting open right now. When staff open betting on a card, '
                 'the odds show here live, the same as the sportsbook post in Discord.</p></section>')
    last = "".join(market_card(ctx, market, cache) + h2h_section(ctx, market) for market in settled)

    # Numbers
    g = ctx.gid
    totals = ctx.q("SELECT COUNT(*) AS n, COALESCE(SUM(stake), 0) AS staked FROM bets WHERE guild_id = ?", (g,))[0]
    longest = ctx.q("SELECT MAX(odds) AS o FROM bets WHERE guild_id = ? AND status = 'won'", (g,))[0]["o"]
    paid = ctx.q("SELECT COALESCE(SUM(payout), 0) AS p FROM bets WHERE guild_id = ? AND status = 'won'", (g,))[0]["p"]
    strip = "".join([
        chip("BETS PLACED", f"{totals['n']:,}"),
        chip("COINS STAKED", f"{totals['staked']:,}", "gold"),
        chip("PAID OUT", f"{paid:,}"),
    ] + ([chip("LONGEST ODDS WON", f"{longest:.2f}", "red")] if longest else []))

    # Leaderboards
    def board(title, rows_html, note=""):
        return (f'<div class="pbox rv2"><h3 class="pbox-h">{title}</h3>'
                f'{rows_html or "<p class=empty>Nothing yet.</p>"}{f"<p class=pbox-note>{note}</p>" if note else ""}</div>')

    def place_rows(items):
        return '<ol class="prank">' + "".join(
            f'<li><span class="prank-n">{i}</span><span class="prank-who">{esc(name)}</span><span class="prank-v tab">{value}</span></li>'
            for i, (name, value) in enumerate(items, start=1)) + '</ol>' if items else ""

    profits = ctx.q("""
        SELECT user_id, SUM(CASE WHEN status = 'won' THEN payout - stake WHEN status = 'lost' THEN payout - stake ELSE 0 END) AS profit,
               SUM(CASE WHEN status = 'won' THEN 1 ELSE 0 END) AS wins, COUNT(*) AS n
        FROM bets WHERE guild_id = ? AND status IN ('won', 'lost') GROUP BY user_id HAVING profit > 0 ORDER BY profit DESC LIMIT 10
    """, (g,))
    all_time = place_rows([(player_name(ctx, r["user_id"]), f'+{r["profit"]:,}') for r in profits])

    week_rows = ""
    try:
        winners, _ = ctx.bets_of_the_week(g)
        week_rows = place_rows([(player_name(ctx, uid), f'+{profit:,}') for uid, profit, _ in winners[:10]])
    except Exception:
        week_rows = ""

    big = ctx.q("SELECT * FROM bets WHERE guild_id = ? AND status = 'won' ORDER BY payout - stake DESC LIMIT 6", (g,))
    big_rows = ""
    for bet in big:
        legs = ctx.q("SELECT COUNT(*) AS n FROM bet_legs WHERE bet_id = ?", (bet["id"],))[0]["n"]
        market = ctx.get_market(bet["market_id"])
        big_rows += (f'<li><span class="prank-who">{esc(player_name(ctx, bet["user_id"]))}'
                     f'<span class="muted">{"single" if legs <= 1 else f"{legs}-fold"} @ {bet["odds"]:.2f}'
                     f'{" · " + esc(market["event"]) if market else ""}</span></span>'
                     f'<span class="prank-v tab">{bet["stake"]:,} → <b class="gold">{bet["payout"]:,}</b></span></li>')
    big_html = f'<ol class="prank prank-plain">{big_rows}</ol>' if big_rows else ""

    upsets = ""
    try:
        for row in ctx.q("SELECT * FROM upset_alerts WHERE guild_id = ? ORDER BY posted_at DESC LIMIT 6", (g,)):
            fight = ctx.q("SELECT * FROM fights WHERE id = ?", (row["fight_id"],))
            if not fight:
                continue
            fight = fight[0]
            upsets += (f'<li><span class="prank-who"><span>{name_link(ctx, fight["winner_id"], fighter_name(ctx, fight["winner_id"], fight["winner_name"]))}'
                       f' <span class="muted">def.</span> {esc(fighter_name(ctx, fight["loser_id"], fight["loser_name"]))}</span>'
                       f'<span class="muted">{esc(fight["event"] or "")}</span></span>'
                       f'<span class="prank-v tab"><b class="red">{row["odds"]:.2f}</b></span></li>')
    except Exception:
        upsets = ""
    upsets_html = f'<ol class="prank prank-plain">{upsets}</ol>' if upsets else ""

    boards = f"""
  <section class="block bt" aria-labelledby="sbboards">
    <div class="head-t rv"><span class="eyebrow">WHO'S WINNING</span><h2 id="sbboards" class="d h-m">BETTING BOARDS</h2></div>
    <div class="pgrid">
      {board("THIS WEEK", week_rows, "Profit from bets, Monday to Sunday")}
      {board("ALL TIME", all_time, "Profit from settled bets")}
      {board("BIGGEST WINS", big_html)}
      {board("BIGGEST UPSETS", upsets_html, "Winners at long odds")}
    </div>
  </section>"""

    cta = '<p class="muted l-up sb-how" data-howbet>Tap any odds to add them to your slip. Log in with Discord to bet here, or use the sportsbook post in Discord.</p>'
    hero = page_hero("LIVE ODDS, STRAIGHT FROM THE DISCORD", "SPORTSBOOK", "ODDS",
                     play_tabs("sportsbook") + f'<div class="evchips l-up">{strip}</div>' + cta)
    mine = ('<section class="block bt" id="mybets" aria-labelledby="mybets-h" hidden><div class="head-t rv"><span class="eyebrow">ONLY YOU CAN SEE THIS</span>'
            '<h2 id="mybets-h" class="d h-m">MY BETS</h2></div><div data-mybets></div></section>')
    slip = (f'<aside class="slip" id="slip" hidden aria-label="Bet slip" data-cap="{getattr(ctx, "MAX_BET_ODDS", 0) or 0}"><div class="slip-head"><span class="d">BET SLIP</span><span class="muted" id="slipodds"></span>'
            '<button type="button" class="slip-x" id="slipclear" aria-label="Clear the slip">CLEAR</button></div><ol class="slip-legs" id="sliplegs"></ol>'
            '<div class="slip-foot"><label>Stake <input type="number" id="slipstake" min="1" step="1" inputmode="numeric" placeholder="Coins"></label>'
            '<span class="muted" id="slipret"></span><button type="button" class="btn btn-gold btn-sm" id="slipgo">PLACE BET</button></div>'
            '<p class="slip-note">One pick per fight. Points only, no money value.</p></aside>')
    body = hero + f'<div class="wrap">{cards}{mine}{boards}{last}</div>{slip}'
    return page(ctx, "Sportsbook", "sportsbook", body, "Live PFO betting odds, the biggest winners and the upsets.", image=og_path(ctx, "page", "sportsbook"))


def render_fantasy(ctx):
    g = ctx.gid
    players, fighters, per_pick = ctx.fantasy_scores(g)
    counts = ctx.fantasy_pick_counts(g)
    teams = len({row["user_id"] for row in ctx.q("SELECT DISTINCT user_id FROM fantasy_picks WHERE guild_id = ? AND removed_at IS NULL", (g,))})

    # Round status
    current = ctx.open_fantasy_round(g)
    latest = ctx.q("SELECT * FROM fantasy_rounds WHERE guild_id = ? ORDER BY id DESC LIMIT 1", (g,))
    if current:
        status = chip("SWAPS OPEN", esc(current["event"] or "This card"), "gold")
        status += chip("LOCKS", when_html(current["locks_at"]))
    elif latest and not latest[0]["snapshotted"]:
        status = chip("NEXT CARD", esc(latest[0]["event"] or "Coming up"))
    else:
        status = chip("SWAPS", "Open when the next card is out")
    strip = chip("TEAMS", teams) + status + chip("BUDGET", f"{ctx.FANTASY_BUDGET} for {ctx.FANTASY_TEAM_SIZE}")

    # Standings with teams
    owners = {row["user_id"] for row in ctx.q("SELECT DISTINCT user_id FROM fantasy_picks WHERE guild_id = ? AND removed_at IS NULL", (g,))}
    standings = sorted(owners | set(players), key=lambda uid: (-players.get(uid, 0), player_name(ctx, uid).lower()))
    rows = ""
    for place, uid in enumerate(standings[:30], start=1):
        team = ctx.fantasy_team(g, uid)
        picks = "".join(
            f'<span class="tpick{" cap" if pick["captain"] else ""}">{"★ " if pick["captain"] else ""}'
            f'{esc(fighter_name(ctx, pick["fighter_id"]))}<b>{per_pick.get((uid, pick["fighter_id"]), 0)}</b></span>'
            for pick in team) or '<span class="muted">No fighters right now</span>'
        rows += (f'<div class="trow {stagger(place)}"><span class="d trow-n">{place}</span>'
                 f'<span class="trow-main"><span class="d trow-who">{esc(player_name(ctx, uid))}</span><span class="tpicks">{picks}</span></span>'
                 f'<span class="d trow-pts">{players.get(uid, 0)}<span>PTS</span></span></div>')
    more = f'<p class="note">…and {len(standings) - 30} more teams.</p>' if len(standings) > 30 else ""
    standings_html = f"""
  <section class="block" aria-labelledby="fstand">
    <div class="head-t rv"><span class="eyebrow">★ CAPTAIN SCORES DOUBLE · POINTS PER FIGHTER FOR THAT TEAM</span><h2 id="fstand" class="d h-m">STANDINGS</h2></div>
    <div class="tlist">{rows or '<p class="empty">Nobody has made a team yet. Use /fantasy in Discord.</p>'}</div>{more}
  </section>"""

    # Boards
    def place_rows(items):
        return '<ol class="prank">' + "".join(
            f'<li><span class="prank-n">{i}</span><span class="prank-who">{who}</span><span class="prank-v tab">{value}</span></li>'
            for i, (who, value) in enumerate(items, start=1)) + '</ol>' if items else ""

    best = sorted(((fid, pts) for fid, pts in fighters.items() if pts > 0), key=lambda item: item[1], reverse=True)[:10]
    best_html = place_rows([(name_link(ctx, fid, fighter_name(ctx, fid)), f"{pts} pts") for fid, pts in best])
    picked = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:10]
    picked_html = place_rows([(name_link(ctx, fid, fighter_name(ctx, fid)), f"{round(100 * n / teams) if teams else 0}%") for fid, n in picked])

    movers_html, movers_note = "", ""
    try:
        priced = ctx.q("SELECT DISTINCT round_id FROM fantasy_round_prices ORDER BY round_id DESC LIMIT 1")
        if priced:
            round_id = priced[0]["round_id"]
            event = ctx.q("SELECT event FROM fantasy_rounds WHERE id = ?", (round_id,))
            movers_note = f"Since {event[0]['event']}" if event and event[0]["event"] else "Since the last card"
            moves = ctx.price_changes(g, round_id)[:10]
            movers_html = '<ol class="prank prank-plain">' + "".join(
                f'<li><span class="prank-who">{name_link(ctx, fid, fighter_name(ctx, fid))}</span>'
                f'<span class="prank-v tab">{before} → <b class="{"green" if after > before else "red"}">{after}</b> '
                f'<span class="{"green" if after > before else "red"}">{"▲" if after > before else "▼"}{abs(after - before)}</span></span></li>'
                for fid, before, after in moves) + '</ol>' if moves else ""
    except Exception:
        movers_html = ""

    last_html = ""
    try:
        award = ctx.q("SELECT * FROM fantasy_round_awards WHERE guild_id = ? ORDER BY awarded_at DESC LIMIT 1", (g,))
        if award:
            import json as _json
            round_id = award[0]["round_id"]
            event = ctx.q("SELECT event FROM fantasy_rounds WHERE id = ?", (round_id,))
            _, round_list, _ = ctx.fantasy_round_scores(g, round_id)
            team, total = ctx.team_of_the_event(g, round_list, ctx.round_prices(round_id))
            winners = _json.loads(award[0]["winners"])
            team_rows = "".join(f'<li><span class="prank-who"><span>{"★ " if i == 0 else ""}{name_link(ctx, fid, fighter_name(ctx, fid))}</span></span>'
                                f'<span class="prank-v tab">{pts} pts · {price}</span></li>' for i, (fid, pts, price) in enumerate(team))
            last_html = (f'<div class="pbox pbox-wide rv2"><h3 class="pbox-h">LAST CARD · {esc((event[0]["event"] if event else "") or "").upper()}</h3>'
                         + (f'<p class="fan-top"><span class="eyebrow-grey">TOP SCORER</span><span class="d fan-big">{" & ".join(esc(player_name(ctx, w)) for w in winners)}</span>'
                            f'<span class="muted">{award[0]["points"]} pts · won {award[0]["amount"]:,} coins</span></p>' if winners else "")
                         + (f'<span class="eyebrow-grey">TEAM OF THE EVENT · {total} PTS</span><ol class="prank prank-plain">{team_rows}</ol>' if team_rows else "")
                         + '</div>')
    except Exception:
        last_html = ""

    def board(title, html_rows, note=""):
        return (f'<div class="pbox rv2"><h3 class="pbox-h">{title}</h3>'
                f'{html_rows or "<p class=empty>Nothing yet.</p>"}{f"<p class=pbox-note>{esc(note)}</p>" if note else ""}</div>')

    boards = f"""
  <section class="block bt" aria-labelledby="fboards">
    <div class="head-t rv"><span class="eyebrow">WHO'S DELIVERING</span><h2 id="fboards" class="d h-m">FANTASY BOARDS</h2></div>
    <div class="pgrid pgrid-3">
      {last_html}
      {board("BEST PERFORMERS", best_html, "Fantasy points scored this season")}
      {board("PRICE MOVERS", movers_html, movers_note)}
      {board("MOST PICKED", picked_html, "Share of teams with them right now")}
    </div>
  </section>"""

    # Price list
    price_rows = ""
    for i, (price, name, fid) in enumerate(ctx.fantasy_price_rows(ctx.guild)):
        owned = round(100 * counts.get(fid, 0) / teams) if teams else 0
        division = main_division(ctx, fid) or ""
        price_rows += (f'<tr data-name="{esc(clean_name(ctx, name).lower())}" data-id="{fid}" data-price="{price}"{" class=pmore" if i >= 25 else ""}><td class="d td-price" data-v="{price}">{price}</td>'
                       f'<td class="d td-opp">{name_link(ctx, fid, clean_name(ctx, name))}</td>'
                       f'<td class="td-m">{esc(division.upper())}</td>'
                       f'<td class="tab r" data-v="{fighters.get(fid, 0)}">{fighters.get(fid, 0)}</td>'
                       f'<td class="tab r" data-v="{owned}">{owned}%</td><td class="td-act" data-v="0"></td></tr>')
    prices = f"""
  <section class="block bt" aria-labelledby="fprices">
    <div class="head rv">
      <div class="head-t"><span class="eyebrow">5 TO 30 · FROM RECORD, RANK, STREAK AND FINISHES</span><h2 id="fprices" class="d h-m">PRICE LIST</h2></div>
      <label class="search"><span class="vh">Search the price list</span>
        <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>
        <input type="search" id="psearch" placeholder="Search fighters" autocomplete="off">
      </label>
    </div>
    <div class="tscroll"><table class="ftable ptable" id="ptable">
      <thead><tr><th scope="col" data-sort="0">PRICE</th><th scope="col">FIGHTER</th><th scope="col">DIVISION</th>
      <th scope="col" class="r" data-sort="3">POINTS</th><th scope="col" class="r" data-sort="4">PICKED</th><th scope="col" class="td-act"><span class="vh">Add</span></th></tr></thead>
      <tbody>{price_rows}</tbody></table></div>
    {f'<button class="btn btn-ghost btn-sm pshow" id="pshow" type="button">SHOW ALL {len(ctx.fantasy_price_rows(ctx.guild))} FIGHTERS</button>' if len(ctx.fantasy_price_rows(ctx.guild)) > 25 else ''}
    <p class="note">Click PRICE, POINTS or PICKED to sort.</p>
  </section>
<script>
(function(){{
  var t=document.getElementById('ptable'); if(!t) return;
  var body=t.tBodies[0], s=document.getElementById('psearch'), dir={{}};
  var b=document.getElementById('pshow');
  if(b) b.addEventListener('click',function(){{t.classList.add('pall'); b.remove();}});
  if(s) s.addEventListener('input',function(){{var q=s.value.trim().toLowerCase();
    t.classList.toggle('psearching',!!q);
    Array.prototype.forEach.call(body.rows,function(r){{r.hidden=q&&r.getAttribute('data-name').indexOf(q)<0;}});}});
  Array.prototype.forEach.call(t.querySelectorAll('th[data-sort]'),function(th){{
    th.style.cursor='pointer'; th.addEventListener('click',function(){{
      var c=+th.getAttribute('data-sort'); dir[c]=!dir[c];
      var rows=Array.prototype.slice.call(body.rows);
      rows.sort(function(a,b){{var x=+a.cells[c].getAttribute('data-v'),y=+b.cells[c].getAttribute('data-v');return dir[c]?y-x:x-y;}});
      rows.forEach(function(r){{body.appendChild(r);}});
      t.classList.add('pall'); if(b) b.remove();
    }});
  }});
}})();
</script>"""

    p = ctx.FANTASY_POINTS
    rules = f"""
  <section class="block bt" aria-labelledby="frules">
    <div class="head-t rv"><span class="eyebrow">ONE TEAM FOR THE SEASON · {ctx.FANTASY_SWAPS} FREE SWAPS EVERY CARD</span><h2 id="frules" class="d h-m">HOW IT SCORES</h2></div>
    <div class="evchips rv2" style="margin-top:28px">
      {chip("WIN", f"+{p['win']}")}{chip("KO / SUB", f"+{p['finish']}", "gold")}{chip("DECISION", f"+{p['decision']}")}
      {chip("ROUND 1 FINISH", f"+{p['round1']}")}{chip("UNDERDOG WIN", f"+{p['underdog']}")}{chip("TITLE WIN", f"+{p['title']}")}
      {chip("EACH AWARD", f"+{p['award']}")}{chip("DRAW", f"+{p['draw']}")}{chip("CAPTAIN", "×2", "gold")}
    </div>
    <p class="note">Top scorer on each card wins {ctx.FANTASY_EVENT_BONUS:,} coins. Captain changes: free until your first card locks, then 1 per card. Make your team here or with /fantasy in Discord.</p>
  </section>"""

    hero = page_hero("ONE TEAM, THE WHOLE SEASON", "FANTASY", "PTS", play_tabs("fantasy") + f'<div class="evchips l-up">{strip}</div>')
    myteam = ('<section class="block myteam" id="myteam" aria-labelledby="myteam-h"><div class="head-t rv"><span class="eyebrow">YOUR TEAM</span>'
              '<h2 id="myteam-h" class="d h-m">MY FANTASY</h2></div><div data-myteam>'
              + login_box("Log in with Discord to make and manage your fantasy team here.", "/fantasy") + '</div></section>')
    body = hero + f'<div class="wrap">{myteam}{standings_html}{boards}{prices}{rules}</div>'
    return page(ctx, "Fantasy", "fantasy", body, "Fantasy PFO standings, teams, prices and price movers.")


# ============================================================
# TITLES
# ============================================================

def render_hall_of_fame(ctx):
    rows_fn = getattr(ctx, "hall_of_fame", None)
    rows = rows_fn(ctx.gid) if rows_fn else []

    def card_data(number, row):
        uid = row["user_id"]
        name = fighter_name(ctx, uid, row["name"]) if uid else clean_name(ctx, row["name"])
        career = ctx.hof_career(ctx.gid, uid, row["name"])
        return {
            "number": number, "uid": uid, "name": name, "notes": ctx.hof_notes(row),
            "career": career, "inducted": uk_time(row["inducted_at"]),
        }

    cards = [card_data(n, row) for n, row in enumerate(rows, start=1)]

    if not cards:
        body = page_hero("PFO LEGENDS", "HALL OF FAME", "HOF") + \
            '<div class="wrap hof-wrap"><p class="empty">Nobody has been inducted yet.</p></div>'
        return page(ctx, "Hall of Fame", "halloffame", body, "The PFO Hall of Fame.")

    top, rest = cards[0], cards[1:]

    def link_open(card):
        return f'<a href="{fighter_url(card["uid"])}"' if card["uid"] else '<div'

    def link_close(card):
        return "</a>" if card["uid"] else "</div>"

    first, last = split_name(top["name"])
    c = top["career"]
    belts = "".join(f'<span class="hof-belt">{esc(b.upper())} CHAMPION</span>' for b in c["belts"])
    notes = "".join(f'<li><span aria-hidden="true">◆</span>{esc(n)}</li>' for n in top["notes"])
    feature = f"""
    {link_open(top)} class="hof-feature rv">
      <div class="hof-side">
        <span class="eyebrow">INDUCTEE #1 · {esc(top['inducted'].strftime('%b %Y').upper())}</span>
        {avatar_html(ctx, top['uid'], top['name'], 'av av-xl')}
        <span class="d hof-name">{esc(first)}<br>{esc(last)}</span>
        <span class="feature-stats">
          <span><strong class="d">{esc(c['record'])}</strong>RECORD</span>
          <span><strong class="d">{c['reigns']}</strong>TITLE REIGNS</span>
          <span><strong class="d">{c['defences']}</strong>DEFENCES</span>
        </span>
      </div>
      <div class="hof-main">
        <ul class="hof-notes">{notes}</ul>
        {f'<div class="hof-belts">{belts}</div>' if belts else ''}
      </div>
    {link_close(top)}"""

    grid = ""
    for i, card in enumerate(rest):
        notes = "".join(f'<li><span aria-hidden="true">◆</span>{esc(n)}</li>' for n in card["notes"])
        grid += f"""
      {link_open(card)} class="hof-card {stagger(i, 3)}">
        <span class="hof-head">
          {avatar_html(ctx, card['uid'], card['name'], 'av')}
          <span class="hof-who"><span class="eyebrow">INDUCTEE #{card['number']} · {esc(card['inducted'].strftime('%b %Y').upper())}</span>
          <span class="d hof-cname">{esc(card['name'])}</span></span>
          <span class="d hof-rec">{esc(card['career']['record'])}</span>
        </span>
        <ul class="hof-notes hof-notes-sm">{notes}</ul>
      {link_close(card)}"""

    extra = f'<p class="muted l-up">{len(cards)} inductee{"s" if len(cards) != 1 else ""} · the fighters who defined PFO</p>'
    body = page_hero("PFO LEGENDS", "HALL OF FAME", "HOF", extra) + f"""
<div class="wrap hof-wrap">
  {feature}
  {f'<div class="hof-grid">{grid}</div>' if grid else ''}
</div>"""

    return page(ctx, "Hall of Fame", "halloffame", body, "The PFO Hall of Fame: the fighters who defined the Prestige Fighting Organisation.")


def render_titles(ctx):
    blocks = ""
    for d_i, weight in enumerate(ctx.DIVISION_NAMES):
        reigns, _ = ctx.title_lineage(ctx.gid, weight)
        champ_row = next((r for r in ctx.get_division_rankings(ctx.gid, weight) if r["rank"] == 0), None)

        if not reigns and not champ_row:
            continue

        items = ""
        for i, reign in enumerate(reversed(reigns)):
            number = len(reigns) - i
            won = reign["won_fight"]
            name = fighter_name(ctx, reign["user_id"], reign["name"])
            opp = fighter_name(ctx, won["loser_id"], won["loser_name"]) if won else None
            how = (f"Won {esc(short_day(reign['start']))} vs {esc(opp)} · {esc(ctx.fight_method_text(won))}" if won
                   else f"Became champion {esc(short_day(reign['start']))}")
            days = ctx.reign_days(reign)
            current = reign["end"] is None
            d = reign["defences"]
            items += f"""
          <li class="lin{' lin-now' if current else ''} {stagger(i, 3)}">
            <span class="lin-n d">{number}</span>
            {avatar_html(ctx, reign['user_id'], name, 'av av-sm' + (' av-gold' if current else ''))}
            <span class="lin-t">
              {name_link(ctx, reign['user_id'], name, 'd lin-name')}
              <span class="muted">{how}</span>
            </span>
            <span class="lin-r">{'<span class="badge badge-gold">CURRENT</span>' if current else ''}<span class="muted">{d} def. · {days if days is not None else '–'} days</span></span>
          </li>"""

        if not items and champ_row:
            uid = champ_row["discord_user_id"]
            items = f"""
          <li class="lin lin-now rv">
            <span class="lin-n d">1</span>
            {avatar_html(ctx, uid, fighter_name(ctx, uid), 'av av-sm av-gold')}
            <span class="lin-t">{name_link(ctx, uid, fighter_name(ctx, uid), 'd lin-name')}<span class="muted">Title fights not logged yet</span></span>
            <span class="lin-r"><span class="badge badge-gold">CURRENT</span></span>
          </li>"""

        blocks += f"""
  <section class="block bt" aria-labelledby="t-{d_i}">
    <div class="drift{' drift-rev' if d_i % 2 else ''}" aria-hidden="true">{esc(weight.upper())}</div>
    <div class="head rv">
      <div class="head-t"><span class="eyebrow">{len(reigns)} CHAMPION{'S' if len(reigns) != 1 else ''}</span><h2 id="t-{d_i}" class="d h-l">{esc(weight.upper())}</h2></div>
      <a class="more" href="/rankings?d={quote(weight)}">RANKINGS →</a>
    </div>
    <ol class="list">{items}</ol>
  </section>"""

    if not blocks:
        blocks = '<section class="block"><p class="empty">No title fights logged yet.</p></section>'

    body = page_hero("A DRAW OR NO CONTEST KEEPS THE CHAMPION", "TITLES", "GOLD") + f'<div class="wrap">{blocks}</div>'
    return page(ctx, "Title history", "titles", body, "Every PFO champion in every division.")



# ============================================================
# LEADERBOARDS (the same boards as the bot's /leaderboard)
# ============================================================

BOARD_GROUPS = [
    ("Record", [("wins", "Most wins"), ("streak", "Win streak"), ("titles", "Title fight wins")]),
    ("Finishing", [("ko", "KO / TKO wins"), ("sub", "Submission wins"), ("finish", "Finish rate")]),
    ("Fight stats", [("strikes", "Strikes landed"), ("sigstrikes", "Significant strikes"), ("sigacc", "Striking accuracy"),
                     ("takedowns", "Takedowns"), ("tdacc", "Takedown accuracy"), ("control", "Control time"),
                     ("knockdowns", "Knockdowns")]),
    ("Odds", [("favwins", "Wins as favourite"), ("dogwins", "Wins as underdog")]),
    ("Community", [("votes", "Correct picks"), ("coins", "Richest")]),
]

BOARD_NOTES = {
    "finish": "KO/TKO and submission wins as a share of all wins. Minimum 3 logged wins.",
    "votes": "Correct fight picks from the community vote, once results are logged.",
    "coins": "PFO Coins. Points only, earned in the Discord.",
    "sigacc": "Significant strikes landed out of thrown, from fight stats.",
    "tdacc": "Takedowns landed out of attempted, from fight stats.",
    "favwins": "Favourite = shorter betting odds when betting closed.",
    "dogwins": "Underdog = longer betting odds when betting closed.",
}

BOARD_UNITS = {
    "wins": "wins", "streak": "in a row", "titles": "title wins", "ko": "KO/TKO", "sub": "subs",
    "finish": "", "strikes": "landed", "sigstrikes": "landed", "sigacc": "", "takedowns": "landed",
    "tdacc": "", "control": "", "knockdowns": "knockdowns", "favwins": "wins", "dogwins": "wins",
    "votes": "correct", "coins": "coins",
}


def board_value(category, value):
    if category in ("finish", "sigacc", "tdacc"):
        return f"{value}%"
    if category == "control":
        minutes, seconds = divmod(int(value), 60)
        return f"{minutes}:{seconds:02d}"
    return f"{value:,}" if isinstance(value, int) else str(value)


def board_detail(category, text):
    """The bot's line under each name, made web-friendly."""
    if category == "coins":
        return ""
    text = text.replace("`", "")
    return re.sub(r"<a?:\w+:\d+>", "", text).strip()


def board_rows(ctx, category, cache):
    try:
        rows = ctx.leaderboard_rows(ctx.guild, category, cache)
    except Exception:
        traceback.print_exc()
        return []
    ranked, place, previous = [], 0, None
    for index, (member, value, text) in enumerate(rows[:10], start=1):
        if value != previous:
            place, previous = index, value
        ranked.append((place, member, value, text))
    return ranked


def render_leaderboards(ctx):
    cache = {}
    boards = []
    for group, items in BOARD_GROUPS:
        for key, label in items:
            rows = board_rows(ctx, key, cache)
            if rows:
                boards.append((group, key, label, rows))

    if not boards:
        body = page_hero("TOP 10 IN EVERY CATEGORY", "LEADERBOARDS", "TOP") + \
            '<div class="wrap"><section class="block"><p class="empty">The leaderboards fill up as fights are logged.</p></section></div>'
        return page(ctx, "Leaderboards", "leaderboards", body)

    tabs = ""
    last_group = None
    for group, key, label, rows in boards:
        if group != last_group:
            tabs += f'<span class="lb-group">{esc(group.upper())}</span>'
            last_group = group
        tabs += (f'<a role="tab" class="lb-tab" href="#board-{key}" data-tab="{key}" '
                 f'aria-selected="{"true" if key == boards[0][1] else "false"}">{esc(label)}</a>')

    panels = ""
    for i, (group, key, label, rows) in enumerate(boards):
        top = rows[0][2] or 1
        unit = BOARD_UNITS.get(key, "")

        podium = ""
        for slot, (place, member, value, text) in enumerate(rows[:3]):
            name = clean_name(ctx, member.display_name)
            podium += f"""
        <a href="{fighter_url(member.id)}" class="pod pod-{min(place, 3)} slot-{slot}">
          <span class="pod-place d">{place}</span>
          {avatar_html(ctx, member.id, name, 'av pod-av')}
          <span class="d pod-name">{esc(name)}</span>
          <span class="pod-val"><b class="d">{esc(board_value(key, value))}</b>{f' <span>{esc(unit)}</span>' if unit else ''}</span>
          <span class="pod-detail">{esc(board_detail(key, text))}</span>
        </a>"""

        rest = ""
        for j, (place, member, value, text) in enumerate(rows[3:]):
            name = clean_name(ctx, member.display_name)
            width = max(4, round(100 * (value / top))) if isinstance(value, (int, float)) and top else 0
            rest += f"""
          <li class="row lb-row {stagger(j, 3)}">
            <span class="d lb-place">{place}</span>
            {avatar_html(ctx, member.id, name, 'av av-sm')}
            <span class="lb-who">{name_link(ctx, member.id, name, 'd lb-name')}<span class="lb-bar"><span class="bar bar-gold" style="width:{width}%"></span></span></span>
            <span class="lb-val"><b class="d">{esc(board_value(key, value))}</b><span>{esc(board_detail(key, text))}</span></span>
          </li>"""

        note = BOARD_NOTES.get(key, "From the PFO fight records.")
        panels += f"""
    <div class="lb-panel" role="tabpanel" data-panel="{key}" id="board-{key}" aria-label="{esc(label)}"{'' if i == 0 else ' hidden'}>
      <div class="head lb-head">
        <div class="head-t"><span class="eyebrow">{esc(group.upper())}</span><h2 class="d h-l">{esc(label.upper())}</h2></div>
        <p class="muted lb-note">{esc(note)}</p>
      </div>
      <div class="podium">{podium}</div>
      {f'<ol class="list lb-list">{rest}</ol>' if rest else ''}
    </div>"""

    extra = f'<div class="lb-tabs l-up" role="tablist" aria-label="Leaderboards">{tabs}</div>'
    body = page_hero("TOP 10 IN EVERY CATEGORY", "LEADERBOARDS", "TOP") + f'<div class="wrap lb-wrap">{panels}</div>'
    body = body.replace("</h1>", "</h1>" + extra, 1).replace("phero-title l-title", "phero-title lb-title l-title", 1)
    return page(ctx, "Leaderboards", "leaderboards", body, "PFO leaderboards: wins, finishes, fight stats, picks and more.")


def leaderboard_badges(ctx, user_id):
    """Top 3 spots for a fighter's profile."""
    try:
        places = ctx.leaderboard_places(ctx.guild, user_id)
    except Exception:
        return ""
    labels = dict(item for _, items in BOARD_GROUPS for item in items)
    chips = "".join(
        f'<a class="lbchip lbchip-{place}" href="/leaderboards#board-{key}"><span class="d">{place}</span>{esc(labels.get(key, key))}</a>'
        for place, key in places if key in labels
    )
    return f'<div class="lbchips l-up2">{chips}</div>' if chips else ""


def render_404(ctx):
    body = page_hero("ERROR 404", "NOT FOUND", "404", '<p class="muted l-up">That page doesn\'t exist. <a href="/">Back to the home page</a>.</p>')
    return page(ctx, "Not found", "", body)


def render_starting():
    return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<meta http-equiv=refresh content=5><title>PFO</title>"
            "<body style='background:#08080A;color:#F4F4F5;font:16px system-ui;display:grid;place-items:center;height:100vh;margin:0'>"
            "<p>PFO is starting up, one moment…</p>")


# ============================================================
# Styles and scripts
# ============================================================

SITE_CSS = r"""
:root{--bg:#08080A;--panel:#0C0C0F;--panel2:#111115;--line:#1C1C21;--line2:#24242A;--text:#F4F4F5;--muted:#A1A1AA;--dim:#868690;
--gold:#C9A24A;--gold2:#E2C27A;--green:#3DD68C;--red:#F07A7E;--blue:#7FB0FF;--redc:#E5484D;--bluec:#3B82F6;
--d:'Barlow Condensed',Impact,sans-serif;--ease:cubic-bezier(.16,1,.3,1)}
*{box-sizing:border-box}
html{scroll-behavior:smooth;-webkit-text-size-adjust:100%;overflow-x:clip}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 Inter,system-ui,sans-serif;overflow-x:clip}
a{color:var(--gold2);text-decoration:none}a:hover{color:#F3DDA6}
::selection{background:var(--gold);color:var(--bg)}
img{max-width:100%}
.d{font-family:var(--d);font-weight:800;letter-spacing:.01em}
.wrap{max-width:1240px;margin:0 auto;padding:0 28px}
.gold{color:var(--gold)!important}
.muted{color:var(--muted)}
.tab{font-variant-numeric:tabular-nums}
.vh{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
.skip{position:absolute;left:-999px;top:8px;z-index:99;background:var(--gold);color:var(--bg);padding:10px 16px;border-radius:8px;font-weight:700}
.skip:focus{left:8px}
:focus-visible{outline:2px solid var(--gold);outline-offset:3px;border-radius:4px}
.empty{color:var(--dim);padding:24px 6px;margin:0;list-style:none}
.note{margin:22px 0 0;font-size:13px;color:var(--dim)}

/* nav */
.nav{position:sticky;top:0;z-index:30;border-bottom:1px solid var(--line2);background:rgba(8,8,10,.92);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);transition:background .3s,border-color .3s}
.over-hero .nav{background:rgba(8,8,10,0);border-color:rgba(36,36,42,0)}
.over-hero .nav.solid{background:rgba(8,8,10,.92);border-color:var(--line2)}
.nav-in{display:flex;align-items:center;gap:10px 36px;padding-top:14px;padding-bottom:14px}
.brand{display:flex;align-items:center;gap:12px;color:var(--text)}
.brand span{font-family:var(--d);font-weight:700;font-size:22px;letter-spacing:.14em}
.logo-sm{width:38px;height:38px;border-radius:50%;display:grid;place-items:center}
.logo-xs{width:28px;height:28px;border-radius:50%;display:inline-grid;place-items:center}
.logo-text{background:#16161A;border:1px solid var(--gold);color:var(--gold);font:700 11px var(--d);letter-spacing:.05em}
.nav-links{display:flex;align-items:center;gap:2px 26px;flex:1 1 auto;font-size:13px;font-weight:600;letter-spacing:.12em;text-transform:uppercase}
.nlink,.ndrop summary{color:var(--muted);padding:12px 0;white-space:nowrap;transition:color .2s;cursor:pointer}
.nlink:hover,.ndrop summary:hover,.ndrop[open] summary{color:var(--text)}
.nlink[aria-current],.ndrop.is-current summary{color:var(--text);box-shadow:inset 0 -2px 0 var(--gold)}
.nlive{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--redc);margin:0 8px 2px 0;animation:blink 1.4s ease-in-out infinite}
.ndrop{position:relative}
.ndrop summary{list-style:none;display:flex;align-items:center;gap:8px}
.ndrop summary::-webkit-details-marker{display:none}
.ndrop summary svg{transition:transform .2s;opacity:.7}
.ndrop[open] summary svg{transform:rotate(180deg)}
.ndrop-menu{position:absolute;top:calc(100% + 10px);left:-18px;min-width:250px;padding:8px;border:1px solid var(--line2);border-radius:14px;background:rgba(12,12,15,.98);box-shadow:0 20px 50px rgba(0,0,0,.55);display:flex;flex-direction:column;text-transform:none;letter-spacing:0;z-index:40}
.ndrop-menu a{display:flex;flex-direction:column;gap:2px;padding:10px 12px;border-radius:10px;color:var(--text)}
.ndrop-menu a:hover{background:var(--panel2)}
.ndrop-menu a[aria-current]{background:rgba(201,162,74,.1)}
.nd-t{font-size:14px;font-weight:700}
.ndrop-menu a[aria-current] .nd-t{color:var(--gold2)}
.nd-s{font-size:12px;font-weight:500;color:var(--dim)}
.nav-burger{display:none;margin-left:auto;width:44px;height:44px;border:1px solid var(--line2);border-radius:12px;background:transparent;cursor:pointer;flex-direction:column;align-items:center;justify-content:center;gap:5px}
.nav-burger span{display:block;width:18px;height:2px;border-radius:2px;background:var(--text);transition:transform .25s,opacity .2s}
.nav-open .nav-burger span:nth-child(1){transform:translateY(7px) rotate(45deg)}
.nav-open .nav-burger span:nth-child(2){opacity:0}
.nav-open .nav-burger span:nth-child(3){transform:translateY(-7px) rotate(-45deg)}
@media (max-width:1080px){
  .nav-in{flex-wrap:wrap;gap:10px 16px}
  .nav-burger{display:flex}
  .nav-cta{margin-left:auto}
  .nav-cta + .nav-burger{margin-left:0}
  .nav-links{display:none;order:5;flex-basis:100%;flex-direction:column;align-items:stretch;gap:0;padding:6px 0 10px;border-top:1px solid var(--line2);max-height:calc(100vh - 80px);overflow-y:auto}
  .nav-open .nav-links{display:flex}
  .nav-open{background:rgba(8,8,10,.98)!important;border-color:var(--line2)!important}
  .nlink,.ndrop summary{padding:14px 2px;border-bottom:1px solid var(--line);font-size:14px}
  .nlink[aria-current],.ndrop.is-current summary{box-shadow:none;color:var(--gold2)}
  .ndrop summary{justify-content:space-between}
  .ndrop-menu{position:static;min-width:0;border:0;box-shadow:none;background:transparent;padding:4px 0 8px 10px}
  .ndrop-menu a{padding:10px 8px}
}

/* buttons */
.btn{display:inline-flex;align-items:center;gap:10px;font-size:13px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;padding:13px 22px;border-radius:999px;min-height:44px;transition:background .25s,color .25s,border-color .25s,transform .25s var(--ease);white-space:nowrap}
.btn:hover{transform:translateY(-1px)}
.btn-ghost{border:1px solid #3A3A42;color:#D7D7DC}
.btn-ghost:hover{border-color:var(--gold);color:var(--text)}
.btn-gold,.btn-gold-solid{background:var(--gold);color:var(--bg);border:1px solid var(--gold)}
.btn-gold:hover,.btn-gold-solid:hover{background:var(--gold2);color:var(--bg)}
.btn-lg{font-size:14px;padding:17px 34px}
.btns{display:flex;flex-wrap:wrap;gap:10px}
.more{font-size:13px;font-weight:700;letter-spacing:.14em;padding:12px 0;display:inline-block}

/* text */
.eyebrow{display:flex;align-items:center;gap:10px;font-size:12px;font-weight:700;letter-spacing:.26em;color:var(--gold);margin:0}
.eyebrow-grey{font-size:12px;font-weight:700;letter-spacing:.26em;color:var(--dim)}
.h-xl{margin:0;font-size:clamp(52px,8vw,104px);line-height:.86}
.h-l{margin:0;font-size:clamp(44px,6vw,80px);line-height:.88}
.h-m{margin:0;font-size:clamp(40px,5vw,60px);line-height:.9}
.head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-end;gap:20px 28px}
.head-t{display:flex;flex-direction:column;gap:12px}
.block{padding:100px 0}
.bt{border-top:1px solid var(--line)}
.dot{width:7px;height:7px;border-radius:50%;background:var(--green);flex:none;animation:blink 1.6s ease-in-out infinite}
.dot-red{background:var(--redc);width:8px;height:8px}
.live{display:flex;align-items:center;gap:10px}

/* lists */
.list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;border-top:1px solid var(--line)}
.row{border-bottom:1px solid var(--line);transition:background .25s,padding-left .35s var(--ease)}
.row:hover{background:var(--panel2)}
.list-head{display:flex;justify-content:space-between;font-size:11px;font-weight:700;letter-spacing:.22em;color:var(--dim);padding:0 6px 14px}

/* avatars */
.av{flex:none;width:44px;height:44px;border-radius:50%;overflow:hidden;display:grid;place-items:center;background:#16161A;border:1px solid var(--line2);font:700 16px var(--d);color:var(--gold2);letter-spacing:.04em}
.av img{width:100%;height:100%;object-fit:cover;display:block}
.av-sm{width:36px;height:36px;font-size:14px}
.av-md{width:52px;height:52px;font-size:19px}
.av-gold{border-color:rgba(201,162,74,.6);box-shadow:0 0 0 4px rgba(201,162,74,.06)}
.av-xl{width:96px;height:96px;font-size:34px;border-color:rgba(201,162,74,.6);box-shadow:0 0 0 8px rgba(201,162,74,.05)}
.av-hero{width:76px;height:76px;font-size:28px;border-color:rgba(201,162,74,.6)}

/* hero (home) */
.over-hero main{margin-top:-68px}
.hero{position:relative;min-height:max(720px,100svh);display:flex;align-items:center;justify-content:center;overflow:hidden}
.hero-grid{position:absolute;inset:0;background-image:repeating-linear-gradient(45deg,rgba(201,162,74,.05) 0 1px,transparent 1px 34px),repeating-linear-gradient(-45deg,rgba(201,162,74,.05) 0 1px,transparent 1px 34px);-webkit-mask:radial-gradient(60% 55% at 50% 48%,#000 0%,transparent 100%);mask:radial-gradient(60% 55% at 50% 48%,#000 0%,transparent 100%)}
.hero-glow{position:absolute;width:900px;height:900px;left:50%;top:50%;margin:-470px 0 0 -450px;border-radius:50%;background:radial-gradient(circle,rgba(201,162,74,.2) 0%,rgba(201,162,74,.06) 35%,rgba(201,162,74,0) 65%);animation:breathe 7s ease-in-out infinite}
.hero-mark{position:absolute;left:50%;top:4%;transform:translateX(-50%);font:800 clamp(240px,42vw,560px)/.8 var(--d);letter-spacing:-.02em;color:transparent;-webkit-text-stroke:1px rgba(201,162,74,.1);white-space:nowrap;pointer-events:none}
.hero-in{position:relative;display:flex;flex-direction:column;align-items:center;text-align:center;padding:130px 20px 70px}
.hero-logo{width:clamp(150px,22vw,210px);aspect-ratio:1;padding:14px;border-radius:50%;border:1px solid rgba(201,162,74,.45);box-shadow:0 0 0 10px rgba(201,162,74,.05),0 40px 90px rgba(0,0,0,.65)}
.logo-hero{display:grid;place-items:center;width:100%;height:100%;border-radius:50%;font-size:48px}
.hero-name{margin:44px 0 0;display:flex;flex-direction:column;align-items:center;gap:14px;font-weight:400}
.hero-big{font-size:clamp(60px,11vw,148px);line-height:.82;letter-spacing:.04em;background:linear-gradient(180deg,#FFF 0%,#E9E6DE 45%,#B9B3A4 100%);-webkit-background-clip:text;background-clip:text;color:transparent}
.hero-sub{font:600 clamp(13px,2vw,22px) var(--d);letter-spacing:.62em;margin-right:-.62em;color:var(--gold)}
.hero-rule{width:min(420px,70vw);height:1px;margin-top:34px;background:linear-gradient(90deg,rgba(201,162,74,0),var(--gold),rgba(201,162,74,0))}
.chip{margin-top:30px;border:1px solid #2E2E35;background:rgba(17,17,20,.7);color:#D7D7DC;letter-spacing:.14em;white-space:normal;text-align:left}
.chip:hover{color:var(--text);border-color:var(--gold)}
.cue{margin-top:64px;display:flex;flex-direction:column;align-items:center;gap:12px;color:var(--dim);font-size:11px;font-weight:600;letter-spacing:.3em;padding:6px}
.cue-line{position:relative;width:1px;height:54px;background:var(--line2);overflow:hidden}
.cue-bar{position:absolute;left:0;top:0;width:1px;height:45%;background:var(--gold);animation:cue 2.2s cubic-bezier(.65,0,.35,1) infinite}

/* ticker */
.ticker{border-top:1px solid var(--line);border-bottom:1px solid var(--line);background:var(--panel);overflow:hidden}
.track{display:flex;width:max-content;animation:ticker 48s linear infinite}
.track:hover{animation-play-state:paused}
.track-copy{display:flex}
.tick{display:flex;align-items:center;gap:12px;padding:14px 26px;white-space:nowrap;font-size:13px;color:#BFC3CA}
.tick-tag{font:700 13px var(--d);letter-spacing:.18em;color:var(--gold)}
.tick-sep{width:4px;height:4px;border-radius:50%;background:#3A3A42;margin-left:14px}

/* numbers */
.nums{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));border-bottom:1px solid var(--line)}
.num{padding:56px 8px 52px;display:flex;flex-direction:column;gap:8px}
.num-v{font-size:72px;line-height:.9;font-variant-numeric:tabular-nums}
.num-l{font-size:12px;font-weight:600;letter-spacing:.2em;color:var(--muted)}

/* next event */
#event{display:flex;flex-direction:column;gap:52px;padding-top:110px}
.countdown{display:flex;gap:6px}
.countdown>div{min-width:76px;padding:12px 10px;border:1px solid var(--line2);border-radius:10px;background:#0E0E11;text-align:center}
.countdown b{display:block;font-size:38px;line-height:1;font-variant-numeric:tabular-nums}
.countdown span{display:block;font-size:10px;font-weight:600;letter-spacing:.22em;color:var(--dim);margin-top:6px}
.versus{position:relative;display:flex;flex-wrap:wrap;border:1px solid #1F1F25;border-radius:18px;overflow:hidden;background:linear-gradient(90deg,rgba(229,72,77,.08) 0%,rgba(8,8,10,0) 38%,rgba(8,8,10,0) 62%,rgba(59,130,246,.08) 100%),var(--panel)}
.corner{flex:1 1 300px;display:flex;flex-direction:column;gap:18px;padding:48px 44px;color:var(--text);transition:background .35s}
.corner:hover{color:var(--text);background:rgba(255,255,255,.02)}
.corner-a{border-left:3px solid var(--redc)}
.corner-b{border-right:3px solid var(--bluec);align-items:flex-end;text-align:right}
.corner-tag{font-size:12px;font-weight:700;letter-spacing:.24em}
.corner-a .corner-tag{color:#FF8589}.corner-b .corner-tag{color:#8BB8FF}
.corner-name{font-size:clamp(42px,5.4vw,72px);line-height:.85}
.corner-stats{display:flex;gap:28px;font-size:12px;color:var(--muted);letter-spacing:.08em}
.corner-stats strong{display:block;font-size:28px;color:var(--text);letter-spacing:0}
.vs{flex:0 0 110px;display:grid;place-items:center;font-size:54px;color:var(--gold);letter-spacing:.04em}
.ev-foot{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:18px}
.ev-foot p{margin:0}
.card-list{display:flex;flex-direction:column;gap:18px}
.card-row{display:grid;grid-template-columns:120px 1fr auto;align-items:center;gap:8px 20px;padding:18px 6px}
.card-slot{font-size:11px;font-weight:700;letter-spacing:.2em;color:var(--dim)}
.card-row:first-child .card-slot,.card-slot.gold{color:var(--gold)}
.card-sec{list-style:none;padding:26px 6px 10px;font-size:11px;font-weight:700;letter-spacing:.26em;color:var(--dim);border-bottom:1px solid var(--line)}
.card-sec:first-child{padding-top:6px}
.card-fight{font-size:24px;font-weight:700;display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px}
.card-fight a{color:var(--text)}.card-fight a:hover{color:var(--gold2)}
.card-fight small{font:600 12px Inter,sans-serif;color:var(--gold);letter-spacing:.06em}
.vs-s{font:600 12px Inter,sans-serif;color:var(--dim);letter-spacing:.14em}
.card-weight{font-size:12px;letter-spacing:.12em;color:var(--dim);text-align:right}
.so-row{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px 20px;padding:22px 6px}
.so-name{font-size:30px}

/* champions */
.champ-grid{margin-top:44px;display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:12px}
.champ{display:flex;flex-direction:column;gap:22px;padding:28px 26px;border:1px solid var(--line);border-radius:16px;background:radial-gradient(120% 90% at 0% 0%,rgba(201,162,74,.08),rgba(8,8,10,0) 55%),var(--panel);color:var(--text);transition:background .35s,border-color .35s,transform .35s var(--ease)}
.champ:hover{border-color:#4A3D1E;color:var(--text);transform:translateY(-4px)}
.champ:hover .champ-name{color:var(--gold2)}
.champ-div{font-size:11px;font-weight:700;letter-spacing:.24em;color:var(--muted)}
.champ-who{display:flex;align-items:center;gap:16px}
.champ-who .av{width:54px;height:54px;font-size:20px}
.champ-name{font-size:28px;font-weight:700;line-height:.95;transition:color .25s}
.champ-foot{display:flex;justify-content:space-between;font-size:13px;color:var(--muted);border-top:1px solid var(--line);padding-top:14px}

/* results */
.split{display:flex;flex-wrap:wrap;gap:64px}
.split-main{flex:999 1 560px;min-width:0;display:flex;flex-direction:column;gap:28px}
.split-side{flex:1 1 320px;display:flex;flex-direction:column;gap:28px}
.res{display:flex;flex-wrap:wrap;align-items:center;gap:8px 18px;padding:20px 6px}
.res-who{flex:1 1 280px;font-size:24px;font-weight:700;display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 10px}
.res-who a{color:var(--text)}.res-who a:hover{color:var(--gold2)}
.res-who .loser{color:var(--muted)}
.def{font:500 12px Inter,sans-serif;color:var(--dim);letter-spacing:.12em}
.res-m{font-size:12px;font-weight:700;letter-spacing:.14em}
.m-ko{color:var(--red)}.m-sub{color:var(--blue)}.m-dec{color:#BFC3CA}
.res-w{font-size:12px;letter-spacing:.12em;color:var(--dim);min-width:150px;text-align:right}
.belt{font-size:10px;font-weight:700;letter-spacing:.18em;color:var(--bg);background:var(--gold);padding:3px 8px;border-radius:4px}
.res-note{font-size:12px;font-weight:700;letter-spacing:.16em;color:var(--muted);padding:0 6px 16px;margin-top:-10px;border-bottom:1px solid var(--line)}
.sec-h{margin:44px 0 14px;font-size:12px;font-weight:700;letter-spacing:.24em;color:var(--dim)}
.event .head{margin-bottom:10px}
.ev-notes{color:var(--muted);max-width:720px;margin:14px 0 0}
.pager{display:flex;justify-content:space-between;align-items:center;gap:16px;padding:0 0 100px}

/* P4P + rankings */
.p4p-row,.rank-row{display:flex;align-items:center;gap:16px;padding:14px 6px}
.p4p-row:hover,.rank-row:hover{padding-left:14px}
.p4p-rank{font-size:32px;width:34px;color:#71717A;font-variant-numeric:tabular-nums}
.p4p-name,.rank-name{flex:1;min-width:0;font-size:22px;font-weight:700;color:var(--text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.p4p-name:hover,.rank-name:hover{color:var(--gold2)}
.rank-n{font-size:34px;width:44px;color:#71717A;font-variant-numeric:tabular-nums}
.rank-name{font-size:26px}
.mv{font-size:12px;font-weight:700;letter-spacing:.06em;width:52px;text-align:right}
.mv-up{color:var(--green)}.mv-down{color:var(--red)}.mv-new{color:var(--gold)}.mv-none{color:#5A5A64}

/* page hero */
.phero{position:relative;overflow:hidden;border-bottom:1px solid var(--line)}
.phero-mark{position:absolute;right:-40px;top:-60px;font:800 420px/.8 var(--d);color:transparent;-webkit-text-stroke:1px rgba(201,162,74,.09);pointer-events:none;white-space:nowrap}
.phero-in{position:relative;padding-top:90px;padding-bottom:44px;display:flex;flex-direction:column;gap:18px}
.phero-title{margin:0;font-size:clamp(68px,12vw,160px);line-height:.8}
.tabs{margin-top:26px;display:flex;flex-wrap:wrap;gap:0 26px;border-bottom:1px solid var(--line)}
.tab[data-tab=P4P]{color:var(--gold2)}
.tab[data-tab=P4P][aria-selected=true]{color:var(--gold2)}
.tabs::-webkit-scrollbar{display:none}
.tab{background:none;border:0;padding:14px 0;min-height:44px;font:600 13px Inter,sans-serif;letter-spacing:.14em;color:var(--dim);white-space:nowrap;cursor:pointer;transition:color .2s,box-shadow .3s}
.tab:hover{color:var(--text)}
.tab[aria-selected=true]{color:var(--text);box-shadow:inset 0 -2px 0 var(--gold)}
.rank-wrap{padding-top:56px;padding-bottom:120px}
.rank-panel{display:flex;flex-wrap:wrap;gap:56px}
.rank-panel[hidden]{display:none}
.rank-panel.show{animation:panelIn .6s var(--ease) both}
.rank-list{flex:999 1 560px;min-width:0;display:flex;flex-direction:column}
.feature{flex:1 1 340px;align-self:flex-start;position:relative;overflow:hidden;display:flex;flex-direction:column;gap:24px;padding:40px 36px;border:1px solid var(--line2);border-radius:18px;background:radial-gradient(120% 80% at 0% 0%,rgba(201,162,74,.15),rgba(8,8,10,0) 60%),var(--panel);color:var(--text);transition:border-color .35s,transform .35s var(--ease)}
.feature:hover{border-color:#4A3D1E;color:var(--text);transform:translateY(-3px)}
.feature::after{content:"";position:absolute;inset:0;background:linear-gradient(115deg,transparent 35%,rgba(226,194,122,.09) 50%,transparent 65%);transform:translateX(-100%);animation:shine 5s var(--ease) 1.5s infinite}
.feature-vacant{background:var(--panel)}
.champ-col{flex:1 1 340px;align-self:flex-start;display:flex;flex-direction:column;gap:14px;min-width:0}
.champ-col .feature{flex:none;align-self:stretch}
.belts{display:flex;flex-direction:column;gap:10px}
.belt{display:flex;align-items:center;gap:14px;padding:14px 18px;border:1px solid var(--line2);border-radius:14px;background:var(--panel);color:var(--text);transition:border-color .3s,transform .3s var(--ease)}
.belt:hover{border-color:#4A3D1E;color:var(--text);transform:translateX(3px)}
.belt-text{flex:1;min-width:0;display:flex;flex-direction:column;gap:4px}
.belt-label{font-size:11px;font-weight:700;letter-spacing:.2em;color:var(--gold)}
.belt-wmf .belt-label{color:var(--muted)}
.belt-name{font-size:22px;line-height:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.unranked{margin-top:48px}
.unranked .rank-n{color:#4A4A52}
.feature-vacant::after{display:none}
.feature-name{font-size:64px;line-height:.85}
.feature-stats{display:flex;gap:28px;font-size:12px;font-weight:600;letter-spacing:.16em;color:var(--muted);border-top:1px solid var(--line);padding-top:22px}
.feature-stats strong{display:block;font-size:32px;color:var(--text);letter-spacing:0}

/* fighters */
.filters{margin-top:22px;display:flex;flex-direction:column;gap:18px}
.search{display:flex;align-items:center;gap:12px;max-width:460px;border:1px solid var(--line2);border-radius:999px;padding:0 18px;background:var(--panel);color:var(--dim);transition:border-color .25s}
.search:focus-within{border-color:var(--gold)}
.search input{flex:1;background:none;border:0;color:var(--text);font:500 15px Inter,sans-serif;padding:14px 0;outline:none;min-width:0}
.search input::placeholder{color:var(--dim)}
.fchips{display:flex;flex-wrap:wrap;gap:8px}
.fchip{background:none;border:1px solid var(--line2);color:var(--muted);font:600 12px Inter,sans-serif;letter-spacing:.12em;padding:10px 14px;border-radius:999px;min-height:40px;cursor:pointer;transition:all .2s}
.fchip:hover{color:var(--text);border-color:#3A3A42}
.fchip[aria-pressed=true]{background:var(--gold);border-color:var(--gold);color:var(--bg)}
.fsec{padding-top:56px}
.fgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(290px,1fr));gap:12px}
.fcard{display:flex;align-items:center;gap:16px;padding:16px 18px;border:1px solid var(--line);border-radius:14px;background:var(--panel);color:var(--text);transition:border-color .3s,transform .3s var(--ease),background .3s}
.fcard:hover{border-color:#4A3D1E;background:#121216;color:var(--text);transform:translateY(-3px)}
.fcard[hidden]{display:none}
.fcard-t{flex:1;min-width:0;display:flex;flex-direction:column;gap:2px}
.fcard-name{font-size:22px;font-weight:700;line-height:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.fcard-sub{font-size:11px;font-weight:600;letter-spacing:.16em;color:var(--dim)}
.fcard-r{display:flex;flex-direction:column;align-items:flex-end;gap:4px}
.fcard-rec{font-size:20px;font-weight:700;font-variant-numeric:tabular-nums}
.fcard-streak{font-size:11px;font-weight:700;letter-spacing:.1em;color:var(--muted)}
.fgrid-former .fcard{opacity:.7}
.badge{font-size:10px;font-weight:700;letter-spacing:.14em;color:var(--gold2);border:1px solid rgba(201,162,74,.5);padding:3px 8px;border-radius:999px}
.badge-gold{background:var(--gold);color:var(--bg);border-color:var(--gold)}

/* fighter profile */
.fhero{position:relative;overflow:hidden;border-bottom:1px solid var(--line);background:radial-gradient(70% 90% at 15% 30%,rgba(201,162,74,.13),rgba(8,8,10,0) 60%)}
.fhero-mark{position:absolute;right:-30px;bottom:-110px;font:800 440px/.8 var(--d);color:transparent;-webkit-text-stroke:1px rgba(201,162,74,.08);pointer-events:none;white-space:nowrap}
.fhero-in{position:relative;padding-top:80px;padding-bottom:64px;display:flex;flex-wrap:wrap;align-items:flex-end;gap:40px}
.fhero-main{flex:999 1 520px;min-width:0;display:flex;flex-direction:column;gap:22px}
.fhero-main p{margin:0}
.handle{align-self:flex-start;display:inline-flex;align-items:center;gap:10px;font-size:15px;font-weight:600;color:var(--text);border:1px solid var(--line2);background:var(--panel);padding:7px 14px 7px 8px;border-radius:999px}
.handle-l{font-size:10px;font-weight:700;letter-spacing:.18em;color:var(--bg);background:#8C93F2;padding:3px 8px;border-radius:999px}
.fhero-top{display:flex;align-items:center;gap:18px;flex-wrap:wrap}
.fbadge{display:flex;align-items:center;border:1px solid rgba(201,162,74,.5);background:rgba(201,162,74,.08);color:var(--gold2);padding:9px 16px;border-radius:999px;font-size:12px;font-weight:700;letter-spacing:.2em}
.fhero-name{margin:0;font-size:clamp(72px,13vw,176px);line-height:.8;overflow-wrap:anywhere}
.fhero-rec{flex:0 1 auto;display:flex;flex-direction:column;gap:6px;padding-bottom:8px}
.fhero-record{font-size:clamp(64px,8vw,104px);white-space:nowrap;line-height:.85;font-variant-numeric:tabular-nums}
.form{display:flex;gap:6px;margin-top:10px}
.pill{display:inline-grid;place-items:center;min-width:30px;height:30px;padding:0 6px;border-radius:8px;font-weight:700;font-size:13px}
.pill-w{background:rgba(61,214,140,.12);color:var(--green);border:1px solid rgba(61,214,140,.35)}
.pill-l{background:rgba(240,122,126,.1);color:var(--red);border:1px solid rgba(240,122,126,.35)}
.pill-d{background:rgba(201,162,74,.1);color:var(--gold2);border:1px solid rgba(201,162,74,.35)}
.pill-nc{background:#16161A;color:var(--muted);border:1px solid var(--line2);font-size:11px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));border-bottom:1px solid var(--line)}
.ftile{padding:44px 6px 40px;display:flex;flex-direction:column;gap:8px}
.ftile-v{font-size:60px;line-height:.9}
.mbars{margin-top:30px;display:flex;flex-direction:column;gap:18px;max-width:760px}
.mbar{display:flex;flex-direction:column;gap:8px}
.mbar-l{display:flex;justify-content:space-between;font-size:12px;font-weight:700;letter-spacing:.2em;color:#BFC3CA}
.mbar-track{height:6px;border-radius:3px;background:#17171B;overflow:hidden}
.bar{display:block;height:100%;border-radius:3px;transform-origin:left}
.bar-gold{background:var(--gold)}.bar-silver{background:#BFC3CA}.bar-dim{background:#5A5A64}
.sgrid{margin-top:30px;display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}
.stile{border:1px solid var(--line);border-radius:14px;background:var(--panel);padding:22px;display:flex;flex-direction:column;gap:6px}
.stile-v{font-size:44px;line-height:1}
.stile .muted{font-size:13px}
.hist-wrap{display:flex;flex-wrap:wrap;gap:56px;padding-bottom:120px}
.hist{flex:999 1 560px;min-width:0;display:flex;flex-direction:column;gap:22px}
.tscroll{overflow-x:auto}
.ftable{width:100%;min-width:560px;border-collapse:collapse}
.ftable th{font-size:11px;letter-spacing:.22em;color:var(--dim);text-align:left;padding:0 6px 14px;font-weight:700;border-bottom:1px solid var(--line)}
.ftable th.r{text-align:right}
.ftable td{padding:16px 6px;border-bottom:1px solid var(--line);vertical-align:middle}
.td-opp{font-size:22px;font-weight:700}
.td-opp a{color:var(--text)}.td-opp a:hover{color:var(--gold2)}
.td-m{font-size:13px;font-weight:600;letter-spacing:.08em;color:#BFC3CA}
.td-e{font-size:13px;color:var(--muted);text-align:right}
.td-e span{display:block;font-size:12px;color:var(--dim)}
.reigns{flex:1 1 300px;display:flex;flex-direction:column;gap:16px}
.reigns h2+.reign,.reigns .reign+h2{margin-top:0}
.reigns .reign+h2{margin-top:18px}
.award{display:inline-block;margin-left:8px;padding:3px 8px;border-radius:999px;font:700 10px var(--ui,Inter);letter-spacing:.14em;border:1px solid rgba(201,162,74,.5);color:var(--gold2);background:rgba(201,162,74,.08)}
.award-kotn{border-color:rgba(240,122,126,.5);color:#F5A3A6;background:rgba(240,122,126,.08)}
.award-potn{border-color:rgba(127,176,255,.45);color:#A9C8FF;background:rgba(127,176,255,.08)}
.fnick{display:block;margin-top:6px;font:700 italic 24px var(--d);letter-spacing:.04em;color:var(--gold2)}
.fquote{margin:14px 0 0;padding-left:16px;border-left:3px solid var(--gold);font-size:17px;font-style:italic;color:#D7D7DC;max-width:560px}
.fshopbadge{margin-left:10px;border:1px solid rgba(201,162,74,.5);background:rgba(201,162,74,.1);color:var(--gold2);padding:6px 12px;border-radius:999px;font-size:11px;font-weight:700;letter-spacing:.18em}
.fstyle-gold .av-hero{box-shadow:0 0 0 3px var(--gold),0 0 0 9px rgba(201,162,74,.18)}
.fstyle-glow .fhero-name{text-shadow:0 0 28px rgba(226,194,122,.55)}
.fstyle-glow .av-hero{box-shadow:0 0 40px rgba(226,194,122,.45)}
.fstyle-crimson{background:radial-gradient(70% 90% at 15% 30%,rgba(229,72,77,.18),rgba(8,8,10,0) 60%)}
.fstyle-crimson .fhero-name{color:#FFE4E5}
.fstyle-ice{background:radial-gradient(70% 90% at 15% 30%,rgba(127,176,255,.18),rgba(8,8,10,0) 60%)}
.fstyle-ice .fhero-name{color:#E6F0FF}
.fstyle-emerald{background:radial-gradient(70% 90% at 15% 30%,rgba(63,191,127,.18),rgba(8,8,10,0) 60%)}
.fstyle-emerald .fhero-name{color:#E3FFF0}
.fstyle-neon{background:radial-gradient(70% 90% at 15% 30%,rgba(224,79,216,.2),rgba(58,15,99,.12) 45%,rgba(8,8,10,0) 65%)}
.fstyle-neon .fhero-name{color:#FFE6FD;text-shadow:0 0 24px rgba(224,79,216,.45)}
.fstyle-royal{background:radial-gradient(70% 90% at 15% 30%,rgba(139,124,240,.2),rgba(8,8,10,0) 60%)}
.fstyle-royal .fhero-name{color:#EEEAFF}
.fstyle-royal .av-hero{box-shadow:0 0 0 3px #8B7CF0,0 0 0 7px rgba(201,162,74,.35)}
.fstyle-blackout{background:linear-gradient(180deg,#000,rgba(8,8,10,0))}
.fstyle-blackout .fhero-name{color:#FFFFFF}
.fstyle-blackout .av-hero{filter:grayscale(1);box-shadow:0 0 0 3px #D4D4D4}
.fstyle-booster{background:radial-gradient(70% 90% at 15% 30%,rgba(244,127,255,.22),rgba(88,101,242,.1) 45%,rgba(8,8,10,0) 65%)}
.fstyle-booster .fhero-name{color:#FFE9FF;text-shadow:0 0 22px rgba(244,127,255,.4)}
.ftheme-booster{--gold:#F47FFF;--gold2:#FFC2FF}
.ftitle{display:inline-block;font-size:11px;font-weight:800;letter-spacing:.08em;color:#fff;background:linear-gradient(90deg,#B8202E,#0A2247);border:1px solid rgba(255,255,255,.55);border-radius:999px;padding:3px 11px;margin-left:6px;vertical-align:middle}
/* Freedom 12: stars and stripes across the whole fighter box */
.fstyle-freedom{background:linear-gradient(180deg,rgba(10,34,71,.93),rgba(10,34,71,.78) 70%,rgba(8,8,10,.95)),repeating-linear-gradient(180deg,#B8202E 0 26px,#F5F0E4 26px 52px);border-bottom:3px solid #B8202E;position:relative}
.fstyle-freedom::before{content:"";position:absolute;inset:0 55% 0 0;background-image:radial-gradient(circle,#fff 0 1.3px,transparent 1.7px);background-size:24px 24px;opacity:.28;pointer-events:none}
.fstyle-freedom::after{content:"★ FREEDOM 12 ★";position:absolute;right:max(16px,4vw);top:18px;font:800 12px Inter,system-ui,sans-serif;letter-spacing:.24em;color:#E9C878;pointer-events:none}
.fstyle-freedom .fhero-name{color:#fff;text-shadow:0 3px 0 #B8202E,0 10px 24px rgba(0,0,0,.5)}
.fstyle-freedom .av-hero{box-shadow:0 0 0 3px #fff,0 0 0 7px #B8202E,0 0 0 10px #13336B}
.ftheme-freedom{--gold:#E0414F;--gold2:#F5F0E4}
.ftheme-freedom .ftile,.ftheme-freedom .tile{box-shadow:inset 0 3px 0 #E0414F}
.ftheme-freedom .ftile:nth-child(2n),.ftheme-freedom .tile:nth-child(2n){box-shadow:inset 0 3px 0 #F5F0E4}
.ftheme-freedom .ftile:nth-child(3n),.ftheme-freedom .tile:nth-child(3n){box-shadow:inset 0 3px 0 #4C7BD9}
/* New Year 2027: midnight sky, fireworks and confetti */
.fstyle-newyear{--nyfw:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 200 200'%3E%3Cpath d='M128 100L181 100M127 107L191 124M124 114L170 140M120 120L166 166M114 124L140 170M107 127L124 191M100 128L100 181M93 127L76 191M86 124L60 170M80 120L34 166M76 114L30 140M73 107L9 124M72 100L19 100M73 93L9 76M76 86L30 60M80 80L34 34M86 76L60 30M93 73L76 9M100 72L100 19M107 73L124 9M114 76L140 30M120 80L166 34M124 86L170 60M127 93L191 76M117 102L150 107M116 107L154 122M114 111L140 131M111 114L135 146M107 116L119 146M102 117L108 158M98 117L93 150M93 116L78 154M89 114L69 140M86 111L54 135M84 107L54 119M83 102L42 108M83 98L50 93M84 93L46 78M86 89L60 69M89 86L65 54M93 84L81 54M98 83L92 42M102 83L107 50M107 84L122 46M111 86L131 60M114 89L146 65M116 93L146 81M117 98L158 92' stroke='%23FFD66E' stroke-width='2' stroke-linecap='round' stroke-dasharray='30 5 1 6' opacity='.8'/%3E%3C/svg%3E"),url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 200 200'%3E%3Cpath d='M128 100L181 100M127 107L191 124M124 114L170 140M120 120L166 166M114 124L140 170M107 127L124 191M100 128L100 181M93 127L76 191M86 124L60 170M80 120L34 166M76 114L30 140M73 107L9 124M72 100L19 100M73 93L9 76M76 86L30 60M80 80L34 34M86 76L60 30M93 73L76 9M100 72L100 19M107 73L124 9M114 76L140 30M120 80L166 34M124 86L170 60M127 93L191 76M117 102L150 107M116 107L154 122M114 111L140 131M111 114L135 146M107 116L119 146M102 117L108 158M98 117L93 150M93 116L78 154M89 114L69 140M86 111L54 135M84 107L54 119M83 102L42 108M83 98L50 93M84 93L46 78M86 89L60 69M89 86L65 54M93 84L81 54M98 83L92 42M102 83L107 50M107 84L122 46M111 86L131 60M114 89L146 65M116 93L146 81M117 98L158 92' stroke='%23FF7AC4' stroke-width='2' stroke-linecap='round' stroke-dasharray='30 5 1 6' opacity='.8'/%3E%3C/svg%3E"),url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 200 200'%3E%3Cpath d='M128 100L181 100M127 107L191 124M124 114L170 140M120 120L166 166M114 124L140 170M107 127L124 191M100 128L100 181M93 127L76 191M86 124L60 170M80 120L34 166M76 114L30 140M73 107L9 124M72 100L19 100M73 93L9 76M76 86L30 60M80 80L34 34M86 76L60 30M93 73L76 9M100 72L100 19M107 73L124 9M114 76L140 30M120 80L166 34M124 86L170 60M127 93L191 76M117 102L150 107M116 107L154 122M114 111L140 131M111 114L135 146M107 116L119 146M102 117L108 158M98 117L93 150M93 116L78 154M89 114L69 140M86 111L54 135M84 107L54 119M83 102L42 108M83 98L50 93M84 93L46 78M86 89L60 69M89 86L65 54M93 84L81 54M98 83L92 42M102 83L107 50M107 84L122 46M111 86L131 60M114 89L146 65M116 93L146 81M117 98L158 92' stroke='%237EC8FF' stroke-width='2' stroke-linecap='round' stroke-dasharray='30 5 1 6' opacity='.8'/%3E%3C/svg%3E"),url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 200 200'%3E%3Cpath d='M128 100L181 100M127 107L191 124M124 114L170 140M120 120L166 166M114 124L140 170M107 127L124 191M100 128L100 181M93 127L76 191M86 124L60 170M80 120L34 166M76 114L30 140M73 107L9 124M72 100L19 100M73 93L9 76M76 86L30 60M80 80L34 34M86 76L60 30M93 73L76 9M100 72L100 19M107 73L124 9M114 76L140 30M120 80L166 34M124 86L170 60M127 93L191 76M117 102L150 107M116 107L154 122M114 111L140 131M111 114L135 146M107 116L119 146M102 117L108 158M98 117L93 150M93 116L78 154M89 114L69 140M86 111L54 135M84 107L54 119M83 102L42 108M83 98L50 93M84 93L46 78M86 89L60 69M89 86L65 54M93 84L81 54M98 83L92 42M102 83L107 50M107 84L122 46M111 86L131 60M114 89L146 65M116 93L146 81M117 98L158 92' stroke='%23B28CFF' stroke-width='2' stroke-linecap='round' stroke-dasharray='30 5 1 6' opacity='.8'/%3E%3C/svg%3E");position:relative;overflow:hidden;border-bottom:3px solid #F2C960;background:radial-gradient(60% 90% at 82% 10%,rgba(150,70,220,.42),transparent 70%),radial-gradient(50% 60% at 40% 110%,rgba(242,201,96,.2),transparent 70%),linear-gradient(180deg,#1E1654,#0E0B2E 60%,#08080A)}
.fstyle-newyear>*{position:relative;z-index:1}
.fstyle-newyear::before,.fstyle-newyear::after{position:absolute;pointer-events:none}
.fstyle-newyear::before{content:"";z-index:0;right:0;top:0;width:min(620px,100%);height:100%;background-repeat:no-repeat;background-image:var(--nyfw);background-size:240px 240px,170px 170px,200px 200px,120px 120px;background-position:86% 30%,34% 12%,100% 84%,48% 72%;animation:nyfw 5s ease-in-out infinite alternate}
.fstyle-newyear::after{content:"★ NEW YEAR 2027 ★";z-index:1;right:max(16px,4vw);top:18px;font:800 12px Inter,system-ui,sans-serif;letter-spacing:.24em;color:#FFE8AA}
.fstyle-newyear .fhero-name{color:#fff;text-shadow:0 3px 0 #703ED6,0 0 30px rgba(242,201,96,.45)}
.fstyle-newyear .av-hero{box-shadow:0 0 0 3px #FFE8AA,0 0 0 7px #7C56E0,0 0 0 10px #1E1654,0 0 44px rgba(242,201,96,.4)}
@keyframes nyfw{from{opacity:.45;transform:scale(.96)}to{opacity:.95;transform:scale(1.03)}}
@media (max-width:700px){.fstyle-newyear::before{background-size:170px 170px,110px 110px,170px 170px,100px 100px;background-position:100% 7%,34% 9%,108% 90%,62% 99%}}
@media (prefers-reduced-motion:reduce){.fstyle-newyear::before{animation:none}}
.ftheme-newyear{--gold:#F2C960;--gold2:#FFE8AA}
.ftheme-newyear .ftile,.ftheme-newyear .tile{box-shadow:inset 0 3px 0 #F2C960}
.ftheme-newyear .ftile:nth-child(2n),.ftheme-newyear .tile:nth-child(2n){box-shadow:inset 0 3px 0 #7C56E0}
.ftheme-newyear .ftile:nth-child(3n),.ftheme-newyear .tile:nth-child(3n){box-shadow:inset 0 3px 0 #FF7AC4}
.fboost{display:inline-block;font-size:11px;font-weight:800;letter-spacing:.08em;color:#FFC2FF;background:rgba(244,127,255,.14);border:1px solid rgba(244,127,255,.5);border-radius:999px;padding:3px 10px;margin-left:6px;vertical-align:middle}
/* Profile Theme across the whole fighter page: accents, tabs, numbers and links use the theme colour */
.ftheme-crimson{--gold:#E5534B;--gold2:#FF9A92}
.ftheme-ice{--gold:#6CC6EA;--gold2:#B8E6F8}
.ftheme-emerald{--gold:#3FBF7F;--gold2:#8EE6B8}
.ftheme-neon{--gold:#E04FD8;--gold2:#F7A3F2}
.ftheme-royal{--gold:#8B7CF0;--gold2:#C3B9FF}
.ftheme-blackout{--gold:#D4D4D4;--gold2:#FFFFFF}
.ftheme .tiles,.ftheme .ftabs{border-color:color-mix(in srgb,var(--gold) 35%,transparent)}
.ftheme .ftile,.ftheme .tile{box-shadow:inset 0 2px 0 color-mix(in srgb,var(--gold) 55%,transparent)}
.ftheme a{color:var(--gold2)}
.podium{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;align-items:end;max-width:720px}
.pod{background:var(--panel,#0C0C0F);border:1px solid var(--line2,#24242A);border-radius:12px;padding:14px 10px;text-align:center;display:flex;flex-direction:column;gap:4px;min-width:0}
.pod1{border-color:var(--gold);padding-block:22px}
.pod-place{font-size:28px;line-height:1;color:var(--gold)}
.pod-name{font-weight:700;overflow-wrap:anywhere}
.pod-prize{font-size:12px;color:var(--gold2);font-weight:700}
.pullweek{margin-top:14px;display:flex;gap:8px;flex-wrap:wrap;align-items:center}
/* ---------- commentary desk ---------- */
.ctools{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;flex-wrap:wrap;padding-bottom:0}
.cpick{display:flex;flex-direction:column;gap:6px;min-width:0;flex:1 1 260px;max-width:460px}
.cpick select{background:#111115;border:1px solid var(--line2,#24242A);border-radius:8px;color:var(--text,#F4F4F5);padding:9px 12px;font:14px Inter,system-ui,sans-serif;max-width:100%}
.ccard{display:flex;flex-direction:column;gap:10px}
.cm-sec{display:flex;align-items:center;gap:10px;margin:14px 0 2px}
.cm-sec h2{font-size:22px;letter-spacing:.06em;color:var(--muted,#A1A1AA)}
.cm-sec span{flex:1;height:1px;background:var(--line,#1C1C21)}
.cbout{background:var(--panel,#0C0C0F);border:1px solid var(--line,#1C1C21);border-radius:12px;overflow:hidden}
.cbout.main{border-color:rgba(201,162,74,.55)}
.cbout.next{box-shadow:0 0 0 2px #E5484D}
.cbout.cancelled{opacity:.55}
.cbout-h{width:100%;display:grid;grid-template-columns:40px minmax(0,1fr) auto minmax(0,1fr) 26px;gap:12px;align-items:center;padding:14px 16px;background:none;border:0;color:inherit;cursor:pointer;text-align:left;font:inherit}
.cbout-h:focus-visible{outline:2px solid var(--gold2,#E2C27A);outline-offset:-2px}
.cnum{font-size:24px;color:var(--dim,#868690);text-align:center}
.cside{display:flex;align-items:center;gap:10px;min-width:0}
.cside.b{justify-content:flex-end;text-align:right}
.cside.a .av{box-shadow:0 0 0 2px #E5484D}.cside.b .av{box-shadow:0 0 0 2px #4C8DFF}
.cmin{min-width:0;display:flex;flex-direction:column}
.cn{font-size:22px;line-height:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.cs{font-size:12px;color:var(--muted,#A1A1AA)}
.cvs{display:flex;flex-direction:column;align-items:center;gap:4px;min-width:100px}
.cw{font-size:11px;letter-spacing:.12em;color:var(--muted,#A1A1AA);font-weight:700;text-align:center}
.ctitle{font-size:10px;font-weight:800;letter-spacing:.12em;color:#111;background:var(--gold,#C9A24A);border-radius:999px;padding:2px 8px}
.cst{font-size:11px;font-weight:700;letter-spacing:.04em;text-align:center}
.cst.done{color:#3DD68C}.cst.now{color:#E5484D}.cst.cancel{color:#F07A7E}
.cchev{color:var(--dim,#868690);transition:transform .2s;text-align:center}
.cbout.open .cchev{transform:rotate(180deg)}
@media (max-width:720px){
  .cbout-h{grid-template-columns:28px minmax(0,1fr) 22px;grid-template-areas:"n a c" "n v c" "n b c";gap:6px 10px}
  .cbout-h .cnum{grid-area:n}.cbout-h .cside.a{grid-area:a}.cbout-h .cvs{grid-area:v;align-items:flex-start}
  .cbout-h .cside.b{grid-area:b;justify-content:flex-start;text-align:left;flex-direction:row-reverse}.cbout-h .cchev{grid-area:c}
}
.cpanel{border-top:1px solid var(--line,#1C1C21);padding:18px 16px 20px;display:flex;flex-direction:column;gap:18px}
.ctalk{background:linear-gradient(180deg,rgba(201,162,74,.09),rgba(201,162,74,0));border:1px solid rgba(201,162,74,.3);border-radius:10px;padding:14px 16px}
.ctalk h3{font-size:18px;color:var(--gold,#C9A24A);letter-spacing:.06em;margin:0 0 8px}
.ctalk ul{margin:0;padding-left:18px;display:flex;flex-direction:column;gap:5px;font-size:14px}
.cgrid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.15fr) minmax(0,1fr);gap:16px;align-items:start}
@media (max-width:900px){.cgrid{grid-template-columns:minmax(0,1fr)}}
.ccol{display:flex;flex-direction:column;gap:10px;min-width:0}
.chead{display:flex;gap:12px;align-items:center}
.chead.b{flex-direction:row-reverse;text-align:right}
.cav{width:60px;height:60px}
.cname{font-size:30px;line-height:1}
.cnick{font-size:13px;color:var(--gold2,#E2C27A);font-style:italic}
.carch{display:inline-block;font-size:11px;font-weight:800;letter-spacing:.08em;color:var(--gold2,#E2C27A);background:rgba(201,162,74,.12);border:1px solid rgba(201,162,74,.4);border-radius:999px;padding:2px 9px;margin-top:4px}
.clab{font-size:11px;letter-spacing:.14em;color:var(--dim,#868690);font-weight:700}
.ccol.b .clab,.ccol.b > div{text-align:right}
.chist{display:flex;flex-direction:column;gap:5px}
.ch{display:grid;grid-template-columns:26px minmax(0,1fr) auto;gap:8px;align-items:center;font-size:13px;background:#111115;border:1px solid var(--line,#1C1C21);border-radius:7px;padding:6px 9px}
.ccol.b .ch{grid-template-columns:auto minmax(0,1fr) 26px}
.ch .o{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ch .m{color:var(--dim,#868690);font-size:12px;white-space:nowrap}
.cp{display:inline-grid;place-items:center;min-width:24px;height:22px;padding:0 3px;border-radius:6px;font-weight:800;font-size:11px}
.cp.W{background:rgba(61,214,140,.14);color:#3DD68C;border:1px solid rgba(61,214,140,.4)}
.cp.L{background:rgba(240,122,126,.12);color:#F07A7E;border:1px solid rgba(240,122,126,.4)}
.cp.D{background:rgba(161,161,170,.12);color:#A1A1AA;border:1px solid rgba(161,161,170,.4)}
.clinks{display:flex;gap:6px;flex-wrap:wrap}
.ccol.b .clinks{justify-content:flex-end}
.clinks a{font-size:12px;color:var(--gold2,#E2C27A);text-decoration:none;border:1px solid var(--line2,#24242A);border-radius:6px;padding:4px 9px}
.ctape{display:flex;flex-direction:column;background:#111115;border:1px solid var(--line,#1C1C21);border-radius:10px;overflow:hidden}
.ctr{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1.3fr) minmax(0,1fr);align-items:center;padding:8px 12px;border-bottom:1px solid var(--line,#1C1C21);font-size:14px;font-variant-numeric:tabular-nums}
.ctr .l{text-align:right}.ctr .r{text-align:left}
.ctr .c{text-align:center;font-size:11px;letter-spacing:.12em;color:var(--dim,#868690);font-weight:700}
.ctr .better{color:var(--gold2,#E2C27A);font-weight:700}
.ctr.chr{background:var(--panel,#0C0C0F);font:800 16px "Barlow Condensed",Impact,sans-serif;letter-spacing:.04em}
.ctr.chr .l{color:#E5484D}.ctr.chr .r{color:#4C8DFF}
.cbars{display:grid;grid-template-columns:1fr 1fr;gap:2px;height:5px;margin-top:4px}
.cbars i{display:block;height:100%;border-radius:3px}
.cbars .ba{background:#E5484D;justify-self:end}.cbars .bb{background:#4C8DFF}
.cfoot{font-size:11px;color:var(--dim,#868690);padding:8px 12px;margin:0}
.cextra{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px}
.cbox{background:#111115;border:1px solid var(--line,#1C1C21);border-radius:10px;padding:12px 14px;display:flex;flex-direction:column;gap:6px;font-size:14px;min-width:0}
.cbox h3{font-size:16px;letter-spacing:.08em;color:var(--muted,#A1A1AA);margin:0}
.codds{display:flex;justify-content:space-between;font-size:24px}
.codds .ca{color:#E5484D}.codds .cb{color:#4C8DFF}
.csplit{display:flex;height:8px;border-radius:4px;overflow:hidden}
.csplit i:first-child{background:#E5484D}.csplit i:last-child{background:#4C8DFF}
.cnotes{width:100%;resize:vertical;background:#08080A;border:1px solid var(--line2,#24242A);border-radius:8px;color:var(--text,#F4F4F5);font:14px Inter,system-ui,sans-serif;padding:9px}
.small{font-size:12px}
.ctitlebar{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;border-top:1px dashed var(--line2,#24242A);padding-top:12px}
.clink{margin:0;font-size:13px}.clink a{color:var(--gold2,#E2C27A)}
.lvtape{margin:-11px 12px 14px;border:1px solid var(--line,#1C1C21);border-top:0;border-radius:0 0 12px 12px;background:var(--panel,#0C0C0F);position:relative}
.lvtape summary{cursor:pointer;list-style:none;padding:10px 14px 8px;font-size:11px;font-weight:700;letter-spacing:.14em;color:var(--gold2,#E2C27A);text-align:center}
.lvtape summary::-webkit-details-marker{display:none}
.lvtape summary::after{content:" ▾"}
.lvtape[open] summary::after{content:" ▴"}
.lvtape summary:focus-visible{outline:2px solid var(--gold2,#E2C27A);outline-offset:-2px}
.lt{padding:0 12px 12px;display:flex;flex-direction:column}
.lt-r{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr) minmax(0,1fr);align-items:center;gap:8px;padding:7px 4px;border-bottom:1px solid var(--line,#1C1C21);font-size:14px;font-variant-numeric:tabular-nums}
.lt-r .l{text-align:right;display:flex;justify-content:flex-end}.lt-r .r{text-align:left;display:flex;justify-content:flex-start}
.lt-r .c{text-align:center;font-size:10px;letter-spacing:.12em;color:var(--dim,#868690);font-weight:700}
.lt-r .better{color:var(--gold2,#E2C27A);font-weight:700}
.lt-h{font:800 15px "Barlow Condensed",Impact,sans-serif;letter-spacing:.04em;border-bottom-color:var(--line2,#24242A)}
.lt-r .sbform{margin:0}
.lt-f{margin:10px 0 0;text-align:center;font-size:13px}.lt-f a{color:var(--gold2,#E2C27A)}
@media (max-width:520px){.lt-r{font-size:13px;gap:4px}.lt-r .sbform .pill{min-width:16px;padding:0 2px}}
.mythemes{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.mytheme{background:var(--panel,#0C0C0F);border:1px solid var(--line2,#24242A);border-radius:12px;padding:10px;display:flex;flex-direction:column;gap:8px;align-items:stretch}
.mytheme.on{border-color:var(--gold);box-shadow:0 0 0 1px var(--gold)}
.mytheme.locked{opacity:.5}
.mt-sw{height:44px;border-radius:8px;display:block}
.mytheme b{font-size:18px;line-height:1}
.mytheme .btn{justify-content:center;text-align:center}
.snotes{margin-top:22px}
.snotes-in{border:1px solid rgba(240,122,126,.35);background:linear-gradient(180deg,rgba(240,122,126,.06),rgba(240,122,126,0) 140px);border-radius:14px;padding:18px;display:flex;flex-direction:column;gap:14px}
.snotes-h{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap}
.nlock{font-size:11px;font-weight:800;letter-spacing:.1em;color:#F07A7E;border:1px solid rgba(240,122,126,.4);border-radius:999px;padding:3px 10px}
.nadd{display:flex;flex-direction:column;gap:8px;background:var(--panel,#0C0C0F);border:1px solid var(--line2,#24242A);border-radius:10px;padding:12px}
.nadd textarea,.nedit{width:100%;resize:vertical;background:#111115;border:1px solid var(--line2,#24242A);border-radius:8px;color:var(--text,#F4F4F5);font:14px Inter,system-ui,sans-serif;padding:10px}
.nrow{display:flex;gap:8px;flex-wrap:wrap;align-items:center;justify-content:space-between}
.ntags{display:flex;gap:6px;flex-wrap:wrap}
.ntag{font-size:11px;font-weight:700;letter-spacing:.06em;padding:3px 10px;border-radius:999px;border:1px solid var(--line2,#24242A);color:var(--muted,#A1A1AA);background:none;cursor:pointer;text-decoration:none;display:inline-block}
.ntag.on{color:#111}
.nt-general.on,.nt-all.on{background:#A1A1AA;border-color:#A1A1AA}
.nt-behaviour.on{background:#F07A7E;border-color:#F07A7E}
.nt-matchmaking.on{background:#7FB0FF;border-color:#7FB0FF}
.nt-watch.on{background:#F5B455;border-color:#F5B455}
.nt-positive.on{background:#3DD68C;border-color:#3DD68C}
.nlist{display:flex;flex-direction:column;gap:10px}
.nitem{background:var(--panel,#0C0C0F);border:1px solid var(--line,#1C1C21);border-radius:10px;padding:12px 14px;display:flex;flex-direction:column;gap:6px}
.nitem.pinned{border-color:rgba(201,162,74,.5)}
.nmeta{display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:12px;color:var(--dim,#868690)}
.nmeta b{color:var(--text,#F4F4F5);font-weight:600}
.ntext{font-size:14px;white-space:pre-wrap;overflow-wrap:anywhere}
.nacts{display:flex;gap:6px;flex-wrap:wrap}
.nfilter{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px}
.ninput{flex:1 1 220px;min-width:0;background:#111115;border:1px solid var(--line2,#24242A);border-radius:8px;color:var(--text,#F4F4F5);padding:8px 12px;font:14px Inter,system-ui,sans-serif}
.ntable{overflow-x:auto;border:1px solid var(--line2,#24242A);border-radius:10px;margin-top:12px}
.ntable table{border-collapse:collapse;width:100%;min-width:640px;font-size:14px}
.ntable th,.ntable td{text-align:left;padding:10px 14px;border-bottom:1px solid var(--line,#1C1C21);vertical-align:top}
.ntable th{font-size:11px;letter-spacing:.12em;color:var(--dim,#868690)}
.ntable tr:last-child td{border-bottom:0}
.nwho{white-space:nowrap;font-weight:600}
.farch{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px;margin:8px 0 2px;max-width:60ch}
.farch-tag{font-size:12px;font-weight:800;letter-spacing:.08em;color:var(--gold2);background:color-mix(in srgb,var(--gold) 14%,transparent);border:1px solid color-mix(in srgb,var(--gold) 45%,transparent);border-radius:999px;padding:3px 11px;white-space:nowrap}
.farch-about{font-size:13px;color:var(--muted)}
.themebanner{display:block;width:100%;height:auto;max-width:800px;margin:32px auto 0;border-radius:10px;border:1px solid color-mix(in srgb,var(--gold) 40%,transparent)}
.spot{display:flex;flex-wrap:wrap;align-items:center;gap:22px 32px;padding:30px 34px;border:1px solid #3A311B;border-radius:20px;color:var(--text);background:radial-gradient(120% 120% at 0% 0%,rgba(201,162,74,.16),rgba(8,8,10,0) 55%),var(--panel);transition:border-color .35s,transform .35s var(--ease)}
.spot:hover{color:var(--text);border-color:#5A4A22;transform:translateY(-3px)}
.spot-name{font-size:48px;line-height:.9}
.spot-meta{display:flex;flex-direction:column;gap:8px;flex:1;min-width:200px}
.spot-rec{font-size:34px;color:var(--muted)}
.hof-wrap{padding-top:64px;padding-bottom:120px;display:flex;flex-direction:column;gap:28px}
.hof-feature{position:relative;overflow:hidden;display:flex;flex-wrap:wrap;gap:40px;padding:48px;border:1px solid #3A311B;border-radius:22px;color:var(--text);background:radial-gradient(120% 120% at 0% 0%,rgba(201,162,74,.18),rgba(8,8,10,0) 55%),var(--panel);transition:border-color .35s,transform .35s var(--ease)}
.hof-feature:hover{color:var(--text);border-color:#5A4A22;transform:translateY(-3px)}
.hof-side{flex:1 1 280px;display:flex;flex-direction:column;gap:22px}
.hof-name{font-size:84px;line-height:.85}
.hof-side .feature-stats{gap:22px;flex-wrap:wrap}
.hof-side .feature-stats strong{white-space:nowrap}
.hof-main{flex:999 1 380px;display:flex;flex-direction:column;justify-content:center;gap:22px}
.hof-notes{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:14px}
.hof-notes li{display:flex;gap:16px;align-items:baseline;font:700 32px/1.05 var(--d)}
.hof-notes li span{color:var(--gold);font-size:16px}
.hof-notes-sm{padding-top:18px;border-top:1px solid var(--line);gap:10px}
.hof-notes-sm li{font:500 16px/1.4 var(--ui,Inter);color:#D7D7DC}
.hof-notes-sm li span{font-size:11px}
.hof-belts{display:flex;flex-wrap:wrap;gap:10px}
.hof-belt{border:1px solid rgba(201,162,74,.45);background:rgba(201,162,74,.08);color:var(--gold2);padding:8px 14px;border-radius:999px;font-size:12px;font-weight:700;letter-spacing:.16em}
.hof-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:28px}
.hof-card{display:flex;flex-direction:column;gap:18px;padding:30px;border:1px solid var(--line2);border-radius:18px;background:var(--panel);color:var(--text);transition:border-color .35s,transform .35s var(--ease)}
.hof-card:hover{color:var(--text);border-color:#4A3D1E;transform:translateY(-3px)}
.hof-head{display:flex;align-items:center;gap:16px}
.hof-who{display:flex;flex-direction:column;gap:6px;min-width:0}
.hof-who .eyebrow{font-size:11px;letter-spacing:.2em}
.hof-cname{font-size:36px;line-height:.9}
.hof-rec{margin-left:auto;font-size:24px;color:var(--muted)}
@media (max-width:640px){.hof-feature{padding:30px 22px}.hof-name{font-size:56px}.hof-notes li{font-size:24px}}
.reigns h2{margin-bottom:6px}
.reign{border:1px solid var(--line2);border-radius:16px;padding:24px;background:var(--panel);display:flex;flex-direction:column;gap:10px;transition:border-color .35s,transform .35s var(--ease)}
.reign:hover{border-color:#4A3D1E;transform:translateY(-3px)}
.reign-now{background:radial-gradient(120% 100% at 0% 0%,rgba(201,162,74,.12),rgba(8,8,10,0) 60%),var(--panel)}
.reign-tag{font-size:11px;font-weight:700;letter-spacing:.24em;color:var(--dim)}
.reign-now .reign-tag{color:var(--gold)}
.reign-t{font-size:26px;font-weight:700;line-height:1}
.reign .muted{font-size:13px}

/* titles */
.lin{display:flex;align-items:center;gap:16px;padding:16px 6px;border-bottom:1px solid var(--line);transition:background .25s}
.lin:hover{background:var(--panel2)}
.lin-n{font-size:26px;width:36px;color:#71717A}
.lin-now .lin-n{color:var(--gold)}
.lin-t{flex:1;min-width:0;display:flex;flex-direction:column;gap:2px}
.lin-name{font-size:24px;font-weight:700;color:var(--text)}
.lin-name:hover{color:var(--gold2)}
.lin-t .muted{font-size:13px}
.lin-r{display:flex;flex-direction:column;align-items:flex-end;gap:6px;font-size:13px;text-align:right}
.head + .list{margin-top:36px}

/* timeline */
.timeline{position:relative;margin-top:48px}
.tl-line{position:absolute;left:0;right:0;top:7px;height:1px;background:linear-gradient(90deg,var(--gold),#3A3A42)}
.tl{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:32px}
.tl-item{display:flex;flex-direction:column;gap:12px}
.tl-dot{width:15px;height:15px;border-radius:50%;background:var(--bg);border:2px solid var(--gold)}
.tl-when{font-size:11px;font-weight:700;letter-spacing:.2em;color:var(--muted);margin-top:8px}
.tl-name{font-size:32px;line-height:.95;color:var(--text)}
.tl-name:hover{color:var(--gold2)}
.tl-how{font-size:14px}

/* join */
.join{position:relative;overflow:hidden;border-top:1px solid var(--line);background:radial-gradient(60% 120% at 50% 100%,rgba(201,162,74,.15) 0%,rgba(8,8,10,0) 70%),var(--bg)}
.join-in{padding-top:120px;padding-bottom:120px;display:flex;flex-direction:column;align-items:center;gap:30px;text-align:center}
.join-big{margin:0;font-size:clamp(56px,9vw,128px);line-height:.84}
.join-p{margin:0;max-width:520px;font-size:16px;line-height:1.6}

/* footer */
.foot{border-top:1px solid var(--line)}
.foot-in{padding-top:28px;padding-bottom:28px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:16px;font-size:13px;color:var(--dim)}
.foot-brand{display:flex;align-items:center;gap:12px}

/* load-in */
@keyframes logoIn{from{opacity:0;transform:scale(.9) rotate(-8deg)}to{opacity:1;transform:none}}
@keyframes trackIn{from{opacity:0;letter-spacing:.42em;filter:blur(8px)}to{opacity:1;filter:none}}
@keyframes trackInSm{from{opacity:0;letter-spacing:.24em;filter:blur(6px)}to{opacity:1;filter:none}}
@keyframes fadeUp{from{opacity:0;transform:translateY(16px)}to{opacity:1;transform:none}}
@keyframes scaleIn{from{opacity:0;transform:scale(.92)}to{opacity:1;transform:none}}
@keyframes ruleIn{from{transform:scaleX(0)}to{transform:scaleX(1)}}
@keyframes cue{0%{transform:translateY(-100%)}100%{transform:translateY(220%)}}
@keyframes ticker{from{transform:translateX(0)}to{transform:translateX(-50%)}}
@keyframes blink{0%,100%{opacity:1}50%{opacity:.25}}
@keyframes breathe{0%,100%{opacity:1;transform:scale(1)}50%{opacity:.7;transform:scale(1.06)}}
@keyframes shine{0%{transform:translateX(-100%)}40%,100%{transform:translateX(100%)}}
@keyframes panelIn{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
.l-logo{animation:logoIn 1.4s var(--ease) both}
.l-name{animation:trackIn 1.6s var(--ease) .35s both}
.l-sub{animation:fadeUp 1s var(--ease) .9s both}
.l-rule{transform-origin:center;animation:ruleIn 1.1s var(--ease) 1.1s both}
.l-chip{animation:fadeUp 1s var(--ease) 1.35s both}
.l-cue{animation:fadeUp 1s var(--ease) 1.7s both}
.l-title{animation:trackInSm 1.3s var(--ease) .1s both}
.l-badge{animation:scaleIn 1.1s var(--ease) both}
.l-up{animation:fadeUp .9s var(--ease) .35s both}
.l-up2{animation:fadeUp .9s var(--ease) .55s both}

/* scroll-linked (Chrome / Edge). Other browsers use site.js. */
@keyframes navSolid{from{background:rgba(8,8,10,0);border-color:rgba(36,36,42,0)}to{background:rgba(8,8,10,.92);border-color:rgba(36,36,42,1)}}
@keyframes heroOut{to{opacity:0;transform:translateY(-90px) scale(.82)}}
@keyframes nameOut{to{opacity:0;letter-spacing:.3em;transform:translateY(-40px)}}
@keyframes parallax{to{transform:translate(-50%,280px)}}
@keyframes markUp{to{transform:translateY(-160px)}}
@keyframes glowOut{to{opacity:0;transform:scale(1.25)}}
@keyframes fheroOut{to{opacity:.15;transform:translateY(-60px)}}
@keyframes reveal{from{opacity:0;transform:translateY(56px)}to{opacity:1;transform:none}}
@keyframes fromLeft{from{opacity:0;transform:translateX(-140px)}to{opacity:1;transform:none}}
@keyframes fromRight{from{opacity:0;transform:translateX(140px)}to{opacity:1;transform:none}}
@keyframes vsIn{from{opacity:0;transform:scale(2.6)}to{opacity:1;transform:none}}
@keyframes lineDraw{from{transform:scaleX(0)}to{transform:scaleX(1)}}
@keyframes bigRise{from{transform:translateY(120px);opacity:0}to{transform:none;opacity:1}}
@supports (animation-timeline: view()){
  .over-hero .nav{animation:navSolid linear both;animation-timeline:scroll(root);animation-range:0 420px}
  .s-hero{animation:heroOut linear both;animation-timeline:scroll(root);animation-range:0 620px}
  .s-name{animation:nameOut linear both;animation-timeline:scroll(root);animation-range:60px 640px}
  .s-mark-par{animation:parallax linear both;animation-timeline:scroll(root);animation-range:0 900px}
  .s-glow{animation:glowOut linear both;animation-timeline:scroll(root);animation-range:0 700px}
  .s-mark{animation:markUp linear both;animation-timeline:scroll(root);animation-range:0 800px}
  .s-fhero{animation:fheroOut linear both;animation-timeline:scroll(root);animation-range:140px 660px}
  .rv{animation:reveal linear both;animation-timeline:view();animation-range:entry 0% cover 24%}
  .rv2{animation:reveal linear both;animation-timeline:view();animation-range:entry 8% cover 30%}
  .rv3{animation:reveal linear both;animation-timeline:view();animation-range:entry 16% cover 36%}
  .rv4{animation:reveal linear both;animation-timeline:view();animation-range:entry 24% cover 42%}
  .sl{animation:fromLeft linear both;animation-timeline:view();animation-range:entry 0% cover 40%}
  .sr{animation:fromRight linear both;animation-timeline:view();animation-range:entry 0% cover 40%}
  .vs{animation:vsIn linear both;animation-timeline:view();animation-range:entry 20% cover 45%}
  .draw{transform-origin:left;animation:lineDraw linear both;animation-timeline:view();animation-range:entry 10% cover 40%}
  .bar{animation:lineDraw linear both;animation-timeline:view();animation-range:entry 10% cover 40%}
  .big{animation:bigRise linear both;animation-timeline:view();animation-range:entry 0% cover 35%}
}
/* fallback reveal for browsers without scroll timelines */
.no-sdt .rv,.no-sdt .rv2,.no-sdt .rv3,.no-sdt .rv4,.no-sdt .sl,.no-sdt .sr,.no-sdt .vs,.no-sdt .big{opacity:0;transform:translateY(40px);transition:opacity .9s var(--ease),transform .9s var(--ease)}
.no-sdt .sl{transform:translateX(-80px)}.no-sdt .sr{transform:translateX(80px)}.no-sdt .vs{transform:scale(2)}
.no-sdt .rv2{transition-delay:.08s}.no-sdt .rv3{transition-delay:.16s}.no-sdt .rv4{transition-delay:.24s}
.no-sdt .in{opacity:1!important;transform:none!important}
.no-sdt .bar,.no-sdt .draw{transform:scaleX(0);transition:transform 1.2s var(--ease)}
.no-sdt .bar.in,.no-sdt .draw.in{transform:scaleX(1)!important}

/* phones */
@media (max-width:700px){
  .tabs{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;-webkit-mask:linear-gradient(90deg,#000 85%,transparent);mask:linear-gradient(90deg,#000 85%,transparent);padding-right:40px}
  .tabs::-webkit-scrollbar{display:none}
  .wrap{padding-left:16px;padding-right:16px}
  .nav .btn{padding:9px 14px;min-height:40px;font-size:12px}
  .over-hero main{margin-top:-68px}
  .block{padding:72px 0}
  #event{padding-top:80px}
  .corner{padding:32px 24px}
  .vs{flex-basis:100%;padding:4px 0;font-size:40px}
  .corner-b{align-items:flex-start;text-align:left;border-right:0;border-left:3px solid var(--bluec)}
  .corner-b .corner-stats{flex-direction:row-reverse;justify-content:flex-end}
  .countdown>div{min-width:64px}
  .card-row{grid-template-columns:1fr}
  .card-weight{text-align:left}
  .res-w{min-width:0;text-align:left}
  .nums{grid-template-columns:1fr 1fr}
  .num{padding:36px 4px}
  .num-v{font-size:56px}
  .feature{padding:30px 24px}
  .feature-name{font-size:52px}
  .fhero-record{font-size:84px}
  .rank-row .av,.p4p-row .av{display:none}
  .rank-row,.p4p-row{gap:12px}
  .rank-name,.p4p-name{font-size:21px;white-space:normal;overflow-wrap:anywhere}
  .rank-n{width:32px;font-size:28px}
  .fhero-in{padding-top:56px}
  .phero-in{padding-top:64px}
  .phero-mark,.fhero-mark{font-size:260px}
  .lin-r .muted{display:none}
}
/* ===== stand-out layer: scroll motion, shine, glare ===== */
.block{position:relative}
.block>*:not(.drift){position:relative;z-index:1}
.drift{position:absolute;z-index:0;top:46px;left:-4%;font:800 clamp(120px,19vw,260px)/.8 var(--d);letter-spacing:-.01em;white-space:nowrap;color:transparent;-webkit-text-stroke:1px rgba(201,162,74,.10);pointer-events:none;user-select:none;will-change:transform}
.drift-rev{left:auto;right:-4%}

/* scroll progress line under the nav */
.nav::after{content:"";position:absolute;left:0;right:0;bottom:-1px;height:2px;background:linear-gradient(90deg,var(--gold),#F3DDA6);transform-origin:left;transform:scaleX(var(--progress,0))}

/* gold shine across the big titles */
@keyframes shimmer{0%{background-position:120% 0}30%,100%{background-position:-20% 0}}
.hero-big{background:linear-gradient(100deg,#FFF 0%,#E9E6DE 38%,#FFF3D1 46%,#E2C27A 50%,#FFF3D1 54%,#B9B3A4 64%,#E9E6DE 100%);background-size:260% 100%;-webkit-background-clip:text;background-clip:text}
.hero-big.l-name{animation:trackIn 1.6s var(--ease) .35s both,shimmer 7s ease-in-out 2.4s infinite}
.phero-title,.fhero-name{background:linear-gradient(100deg,#F4F4F5 0%,#F4F4F5 40%,#FFF3D1 47%,#E2C27A 50%,#FFF3D1 53%,#F4F4F5 60%,#F4F4F5 100%);background-size:260% 100%;-webkit-background-clip:text;background-clip:text;color:transparent}
.phero-title.l-title,.fhero-name.l-title{animation:trackInSm 1.3s var(--ease) .1s both,shimmer 8s ease-in-out 1.6s infinite}

/* headings wipe up out of a mask as they scroll in */
@keyframes wipeUp{from{clip-path:inset(0 0 100% 0);transform:translateY(40%)}to{clip-path:inset(-10% 0 -20% 0);transform:none}}

/* ticker */
.ticker{display:flex;align-items:stretch}
.tick-live{flex:none;display:flex;align-items:center;gap:10px;padding:0 20px 0 max(16px,env(safe-area-inset-left,0px));font:700 13px var(--d);letter-spacing:.2em;color:var(--bg);background:var(--gold);position:relative;z-index:1}
.tick-live .dot{background:var(--bg)}
.tick-win{flex:1;min-width:0;overflow:hidden;-webkit-mask:linear-gradient(90deg,transparent,#000 40px);mask:linear-gradient(90deg,transparent,#000 40px)}

.tick{gap:10px;padding:14px 22px}
.tick b{font:700 17px var(--d);letter-spacing:.02em;color:var(--text)}
.tick-dim{color:var(--dim);font-size:12px;letter-spacing:.06em}
.tick-m{font-size:11px;font-weight:700;letter-spacing:.14em;padding:3px 8px;border-radius:999px;border:1px solid currentColor;opacity:.95}
.tick-belt{font-size:10px;font-weight:700;letter-spacing:.16em;color:var(--bg);background:var(--gold);padding:3px 7px;border-radius:4px}
.tick-rank{font:800 18px var(--d);color:var(--muted);font-variant-numeric:tabular-nums}
.tick-head{padding-left:34px}
.tick-chip{font:700 12px var(--d);letter-spacing:.2em;text-transform:uppercase;color:var(--gold2);border:1px solid rgba(201,162,74,.45);background:rgba(201,162,74,.08);padding:5px 12px;border-radius:999px}
.tick-head-alt .tick-chip{color:var(--bg);background:var(--gold);border-color:var(--gold)}
.tick:not(.tick-head)+.tick:not(.tick-head)::before{content:"";width:4px;height:4px;border-radius:50%;background:#3A3A42;margin-right:12px}
@keyframes tickIn{from{opacity:0;transform:translateY(8px)}to{opacity:1;transform:none}}
.tick-win .track{animation-name:ticker}
.ticker .tick-m{animation:mGlow 2.4s ease-in-out infinite}
@keyframes mGlow{0%,100%{box-shadow:0 0 0 0 transparent}50%{box-shadow:0 0 12px -2px currentColor}}

/* leaderboards */
.lb-tabs{margin-top:26px;display:flex;flex-wrap:wrap;align-items:center;gap:8px}
.lb-group{font-size:10px;font-weight:700;letter-spacing:.22em;color:var(--dim);margin:0 4px 0 12px}
.lb-group:first-child{margin-left:0}
.lb-tab{border:1px solid var(--line2);color:var(--muted);font:600 13px Inter,sans-serif;padding:9px 14px;border-radius:999px;min-height:40px;display:inline-flex;align-items:center;transition:all .2s}
.lb-tab:hover{color:var(--text);border-color:#3A3A42}
.lb-tab[aria-selected=true]{background:var(--gold);border-color:var(--gold);color:var(--bg)}
.lb-wrap{padding-top:64px;padding-bottom:120px}
.lb-panel{display:flex;flex-direction:column;gap:40px}
.lb-panel[hidden]{display:none}
.lb-title{font-size:clamp(46px,9vw,140px)}
.lb-panel.show{animation:panelIn .6s var(--ease) both}
.lb-note{margin:0;max-width:420px;font-size:14px}
.podium{display:grid;grid-template-columns:1fr 1.15fr 1fr;align-items:end;gap:14px}
.pod{position:relative;overflow:hidden;display:flex;flex-direction:column;align-items:center;text-align:center;gap:10px;padding:30px 20px 26px;border:1px solid var(--line2);border-radius:18px;background:var(--panel);color:var(--text);transition:border-color .3s,transform .35s var(--ease)}
.pod:hover{color:var(--text);transform:translateY(-4px);border-color:#4A3D1E}
.pod-1{padding-top:44px;background:radial-gradient(120% 90% at 50% 0%,rgba(201,162,74,.20),rgba(8,8,10,0) 60%),var(--panel);border-color:rgba(201,162,74,.45)}
.slot-0{order:2}.slot-1{order:1}.slot-2{order:3}
.pod-place{position:absolute;top:10px;left:16px;font-size:44px;line-height:1;color:#3A3A42}
.pod-1 .pod-place{color:var(--gold)}.pod-2 .pod-place{color:#BFC3CA}.pod-3 .pod-place{color:#C08A5B}
.pod-av{width:76px;height:76px;font-size:26px;border-width:2px}
.pod-1 .pod-av{width:96px;height:96px;font-size:32px;border-color:var(--gold);animation:ringPulse 2.8s ease-out infinite}
.pod-2 .pod-av{border-color:#BFC3CA}.pod-3 .pod-av{border-color:#C08A5B}
.pod-name{font-size:26px;font-weight:700;line-height:1;max-width:100%;overflow-wrap:anywhere}
.pod-1 .pod-name{font-size:32px}
.pod-val{color:var(--muted);font-size:13px}
.pod-val b{font-size:40px;color:var(--text);line-height:1}
.pod-1 .pod-val b{font-size:52px;color:var(--gold2)}
.pod-detail{font-size:12px;color:var(--dim)}
.lb-row{display:flex;align-items:center;gap:16px;padding:14px 6px}
.lb-place{font-size:28px;width:34px;color:#71717A;font-variant-numeric:tabular-nums}
.lb-who{flex:1;min-width:0;display:flex;flex-direction:column;gap:8px}
.lb-name{font-size:22px;font-weight:700;color:var(--text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lb-name:hover{color:var(--gold2)}
.lb-bar{height:4px;border-radius:2px;background:#17171B;overflow:hidden;max-width:420px}
.lb-val{display:flex;flex-direction:column;align-items:flex-end;text-align:right;gap:2px}
.lb-val b{font-size:26px;font-variant-numeric:tabular-nums}
.lb-val span{font-size:12px;color:var(--dim)}
.lbchips{display:flex;flex-wrap:wrap;gap:8px}
.lbchip{display:inline-flex;align-items:center;gap:8px;border:1px solid var(--line2);background:var(--panel);color:var(--muted);font-size:12px;font-weight:600;padding:5px 12px 5px 6px;border-radius:999px}
.lbchip:hover{color:var(--text);border-color:#4A3D1E}
.lbchip span{display:inline-grid;place-items:center;width:22px;height:22px;border-radius:50%;font-size:14px;color:var(--bg);background:#71717A}
.lbchip-1 span{background:var(--gold)}.lbchip-2 span{background:#BFC3CA}.lbchip-3 span{background:#C08A5B}
@media (max-width:700px){
  .podium{grid-template-columns:1fr}
  .slot-0,.slot-1,.slot-2{order:0}
  .pod{flex-direction:row;text-align:left;padding:18px 18px 18px 54px;gap:14px}
  .pod-1{padding-top:18px}
  .pod-place{top:50%;transform:translateY(-50%);left:16px;font-size:32px}
  .pod-av,.pod-1 .pod-av{width:56px;height:56px;font-size:20px}
  .pod-name,.pod-1 .pod-name{font-size:22px;flex:1;min-width:0}
  .pod-val{display:flex;flex-direction:column;align-items:flex-end}
  .pod-val b,.pod-1 .pod-val b{font-size:30px}
  .pod-detail{display:none}
  .lb-row .av{display:none}
  .lb-val span{display:none}
}

/* main event: photos, pulsing VS */
.corner-top{display:flex;align-items:center;gap:16px}
.corner-b .corner-top{flex-direction:row-reverse}
.corner-av{width:64px;height:64px;font-size:22px;border-width:2px}
.corner-a .corner-av{border-color:var(--redc);box-shadow:0 0 0 5px rgba(229,72,77,.12),0 0 28px rgba(229,72,77,.35)}
.corner-b .corner-av{border-color:var(--bluec);box-shadow:0 0 0 5px rgba(59,130,246,.12),0 0 28px rgba(59,130,246,.35)}
.vs{position:relative}
.vs::before{content:"";position:absolute;left:50%;top:50%;width:84px;height:84px;margin:-42px 0 0 -42px;border-radius:50%;border:1px solid rgba(201,162,74,.5);animation:ring 2.4s cubic-bezier(.2,.6,.3,1) infinite}
.vs-t{display:inline-block;animation:vsGlow 3.2s ease-in-out infinite}
@keyframes ring{0%{transform:scale(.7);opacity:.9}100%{transform:scale(1.9);opacity:0}}
@keyframes vsGlow{0%,100%{text-shadow:0 0 18px rgba(201,162,74,.25)}50%{text-shadow:0 0 34px rgba(226,194,122,.7)}}

/* countdown digits flip on change */
.countdown b.flip{animation:flip .45s var(--ease)}
@keyframes flip{from{transform:translateY(-35%) rotateX(70deg);opacity:0}to{transform:none;opacity:1}}

/* a light that follows the cursor on cards */
.champ,.feature,.fcard,.reign,.stile{position:relative;overflow:hidden}
.champ::before,.fcard::before,.reign::before,.stile::before,.feature::before{content:"";position:absolute;inset:0;pointer-events:none;opacity:0;transition:opacity .35s;background:radial-gradient(260px circle at var(--gx,50%) var(--gy,50%),rgba(226,194,122,.13),transparent 65%)}
.champ:hover::before,.fcard:hover::before,.reign:hover::before,.stile:hover::before,.feature:hover::before{opacity:1}
.champ>*,.fcard>*,.reign>*,.stile>*{position:relative}

/* the #1 spot gets a gold wash, champions' rings pulse */
.rank-row:first-child,.p4p-row:first-child{background:linear-gradient(90deg,rgba(201,162,74,.09),transparent 70%)}
.av-xl,.av-hero{animation:ringPulse 2.8s ease-out infinite}
@keyframes ringPulse{0%{box-shadow:0 0 0 0 rgba(201,162,74,.4)}80%,100%{box-shadow:0 0 0 16px rgba(201,162,74,0)}}

/* champion cards and fighter tiles rise and settle as you scroll */
@keyframes riseScale{from{opacity:0;transform:translateY(60px) scale(.94)}to{opacity:1;transform:none}}

@supports (animation-timeline: view()){
  .h-xl,.h-l,.h-m,.join-big{animation:wipeUp linear both;animation-timeline:view();animation-range:entry 5% cover 28%}
  .champ,.fcard,.stile{animation:riseScale linear both;animation-timeline:view();animation-range:entry 0% cover 26%}
  .ftile{animation:riseScale linear both;animation-timeline:view();animation-range:entry 0% cover 30%}
}
.no-sdt .h-xl,.no-sdt .h-l,.no-sdt .h-m{clip-path:inset(0 0 100% 0);transform:translateY(40%);transition:clip-path 1s var(--ease),transform 1s var(--ease)}
.no-sdt .h-xl.in,.no-sdt .h-l.in,.no-sdt .h-m.in{clip-path:inset(-10% 0 -20% 0)}

/* smooth fade between pages (Chrome, Edge, Safari) */
@view-transition{navigation:auto}
::view-transition-old(root){animation:.25s ease both vtOut}
::view-transition-new(root){animation:.45s var(--ease) both vtIn}
@keyframes vtOut{to{opacity:0}}
@keyframes vtIn{from{opacity:0;transform:translateY(14px)}}

@media (max-width:700px){
  .drift{top:30px;font-size:110px}
  .corner-b .corner-top{flex-direction:row}
  .corner-av{width:52px;height:52px}
  .tick-live{padding-right:14px}
}
@media (prefers-reduced-motion:reduce){.drift{transform:none!important}.no-sdt .h-xl,.no-sdt .h-l,.no-sdt .h-m{clip-path:none;transform:none}}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}html{scroll-behavior:auto}.no-sdt .rv,.no-sdt .rv2,.no-sdt .rv3,.no-sdt .rv4,.no-sdt .sl,.no-sdt .sr,.no-sdt .vs,.no-sdt .big,.no-sdt .bar,.no-sdt .draw{opacity:1;transform:none}}

/* ---------- event pages, live card, head to head ---------- */
.res:has(+ .res-note){border-bottom-color:transparent}
.res-note b{color:var(--text)}
.btn-sm{min-height:38px;padding:9px 16px;font-size:12px}
.fhero-main .btns{margin-top:18px}
.ev-link{color:inherit}.ev-link:hover{color:var(--gold2)}
.evchips{display:flex;flex-wrap:wrap;gap:10px;margin-top:26px}
.evchip{display:flex;flex-direction:column;gap:2px;padding:12px 18px;border:1px solid var(--line2);border-radius:14px;background:rgba(17,17,21,.7);min-width:120px}
.evchip-l{font-size:10px;font-weight:700;letter-spacing:.22em;color:var(--dim)}
.evchip-v{font-size:30px;line-height:1}
.evchip.gold .evchip-v{color:var(--gold)}
.evchip-sm .evchip-v{font-size:20px;line-height:1.15;padding-top:4px}
.evchip.red .evchip-v{color:var(--red)}
.ev-notes-lg{font-size:16px;max-width:760px;margin:48px 0 0;color:var(--muted)}
.ev-card{padding-top:56px}
.tag-upset{display:inline-block;font-size:10px;font-weight:800;letter-spacing:.18em;color:#fff;background:var(--redc);border-radius:4px;padding:2px 6px;margin-right:4px}
.awgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:14px;margin-top:28px}
.awcard{display:flex;flex-direction:column;gap:8px;padding:22px;border:1px solid var(--line2);border-radius:16px;background:var(--panel)}
.awcard-l{font-size:11px;font-weight:700;letter-spacing:.2em;color:var(--dim)}
.awcard-n{font-size:24px;line-height:1.05}
.awcard-n a{color:var(--text)}
.fan-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px;margin-top:28px}
.fan-box{display:flex;flex-direction:column;gap:10px;padding:24px;border:1px solid var(--line2);border-radius:16px;background:var(--panel)}
.fan-big{font-size:38px;line-height:1;color:var(--gold)}
.fan-team{list-style:none;margin:0;padding:0;display:flex;flex-direction:column}
.fan-team li{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:9px 0;border-bottom:1px solid var(--line);font-weight:600}
.fan-team li a{color:var(--text)}

.live-card{padding-top:48px}
.lvbout{position:relative;display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:16px;padding:20px 18px;border:1px solid var(--line);border-radius:16px;background:var(--panel);margin-bottom:10px;transition:border-color .3s}
.lvbout-next{border-color:rgba(229,72,77,.55);box-shadow:0 0 0 1px rgba(229,72,77,.18) inset}
.lvbout-done{background:var(--panel2)}
.lv-spot{position:absolute;top:-9px;left:18px;font-size:10px;font-weight:800;letter-spacing:.22em;color:var(--bg);background:var(--gold);border-radius:4px;padding:2px 8px}
.lv-side{display:flex;align-items:center;gap:12px;min-width:0}
.lv-right{flex-direction:row-reverse;text-align:right}
.lv-n{display:flex;flex-direction:column;min-width:0}
.lv-n .d{font-size:22px;line-height:1.05;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.lv-n .d a{color:var(--text)}
.lv-n .muted{font-size:12px}
.lv-loss{opacity:.45}
.lv-win .lv-n .d a{color:var(--gold2)}
.lv-mid{display:flex;justify-content:center;min-width:110px}
.lv-vs{font-size:20px;color:var(--dim)}
.lv-res{font-size:11px;font-weight:800;letter-spacing:.16em;padding:6px 10px;border-radius:999px;border:1px solid var(--line2);white-space:nowrap}
.lv-next{display:flex;align-items:center;gap:8px;font-size:11px;font-weight:800;letter-spacing:.2em;color:var(--red)}
.live-empty{text-align:left}
.live-empty p{max-width:560px;margin:0 0 22px}

.cmp-pick{padding-top:48px;padding-bottom:0}
.cmp-form{display:grid;grid-template-columns:1fr auto 1fr auto;align-items:end;gap:14px}
.cmp-form label{display:flex;flex-direction:column;gap:8px}
.cmp-form select{appearance:none;background:var(--panel) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8'%3E%3Cpath d='M1 1l5 5 5-5' fill='none' stroke='%23A1A1AA' stroke-width='2'/%3E%3C/svg%3E") no-repeat right 16px center;color:var(--text);border:1px solid var(--line2);border-radius:12px;padding:14px 40px 14px 16px;font:600 15px Inter,system-ui,sans-serif;min-height:50px}
.cmp-form select:focus{border-color:var(--gold);outline:none}
.cmp-vs{font-size:22px;color:var(--dim);padding-bottom:12px}
.cmp{padding-top:64px}
.cmp-top{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:20px;margin-bottom:34px}
.cmp-head{display:flex;flex-direction:column;align-items:flex-start;gap:8px}
.cmp-head.r{align-items:flex-end;text-align:right}
.av-lg{width:84px;height:84px;font-size:26px}
.cmp-name{font-size:clamp(30px,4vw,48px);line-height:.95}
.cmp-name a{color:var(--text)}
.cmp-rec{font-size:28px;color:var(--gold)}
.cmp-big{font-size:clamp(40px,6vw,72px);color:var(--line2)}
.cmp-rows{border-top:1px solid var(--line)}
.cmp-row{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:16px;padding:14px 6px;border-bottom:1px solid var(--line)}
.cmp-l{font-size:11px;font-weight:700;letter-spacing:.22em;color:var(--dim);text-align:center;min-width:180px}
.cmp-v{font-size:26px;color:var(--muted)}
.cmp-v.r{text-align:right}
.cmp-v.win{color:var(--text)}
.cmp-v.win::after{content:"";display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--gold);margin:0 0 6px 8px}
.cmp-v.r.win::after{display:none}
.cmp-v.r.win::before{content:"";display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--gold);margin:0 8px 6px 0}
@media (max-width:720px){
  .lvbout{grid-template-columns:1fr;gap:10px;padding:22px 16px 16px}
  .lv-right{flex-direction:row;text-align:left}
  .lv-mid{justify-content:flex-start;min-width:0}
  .cmp-form{grid-template-columns:1fr}
  .cmp-vs{display:none}
  .cmp-top{grid-template-columns:1fr 1fr}
  .cmp-big{display:none}
  .cmp-l{min-width:0;font-size:10px;letter-spacing:.14em}
  .cmp-v{font-size:20px}
}

/* ---------- bets & fantasy ---------- */
.ptabs{display:inline-flex;align-self:flex-start;width:max-content;gap:4px;margin-top:26px;padding:4px;border:1px solid var(--line2);border-radius:999px;background:rgba(17,17,21,.7)}
.ptabs a{font-size:12px;font-weight:700;letter-spacing:.18em;color:var(--muted);padding:10px 18px;border-radius:999px}
.ptabs a[aria-current]{background:var(--gold);color:var(--bg)}
.red{color:var(--red)!important}.green{color:var(--green)!important}
.sbmarket{padding-top:72px;padding-bottom:72px}
.sb-states{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.sb-state{display:inline-flex;align-items:center;gap:8px;font-size:11px;font-weight:800;letter-spacing:.22em;padding:5px 10px;border-radius:999px;border:1px solid var(--line2)}
.sb-state.open{color:var(--green);border-color:rgba(61,214,140,.35)}
.sb-state.locked{color:var(--gold)}
.sb-state.done{color:var(--muted)}
.sbfights{display:flex;flex-direction:column;gap:12px;margin-top:30px}
.sbfight{border:1px solid var(--line);border-radius:16px;background:var(--panel);padding:16px 18px}
.sb-done{background:var(--panel2)}
.sb-spot{display:block;font-size:10px;font-weight:800;letter-spacing:.22em;color:var(--dim);margin-bottom:12px}
.sb-grid{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:16px}
.sb-side{display:grid;grid-template-columns:auto 1fr auto;align-items:center;gap:12px;min-width:0}
.sb-side.r{grid-template-columns:auto 1fr auto;direction:rtl}
.sb-side.r > *{direction:ltr}
.sb-side.r .sb-who{text-align:right}
.sb-who{display:flex;flex-direction:column;min-width:0}
.sb-name{font-size:22px;line-height:1.05;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sb-name a{color:var(--text)}
.sb-tag{font-size:12px;color:var(--gold);letter-spacing:.06em}
.sb-who .muted{font-size:12px}
.sb-price{display:flex;flex-direction:column;align-items:center;gap:4px}
.odds{font-size:30px;line-height:1;color:var(--gold2);background:rgba(201,162,74,.08);border:1px solid rgba(201,162,74,.28);border-radius:10px;padding:6px 10px;min-width:74px;text-align:center}
.omove{font-size:10px;margin-left:4px}.omove.down{color:var(--green)}.omove.up{color:var(--red)}
.sb-price{flex-direction:row;flex-wrap:wrap;justify-content:center;max-width:150px}
.sb-methods{display:flex;flex-wrap:wrap;gap:6px 8px;font-size:10px;letter-spacing:.08em;color:var(--dim);width:100%;justify-content:center}
.sb-methods b{color:var(--muted);font-weight:700}
.sbform{display:inline-flex;flex-wrap:wrap;align-items:center;gap:3px;margin-top:3px;font-size:11px}
.sbform .pill{min-width:20px;height:18px;padding:0 4px;border-radius:5px;font-size:10px}
.sb-vs{font-size:18px;color:var(--dim)}
.sb-money{display:flex;flex-direction:column;gap:6px;margin-top:14px}
.sb-money .muted{font-size:12px;text-align:center}
.sb-bar{display:block;height:6px;border-radius:999px;background:rgba(127,176,255,.35);overflow:hidden}
.sb-bar span{display:block;height:100%;background:var(--gold)}
.sb-result{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between;gap:6px 16px}
.sb-result .d{font-size:22px}
.sb-result .muted{font-size:11px;font-weight:700;letter-spacing:.16em}
.sb-result .def{font-size:12px;color:var(--dim);margin:0 4px}
.pgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:14px;margin-top:30px}
.pgrid-3{grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}
@media (max-width:520px){.phero-title{font-size:min(13vw,72px)!important}}
.pbox{border:1px solid var(--line2);border-radius:16px;background:var(--panel);padding:22px;display:flex;flex-direction:column;gap:10px}
.pbox-wide{grid-column:1/-1}
.pbox-h{margin:0;font-size:11px;font-weight:800;letter-spacing:.24em;color:var(--gold)}
.pbox-note{margin:4px 0 0;font-size:12px;color:var(--dim)}
.prank{list-style:none;margin:0;padding:0}
.prank li{display:flex;align-items:center;gap:12px;padding:9px 0;border-bottom:1px solid var(--line)}
.prank li:last-child{border-bottom:0}
.prank-n{width:22px;font:800 16px var(--d);color:var(--dim)}
.prank li:first-child .prank-n{color:var(--gold)}
.prank-who{flex:1;display:flex;flex-direction:column;min-width:0;font-weight:600}
.prank-who a{color:var(--text)}
.prank-who .muted{font-size:12px;font-weight:500}
.prank-v{font-weight:700;white-space:nowrap}
.fan-top{display:flex;flex-direction:column;gap:6px;margin:0 0 10px}
.tlist{display:flex;flex-direction:column;margin-top:28px;border-top:1px solid var(--line)}
.trow{display:grid;grid-template-columns:44px 1fr auto;align-items:center;gap:16px;padding:16px 6px;border-bottom:1px solid var(--line)}
.trow:hover{background:var(--panel2)}
.trow-n{font-size:26px;color:var(--dim)}
.trow:first-child .trow-n{color:var(--gold)}
.trow-main{display:flex;flex-direction:column;gap:8px;min-width:0}
.trow-who{font-size:24px;line-height:1}
.tpicks{display:flex;flex-wrap:wrap;gap:6px}
.tpick{display:inline-flex;align-items:center;gap:8px;font-size:12px;font-weight:600;padding:5px 10px;border-radius:999px;border:1px solid var(--line2);color:var(--muted)}
.tpick b{color:var(--text);font-weight:700}
.tpick.cap{border-color:rgba(201,162,74,.5);color:var(--gold2)}
.trow-pts{font-size:34px;line-height:1;text-align:right}
.trow-pts span{display:block;font:700 10px Inter,sans-serif;letter-spacing:.2em;color:var(--dim)}
.ptable .td-price{font-size:22px;color:var(--gold)}
.ptable tr[hidden]{display:none}
.ptable:not(.pall):not(.psearching) tr.pmore{display:none}
.pshow{margin-top:18px}
@media (max-width:720px){
  .sb-grid{grid-template-columns:1fr;gap:12px}
  .sb-vs{display:none}
  .sb-side.r{direction:ltr}
  .sb-side.r .sb-who{text-align:left}
  .trow{grid-template-columns:30px 1fr auto;gap:10px}
  .trow-who{font-size:20px}
  .trow-pts{font-size:26px}
}

/* ---------- account chip ---------- */
.nav-user{position:relative;display:flex;align-items:center}
.nav-user:empty{display:none}
.nu-login{display:inline-flex;align-items:center;gap:8px}
.nu-chip{display:flex;align-items:center;gap:8px;padding:5px 14px 5px 5px;border:1px solid var(--line2);border-radius:999px;background:transparent;color:var(--text);font:700 13px Inter,sans-serif;cursor:pointer;min-height:40px;max-width:220px;white-space:nowrap}
.nu-name{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.nu-chip img,.nu-av{flex-shrink:0}
.nu-head{display:flex;flex-direction:column;gap:2px;padding:10px 12px 12px;border-bottom:1px solid var(--line2);margin-bottom:6px}
.nu-head b{font-size:15px;line-height:1.25;word-break:break-word}
.nu-head span{font-size:12px;color:var(--muted)}
.logged-in .nav-cta{display:none}
.tmgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px;margin-top:10px}
.tmcard{display:flex;flex-direction:column;gap:12px;padding:22px;border:1px solid var(--line2);border-radius:18px;background:var(--panel);color:var(--text);transition:border-color .2s}
.tmcard:hover{border-color:var(--gold);color:var(--text)}
.tmcard-name{font-size:30px;line-height:1}
.tm-tag{display:inline-block;font:700 12px Inter,sans-serif;letter-spacing:.14em;color:var(--bg);background:var(--gold);padding:3px 8px;border-radius:6px;margin-right:10px;vertical-align:6px}
.tmcard-faces{display:flex;gap:4px;flex-wrap:wrap}
.tmcard-stats{display:flex;gap:22px;border-top:1px solid var(--line);padding-top:12px}
.tmcard-stats span{display:flex;flex-direction:column;font-size:10px;font-weight:700;letter-spacing:.14em;color:var(--dim)}
.tmcard-stats b{font-size:26px;color:var(--text);letter-spacing:0}
.tm-who{flex:1;display:flex;flex-direction:column;min-width:0}
.fteam{display:inline-flex;align-items:center;gap:8px;margin-top:12px;padding:6px 12px 6px 10px;border:1px solid rgba(201,162,74,.5);border-radius:999px;color:var(--text);font-weight:700;font-size:14px}
.fteam .tm-tag{vertical-align:0;margin-right:0}
.stgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:10px;margin-top:10px}
.stcard{display:flex;align-items:center;gap:14px;padding:14px;border:1px solid var(--line2);border-radius:16px;background:var(--panel)}
.stcard-t{display:flex;flex-direction:column;min-width:0}.stcard-n{font-size:22px;line-height:1.1}
.stcontact{max-width:none}
.lv-cancel{font:700 11px Inter,sans-serif;letter-spacing:.16em;color:var(--red);border:1px solid rgba(229,72,77,.5);padding:4px 10px;border-radius:999px}
.lvbout-cancel .lv-side{opacity:.4;text-decoration:line-through;text-decoration-color:rgba(229,72,77,.6)}
.fformer{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;margin:12px 0 0;font-size:13px}
.fformer-l{font-weight:700;letter-spacing:.16em;font-size:11px;color:var(--dim);margin-right:4px}
.fformer-n{padding:4px 10px;border:1px solid var(--line2);border-radius:999px;color:var(--muted);font-weight:600}
@media (max-width:1080px){
  .nav-user{margin-left:auto;position:static}
  .nav-cta + .nav-user{margin-left:0}
  .logged-in .nav-user{margin-left:auto}
  .nav-user + .nav-burger{margin-left:0}
}
@media (max-width:1320px){.nu-chip{max-width:160px}}
.badge-double{background:linear-gradient(90deg,var(--gold),var(--gold2));color:var(--bg)}
.brand{flex-shrink:0}
.nav-links{min-width:0}
.nu-chip[aria-expanded="true"]{border-color:var(--gold)}
.nu-chip img,.nu-av{width:30px;height:30px;border-radius:50%;object-fit:cover;background:var(--panel2);display:grid;place-items:center;font-size:11px;color:var(--gold)}
.nu-menu{position:absolute;right:0;top:calc(100% + 10px);min-width:240px;max-width:min(320px,calc(100vw - 32px));padding:8px;border:1px solid var(--line2);border-radius:14px;background:rgba(12,12,15,.98);box-shadow:0 20px 50px rgba(0,0,0,.55);display:flex;flex-direction:column;z-index:45}
.nu-menu[hidden]{display:none}
.nu-menu a,.nu-menu button{display:flex;flex-direction:column;gap:2px;padding:10px 12px;border-radius:10px;color:var(--text);background:none;border:0;text-align:left;font:inherit;cursor:pointer}
.nu-menu a:hover,.nu-menu button:hover{background:var(--panel2)}
.nu-menu .nd-t{font-size:14px;font-weight:700}
.nu-sep{height:1px;background:var(--line2);margin:6px 4px}
.nu-menu{background:#0E0E12!important;z-index:60;isolation:isolate}
@media (max-width:1080px){
  .nu-menu{left:max(16px,env(safe-area-inset-left,0px));right:max(16px,env(safe-area-inset-right,0px));top:calc(100% + 6px);
    min-width:0;max-width:none;max-height:calc(100vh - 110px);overflow-y:auto}
}
@media (max-width:600px){.nu-name{display:none}.nu-chip{padding-right:8px}}
.pfo-toast{position:fixed;left:50%;bottom:max(20px,env(safe-area-inset-bottom,0px));transform:translateX(-50%);z-index:80;max-width:min(92vw,520px);padding:12px 18px;border-radius:12px;background:#16161B;border:1px solid var(--line2);color:var(--text);font-weight:600;box-shadow:0 14px 40px rgba(0,0,0,.5)}
.pfo-toast.bad{border-color:rgba(229,72,77,.6)}
.pfo-toast.good{border-color:rgba(61,214,140,.6)}
"""

V2_CSS = r"""
/* ===== added with logins ===== */
.btn-ghost{background:transparent}
button.btn{cursor:pointer;font-family:inherit}
button.btn:disabled{opacity:.45;cursor:not-allowed}
.btn.is-on{border-color:var(--gold);color:var(--gold2)}
.h-s{margin:0;font-size:clamp(28px,3.4vw,40px);line-height:.95}
.green{color:var(--green)!important}.red{color:var(--red)!important}
.is-busy{opacity:.55;pointer-events:none}
a.pfo-toast{display:block;color:var(--text)}
.pfo-toast.ok{border-color:rgba(61,214,140,.6)}.pfo-toast.warn{border-color:rgba(201,162,74,.7)}
.backlink{display:inline-block;margin:18px 0 0 max(28px,calc((100vw - 1240px)/2 + 28px));font-size:13px;font-weight:600;letter-spacing:.06em;color:var(--muted)}
.backlink:hover{color:var(--gold2)}
.foot-links{display:flex;gap:16px;align-items:center;font-size:13px}
.foot-links a{color:var(--muted)}.foot-links a:hover{color:var(--gold2)}
.tzbtn{background:none;border:1px solid var(--line2);color:var(--muted);border-radius:999px;padding:6px 12px;font:600 12px Inter,sans-serif;cursor:pointer}
time[title]{text-decoration:underline dotted rgba(161,161,170,.45);text-underline-offset:3px}

/* live bar */
.livebar{display:flex;align-items:center;gap:12px;padding:10px 28px;background:linear-gradient(90deg,rgba(229,72,77,.22),rgba(229,72,77,.06));border-bottom:1px solid rgba(229,72,77,.4);color:var(--text);font-size:13px}
.livebar b{letter-spacing:.14em;color:#FF8F92}.livebar-t{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--muted)}
.livebar-go{font-weight:700;letter-spacing:.12em;color:var(--text)}
.watch-frame{position:relative;aspect-ratio:16/9;margin-top:26px;border:1px solid var(--line2);border-radius:16px;overflow:hidden;background:#000}
.watch-frame iframe{position:absolute;inset:0;width:100%;height:100%;border:0}

/* login box */
.loginbox{border:1px solid var(--line2);border-radius:18px;background:var(--panel);padding:28px;display:flex;flex-direction:column;align-items:flex-start;gap:14px;max-width:560px}
.loginbox p{margin:0}

/* my pfo */
.mehero{padding:56px 0 20px;border-bottom:1px solid var(--line)}
.mehero-in{display:flex;gap:28px;align-items:center;flex-wrap:wrap}
.mehero-t{display:flex;flex-direction:column;gap:6px}
.mejump{display:flex;flex-wrap:wrap;gap:6px 18px;padding:22px 0;font-size:12px;font-weight:700;letter-spacing:.14em;text-transform:uppercase;border-bottom:1px solid var(--line)}
.mejump a{color:var(--muted)}.mejump a:hover{color:var(--gold2)}
.mesec{scroll-margin-top:90px}
.spinbox{display:grid;grid-template-columns:minmax(0,320px) minmax(0,1fr);gap:24px;align-items:center}
@media (max-width:700px){.spinbox{grid-template-columns:minmax(0,1fr)}}
.spinwheel{position:relative;max-width:320px;width:100%;margin:0 auto}
.spinwheel canvas{width:100%;height:auto;aspect-ratio:1;display:block}
.spinptr{position:absolute;top:-6px;left:50%;transform:translateX(-50%);width:0;height:0;border-left:13px solid transparent;border-right:13px solid transparent;border-top:24px solid var(--gold);z-index:2}
.spinside{display:flex;flex-direction:column;gap:10px;align-items:flex-start;min-width:0}
.upglist li{align-items:center}
.mesec .head-t{margin-bottom:20px}
.nextfight{border:1px solid rgba(201,162,74,.5);border-radius:18px;background:linear-gradient(135deg,rgba(201,162,74,.12),transparent 60%),var(--panel);padding:24px;display:flex;flex-direction:column;gap:12px;align-items:flex-start;margin-bottom:16px}
.nf-row{display:flex;align-items:center;gap:12px;flex-wrap:wrap;font-size:26px}
.nf-vs{color:var(--gold);font-size:18px}
.sugrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px}
.sucard{border:1px solid var(--line2);border-radius:16px;background:var(--panel);padding:20px;display:flex;flex-direction:column;gap:8px;align-items:flex-start}
.sucard-on{border-color:rgba(61,214,140,.5)}
.sucard-t{font-size:26px;line-height:1}
.mefighter{display:flex;align-items:center;gap:20px;flex-wrap:wrap}
.ftiles-4{display:grid;grid-template-columns:repeat(4,1fr);border-top:1px solid var(--line);border-bottom:1px solid var(--line);margin-top:18px}
.ftiles-4 .ftile{padding:22px 6px}.ftiles-4 .ftile-v{font-size:40px}
.mefan{display:flex;align-items:baseline;gap:14px;margin-bottom:14px}
.tasks{list-style:none;margin:16px 0;padding:0;display:flex;flex-direction:column;gap:10px}
.task{display:flex;align-items:center;gap:14px;padding:12px 14px;border:1px solid var(--line2);border-radius:12px;background:var(--panel)}
.task-done{border-color:rgba(61,214,140,.4)}
.task-e{font-size:20px}.task-t{flex:1;display:flex;flex-direction:column;gap:6px;font-weight:600}
.task-bar,.ach-bar,.sbar-h{display:block;height:4px;border-radius:4px;background:var(--line2);overflow:hidden}
.task-bar span,.ach-bar span,.sbar-h span{display:block;height:100%;background:var(--gold);border-radius:4px}
.task-done .task-bar span{background:var(--green)}
.task-v{font-size:13px;color:var(--muted);white-space:nowrap}
.follist{list-style:none;margin:0;padding:0}
.folrow{display:flex;align-items:center;gap:14px;padding:12px 0;border-bottom:1px solid var(--line)}
.folrow-t{flex:1;display:flex;flex-direction:column;min-width:0}
.achgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:10px}
.ach{display:flex;gap:12px;align-items:center;padding:14px;border:1px solid var(--line2);border-radius:14px;background:var(--panel);opacity:.62}
.ach-on{opacity:1}
.ach-e{font-size:26px;filter:grayscale(1)}.ach-on .ach-e{filter:none}
.ach-t{flex:1;display:flex;flex-direction:column;gap:3px;font-size:13px;color:var(--muted);min-width:0}.ach-t b{color:var(--text);font-size:14px}
.ach-r{font:700 10px Inter,sans-serif;letter-spacing:.14em;text-align:right;color:var(--dim)}
.ach-rare.ach-on{border-color:rgba(59,130,246,.55)}.ach-epic.ach-on{border-color:rgba(168,85,247,.6)}.ach-legendary.ach-on{border-color:rgba(212,168,76,.8);box-shadow:0 0 24px rgba(212,168,76,.15)}
.ach-rare .ach-r{color:#7FB0FF}.ach-epic .ach-r{color:#C99BFF}.ach-legendary .ach-r{color:var(--gold2)}
.prank-plain li{gap:14px}
.prank-v{white-space:nowrap}
.prank li.is-me{background:rgba(201,162,74,.08)}

/* home panel */
.homepanel{border-bottom:1px solid var(--line);background:linear-gradient(180deg,rgba(201,162,74,.06),transparent);padding:30px 0}
.hp-head{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:8px 20px;margin-bottom:16px}
.hp-hi{font-size:28px}
.hp-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:12px}
.hp-card{border:1px solid var(--line2);border-radius:16px;background:var(--panel);padding:18px;display:flex;flex-direction:column;gap:6px;align-items:flex-start;color:var(--text);transition:border-color .2s}
a.hp-card:hover{border-color:var(--gold);color:var(--text)}
.hp-fight{border-color:rgba(201,162,74,.55)}
.hp-big{font-size:24px;line-height:1}
.hp-cd{font:800 18px var(--d);color:var(--gold2)}

/* sportsbook betting */
.obtn{background:none;border:1px solid transparent;border-radius:10px;padding:4px 8px;margin:-4px -8px;color:inherit;font:inherit;cursor:pointer;transition:border-color .2s,background .2s}
.obtn:hover{border-color:rgba(201,162,74,.6);background:rgba(201,162,74,.06)}
.obtn.is-picked{border-color:var(--gold);background:rgba(201,162,74,.18)}
.obtn:disabled{cursor:default;opacity:.6}
.obtn-m{margin:0;padding:2px 6px}
.flash-up{animation:flashUp 1.6s ease}.flash-down{animation:flashDown 1.6s ease}
@keyframes flashUp{0%{color:var(--green);text-shadow:0 0 12px rgba(61,214,140,.6)}100%{color:inherit}}
@keyframes flashDown{0%{color:var(--red);text-shadow:0 0 12px rgba(229,72,77,.6)}100%{color:inherit}}
.sb-how{margin-top:18px}
.slip{position:fixed;right:20px;bottom:20px;z-index:60;width:min(380px,calc(100vw - 32px));max-height:min(70vh,560px);display:flex;flex-direction:column;background:#111116;border:1px solid var(--gold);border-radius:18px;box-shadow:0 20px 60px rgba(0,0,0,.6);overflow:hidden}
.slip-head{display:flex;align-items:center;gap:10px;padding:14px 16px;border-bottom:1px solid var(--line2)}
.slip-head .d{font-size:20px;letter-spacing:.06em}.slip-head .muted{flex:1;font-size:12px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.slip-x{background:none;border:0;color:var(--muted);font:700 11px Inter,sans-serif;letter-spacing:.12em;cursor:pointer}
.slip-legs{list-style:none;margin:0;padding:6px 16px;overflow:auto;flex:1}
.slip-legs li{display:flex;align-items:center;gap:10px;padding:10px 0;border-bottom:1px solid var(--line)}
.slip-legs li span:first-child{flex:1;font-weight:600}
.slip-legs button{background:none;border:0;color:var(--dim);cursor:pointer;font-size:14px;padding:4px}
.slip-foot{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:14px 16px;border-top:1px solid var(--line2)}
.slip-foot label{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--muted)}
.slip-foot input,.mt-form input,.pfo-dialog input,.pfo-dialog select,.pfo-dialog textarea,.rfilters input,.rfilters select,.soc-compose textarea,.soc-tools select,#aevent{background:#0A0A0D;border:1px solid var(--line2);border-radius:10px;color:var(--text);padding:10px 12px;font:15px Inter,sans-serif;min-height:42px}
.slip-foot input{width:110px}
.slip-foot .muted{flex:1;font-size:13px}
.slip-note{margin:0;padding:0 16px 12px;font-size:11px;color:var(--dim)}
.mybets{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px}
.mybet{border:1px solid var(--line2);border-radius:14px;background:var(--panel);padding:16px;display:flex;flex-direction:column;gap:10px}
.mybet-won{border-color:rgba(61,214,140,.45)}.mybet-lost{opacity:.7}.mybet-cashed{border-color:rgba(201,162,74,.5)}
.mybet-h{display:flex;justify-content:space-between;gap:10px;font-size:12px;font-weight:700;letter-spacing:.1em;color:var(--muted)}
.mybet-legs{list-style:none;margin:0;padding:0}
.leg{display:flex;justify-content:space-between;gap:10px;padding:6px 0;border-bottom:1px solid var(--line);font-size:14px}
.leg-won span:first-child::before{content:"✓ ";color:var(--green)}.leg-lost span:first-child::before{content:"✕ ";color:var(--red)}
.mybet-f{display:flex;justify-content:space-between;align-items:center;gap:10px;font-size:14px}

/* fantasy manager */
.myteam .head-t{margin-bottom:20px}
.mt-top{display:flex;flex-wrap:wrap;align-items:center;gap:16px 40px;margin-bottom:18px}
.mt-num{display:flex;flex-direction:column}
.mt-rules{flex:1 1 280px;margin:0;color:var(--muted);font-size:14px}
.mypicks{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:10px}
.mypick{display:flex;flex-wrap:wrap;align-items:center;gap:10px;padding:16px;border:1px solid var(--line2);border-radius:14px;background:var(--panel)}
.mypick.is-cap{border-color:var(--gold)}
.mypick-empty{border-style:dashed;justify-content:center;min-height:84px}
.mypick-n{flex:1 1 100%;display:flex;flex-direction:column;gap:2px;font:800 22px var(--d)}
.mypick-n .muted{font:500 13px Inter,sans-serif}
.cap{font:700 11px Inter,sans-serif;letter-spacing:.12em;color:var(--gold)}
.mt-form{display:flex;gap:8px}.mt-form input{flex:1;min-width:0}
.td-act{text-align:right;white-space:nowrap}
.ptable .btn-sm{min-height:32px;padding:6px 12px}

/* shop */
.shopgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px;margin-top:26px}
.shopitem{display:flex;gap:16px;padding:20px;border:1px solid var(--line2);border-radius:16px;background:var(--panel);align-items:flex-start}
.shopitem.r-rare{border-color:rgba(59,130,246,.4)}.shopitem.r-epic{border-color:rgba(168,85,247,.45)}.shopitem.r-legendary{border-color:rgba(212,168,76,.6)}
.shop-e{font-size:30px;line-height:1}
.shop-t{flex:1;min-width:0}.shop-t h3{margin:0;font-size:22px;line-height:1}.shop-t p{margin:6px 0 8px;font-size:13px;color:var(--muted)}
.shop-tags{display:flex;gap:6px;flex-wrap:wrap}
.rar,.staffchk{font:700 10px Inter,sans-serif;letter-spacing:.14em;padding:3px 8px;border-radius:999px;border:1px solid var(--line2);color:var(--muted)}
.r-rare .rar{color:#7FB0FF;border-color:rgba(59,130,246,.5)}.r-epic .rar{color:#C99BFF;border-color:rgba(168,85,247,.5)}.r-legendary .rar{color:var(--gold2);border-color:rgba(212,168,76,.6)}
.shop-buy{display:flex;flex-direction:column;align-items:flex-end;gap:8px}
.shop-p{font-size:22px;color:var(--gold2);white-space:nowrap}

/* dialogs */
.pfo-dialog{border:1px solid var(--line2);border-radius:20px;background:#111116;color:var(--text);padding:0;width:min(480px,calc(100vw - 32px));box-shadow:0 30px 80px rgba(0,0,0,.6)}
.pfo-dialog::backdrop{background:rgba(0,0,0,.65);backdrop-filter:blur(3px)}
.dlg-in{padding:26px;display:flex;flex-direction:column;gap:14px}
.dlg-in p{margin:0}
.dlg-field{display:flex;flex-direction:column;gap:6px}.dlg-field[hidden]{display:none}
.dlg-field label{font-size:12px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:var(--muted)}
.dlg-results{display:flex;flex-wrap:wrap;gap:6px}
.dlg-results button{background:var(--panel2);border:1px solid var(--line2);color:var(--text);border-radius:999px;padding:8px 12px;cursor:pointer;font:600 13px Inter,sans-serif}
.dlg-results button:hover{border-color:var(--gold)}
.dlg-total{font-weight:700;color:var(--gold2)}
.fbox{display:flex;align-items:center;gap:8px;font-size:14px;color:var(--muted);cursor:pointer}
.fbox input{width:18px;height:18px;accent-color:var(--gold);min-height:0}

/* social */
.soc-wrap{display:grid;grid-template-columns:minmax(0,1fr) 300px;gap:30px;align-items:start}
.soc-side{display:flex;flex-direction:column;gap:14px;position:sticky;top:96px;margin-top:64px}
.soc-compose{border:1px solid var(--line2);border-radius:18px;background:var(--panel);padding:16px;display:flex;flex-direction:column;gap:10px;margin-bottom:22px}
.soc-compose textarea{width:100%;resize:vertical}
.soc-tools{display:flex;flex-wrap:wrap;align-items:center;gap:10px}.soc-tools .muted{flex:1;font-size:12px;text-align:right}
#socpreview img{max-height:200px;border-radius:12px;display:block;margin-bottom:6px}
.soc-sort{margin:18px 0 16px}
.feed{display:flex;flex-direction:column;gap:12px}
.post{border:1px solid var(--line2);border-radius:18px;background:var(--panel);padding:18px;display:flex;flex-direction:column;gap:10px;scroll-margin-top:100px}
.post.is-target{border-color:var(--gold)}
.post-h{display:flex;align-items:center;gap:12px}
.post-who{flex:1;min-width:0;display:flex;flex-wrap:wrap;align-items:center;gap:6px}.post-who a{font-size:20px;color:var(--text)}
.post-t{font-size:12px}
.sbadge{font:700 10px Inter,sans-serif;letter-spacing:.14em;padding:2px 7px;border-radius:999px;border:1px solid var(--line2);color:var(--muted)}
.sbadge-staff{color:var(--gold2);border-color:rgba(201,162,74,.6)}.sbadge-fighter{color:#7FB0FF;border-color:rgba(59,130,246,.5)}
.post-tag{font-size:12px;font-weight:700;color:var(--gold2);letter-spacing:.06em}
.post-text{margin:0;white-space:pre-wrap;word-wrap:break-word;font-size:16px}
.post-img{border-radius:12px;max-height:520px;object-fit:cover;width:100%}
.post-acts{display:flex;flex-wrap:wrap;gap:6px}
.pbtn{background:none;border:1px solid var(--line2);color:var(--muted);border-radius:999px;padding:6px 12px;font:600 13px Inter,sans-serif;cursor:pointer;min-height:36px}
.pbtn:hover{border-color:#3A3A42;color:var(--text)}.pbtn.is-on{border-color:var(--gold);color:var(--gold2)}
.post-c{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px;font-size:14px}
.post-c:empty{display:none}.post-c li{padding:8px 12px;background:var(--panel2);border-radius:10px}
.post-cf{display:flex;gap:8px}.post-cf[hidden]{display:none}.post-cf input{flex:1;background:#0A0A0D;border:1px solid var(--line2);border-radius:10px;color:var(--text);padding:8px 12px;font:14px Inter,sans-serif}
.linkbtn{background:none;border:0;color:var(--dim);font:12px Inter,sans-serif;text-decoration:underline;cursor:pointer;padding:0}

/* records, awards, week */
.regrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:12px;margin-top:28px}
.recard{border:1px solid var(--line2);border-radius:16px;background:var(--panel);padding:20px;display:flex;flex-direction:column;gap:10px}
.recard-top{display:flex;gap:14px;align-items:center}
.recard-top>span{display:flex;flex-direction:column}
.recard-n{font-size:22px}.recard-v{font-size:40px;line-height:.95}.recard-v small{font-size:14px;letter-spacing:.1em;color:var(--muted)}
.prank-mini{list-style:none;margin:0;padding:0;font-size:13px;color:var(--muted)}
.prank-mini li{display:flex;justify-content:space-between;padding:4px 0;border-top:1px solid var(--line)}
.prank-mini .prank-who{font-weight:500}
.miles{list-style:none;margin:20px 0 0;padding:0}
.mile{display:flex;gap:14px;align-items:center;padding:12px 0;border-bottom:1px solid var(--line)}
.mile-e{font-size:20px}.mile-t{flex:1;font-weight:600}
.awrow[hidden]{display:none}
.rfilters{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:26px}
.rfilters input[type=search]{min-width:180px}
.weekchips .fchip[aria-current]{border-color:var(--gold);color:var(--text)}
.steps{margin:0;padding-left:20px;display:flex;flex-direction:column;gap:6px;color:var(--muted)}.steps b{color:var(--text)}

/* staff */
.checklist{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:6px;font-size:14px;color:var(--muted)}
.checklist li{display:flex;gap:8px}.checklist li.ok{color:var(--text)}
.sreq{display:flex;flex-wrap:wrap;gap:12px;justify-content:space-between;align-items:center;padding:16px;border:1px solid var(--line2);border-radius:14px;background:var(--panel);margin-bottom:10px}
.sreq-t{display:flex;flex-direction:column;gap:4px;font-size:14px}
.sreq-done{opacity:.4;pointer-events:none}
.sreport{font-size:14px;line-height:1.75;border:1px solid var(--line2);border-radius:14px;background:var(--panel);padding:20px}
.staffbar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-top:14px;padding:12px 14px;border:1px dashed rgba(201,162,74,.5);border-radius:12px;font-size:13px}
.staffbar[hidden]{display:none}
.stools{display:inline-flex;gap:4px;margin-left:auto}
.stool{background:rgba(201,162,74,.1);border:1px solid rgba(201,162,74,.45);color:var(--gold2);border-radius:8px;padding:3px 8px;font:700 11px Inter,sans-serif;letter-spacing:.08em;cursor:pointer;min-height:28px}
.stool:hover{background:rgba(201,162,74,.25)}
.res .stool{margin-left:auto}
.feature .stools{position:absolute;top:14px;right:14px}
.sbars{display:flex;align-items:flex-end;gap:4px;height:180px;margin-top:26px;padding-bottom:18px;border-bottom:1px solid var(--line)}
.sbars-h{height:120px;margin-top:0}
.sbar{flex:1;height:100%;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;position:relative}
.sbar span{display:block;width:100%;background:#3A3A42;border-radius:4px 4px 0 0;min-height:2px}
.sbar-fight span{background:var(--gold)}
.sbar small{position:absolute;bottom:-18px;font-size:10px;color:var(--dim)}
.sbar-h{flex:0 0 90px}

@media (max-width:900px){
  .soc-wrap{grid-template-columns:1fr}.soc-side{position:static;margin-top:0}
}
@media (max-width:700px){
  .ftiles-4{grid-template-columns:repeat(2,1fr)}
  .slip{right:8px;left:8px;bottom:8px;width:auto}
  .shopgrid,.mybets,.mypicks{grid-template-columns:1fr}
  .livebar{padding:10px 16px}.livebar-t{display:none}
  .backlink{margin-left:16px}
  .hp-hi{font-size:22px}
  .mehero{padding-top:36px}
}
"""


ACCOUNT_JS = r"""
(function () {
  // ---- who's logged in (cached pages stay the same for everyone) ----
  var P = window.PFO = window.PFO || { me: null, waiting: [] };
  P.onMe = function (fn) { if (P.me) fn(P.me); else P.waiting.push(fn); };
  P.toast = function (text, kind) {
    var t = document.createElement('div'); t.className = 'pfo-toast ' + (kind || ''); t.setAttribute('role', 'status');
    t.textContent = text; document.body.appendChild(t); setTimeout(function () { t.remove(); }, 4200);
  };
  P.post = function (url, body) {
    return fetch(url, { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF': (P.me && P.me.csrf) || '' },
      body: JSON.stringify(body || {}) })
      .then(function (r) { return r.json().catch(function () { return { ok: false, message: 'Something went wrong.' }; }); })
      .catch(function () { return { ok: false, message: 'No connection. Try again.' }; });
  };
  P.esc = function (s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); };

  var slot = document.getElementById('nav-user');
  fetch('/api/me', { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (me) {
    P.me = me;
    if (slot) {
      if (me.logged_in) {
        var av = me.avatar ? '<img src="' + P.esc(me.avatar) + '" alt="">' : '<span class="nu-av">' + P.esc(me.name.slice(0, 1)) + '</span>';
        var links = '<a href="/me"><span class="nd-t">My PFO</span><span class="nd-s">Your fights, bets, fantasy and more</span></a>'
          + '<a href="/me/cards"><span class="nd-t">My cards</span><span class="nd-s">Your collection and trades</span></a>';
        if (me.levels.staff) links += '<a href="/dashboard"><span class="nd-t">Staff dashboard</span><span class="nd-s">Helper and above</span></a>';
        if (me.levels.staff) links += '<a href="/suggestions"><span class="nd-t">Suggestions</span><span class="nd-s">Helper and above · ideas from members</span></a>';
        if (me.levels.mod) links += '<a href="/cardbuilder"><span class="nd-t">Card builder</span><span class="nd-s">Moderator+ · live sign-ups and drag and drop card</span></a>'
          + '<a href="/eventdesk"><span class="nd-t">Event desk</span><span class="nd-s">Moderator+ · card DMs, check-in and results</span></a>'
          + '<a href="/signupdms"><span class="nd-t">Sign-up DMs</span><span class="nd-s">Moderator+ · approve comeback and last call DMs</span></a>'
          + '<a href="/discipline"><span class="nd-t">Warnings</span><span class="nd-s">Moderator+ · warnings, suspensions and away</span></a>';
        if (me.levels.commentary) links += '<a href="/commentary"><span class="nd-t">🎙️ Commentary desk</span><span class="nd-s">The card with a tale of the tape for every fight</span></a>';
        if (me.levels.senior) links += '<a href="/chat-activity"><span class="nd-t">Chat activity</span><span class="nd-s">Head Moderator+ · how busy the Discord is</span></a><a href="/stats"><span class="nd-t">Site stats</span><span class="nd-s">Head Moderator+</span></a>';
        links += '<div class="nu-sep"></div><button type="button" data-out="0"><span class="nd-t">Log out</span></button><button type="button" data-out="1"><span class="nd-t">Log out everywhere</span><span class="nd-s">Every phone and computer</span></button>';
        var head = '<div class="nu-head"><b>' + P.esc(me.name) + '</b><span>' + Number(me.coins || 0).toLocaleString('en-GB') + ' coins</span></div>';
        document.body.classList.add('logged-in');
        slot.innerHTML = '<button type="button" class="nu-chip" aria-expanded="false" aria-haspopup="true" title="' + P.esc(me.name) + '">' + av + '<span class="nu-name">' + P.esc(me.name) + '</span></button><div class="nu-menu" hidden>' + head + links + '</div>';
        var chip = slot.querySelector('.nu-chip'), menu = slot.querySelector('.nu-menu');
        chip.addEventListener('click', function (e) {
          e.stopPropagation();
          menu.hidden = !menu.hidden;
          chip.setAttribute('aria-expanded', !menu.hidden);
          if (!menu.hidden) {
            var navEl = document.querySelector('.nav'), burgerEl = document.querySelector('.nav-burger');
            if (navEl && navEl.classList.contains('nav-open')) { navEl.classList.remove('nav-open'); if (burgerEl) burgerEl.setAttribute('aria-expanded', 'false'); }
          }
        });
        var burgerBtn = document.querySelector('.nav-burger');
        if (burgerBtn) burgerBtn.addEventListener('click', function () { menu.hidden = true; chip.setAttribute('aria-expanded', 'false'); });
        document.addEventListener('click', function (e) { if (!slot.contains(e.target)) { menu.hidden = true; chip.setAttribute('aria-expanded', 'false'); } });
        slot.querySelectorAll('[data-out]').forEach(function (b) {
          b.addEventListener('click', function () {
            fetch('/logout' + (b.getAttribute('data-out') === '1' ? '?all=1' : ''), { method: 'POST', credentials: 'same-origin', headers: { 'X-CSRF': me.csrf } })
              .then(function () { location.href = '/'; });
          });
        });
      } else if (me.login) {
        slot.innerHTML = '<a class="btn btn-ghost nu-login" href="/login?next=' + encodeURIComponent(location.pathname + location.search) + '">Log in</a>';
      }
    }
    P.waiting.forEach(function (fn) { try { fn(me); } catch (e) { console.error(e); } });
    P.waiting = [];
  }).catch(function () {});
})();
"""


NAV_JS = r"""
(function () {
  var nav = document.querySelector('.nav');
  var burger = document.querySelector('.nav-burger');
  if (burger && nav) burger.addEventListener('click', function () {
    var open = nav.classList.toggle('nav-open');
    burger.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
  var drops = [].slice.call(document.querySelectorAll('.ndrop'));
  drops.forEach(function (d) {
    d.addEventListener('toggle', function () {
      if (d.open && window.innerWidth > 1080) drops.forEach(function (o) { if (o !== d) o.open = false; });
    });
  });
  document.addEventListener('click', function (e) {
    if (window.innerWidth <= 1080) return;
    drops.forEach(function (d) { if (d.open && !d.contains(e.target)) d.open = false; });
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') drops.forEach(function (d) { d.open = false; });
  });
})();
"""


EXTRA_JS = r"""
(function () {
  var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var root = document.documentElement;
  var nav = document.querySelector('.nav');
  var drifts = [].slice.call(document.querySelectorAll('.drift'));
  var ticking = false;

  // Scroll progress line + giant words sliding sideways with the scroll
  function frame() {
    ticking = false;
    var max = root.scrollHeight - innerHeight;
    if (nav) nav.style.setProperty('--progress', max > 0 ? Math.min(1, scrollY / max) : 0);
    if (reduce) return;
    drifts.forEach(function (el) {
      var box = el.parentNode.getBoundingClientRect();
      if (box.bottom < -200 || box.top > innerHeight + 200) return;
      var p = (innerHeight - box.top) / (innerHeight + box.height);   // 0 → 1 as the section passes
      var dir = el.classList.contains('drift-rev') ? 1 : -1;
      el.style.transform = 'translate3d(' + (dir * (p - 0.5) * 34) + '%,0,0)';
    });
  }
  function onScroll() { if (!ticking) { ticking = true; requestAnimationFrame(frame); } }
  addEventListener('scroll', onScroll, { passive: true });
  addEventListener('resize', onScroll);
  addEventListener('hashchange', function () { setTimeout(frame, 30); });
  frame();

  // Headings fallback for browsers without scroll timelines
  if (root.classList.contains('no-sdt') && 'IntersectionObserver' in window) {
    var ho = new IntersectionObserver(function (es) { es.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add('in'); ho.unobserve(e.target); } }); }, { rootMargin: '0px 0px -10% 0px' });
    document.querySelectorAll('.h-xl,.h-l,.h-m').forEach(function (h) { ho.observe(h); });
  }

  // Cursor light on cards
  if (!reduce && matchMedia('(hover: hover)').matches) {
    document.addEventListener('pointermove', function (e) {
      var card = e.target.closest && e.target.closest('.champ,.feature,.fcard,.reign,.stile');
      if (!card) return;
      var r = card.getBoundingClientRect();
      card.style.setProperty('--gx', (e.clientX - r.left) + 'px');
      card.style.setProperty('--gy', (e.clientY - r.top) + 'px');
    }, { passive: true });
  }

  // Countdown digits flip when they change
  if (!reduce) {
    document.querySelectorAll('[data-countdown] b').forEach(function (b) {
      new MutationObserver(function () {
        if (b.textContent === b.dataset.last) return;
        b.dataset.last = b.textContent;
        b.classList.remove('flip'); void b.offsetWidth; b.classList.add('flip');
      }).observe(b, { childList: true, characterData: true, subtree: true });
    });
  }
})();
"""

SITE_JS = r"""
(function () {
  var root = document.documentElement;
  var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var sdt = window.CSS && CSS.supports && CSS.supports('animation-timeline: view()');

  // Nav goes solid after scrolling (when CSS can't do it)
  var nav = document.querySelector('.nav');
  function onScroll() { if (nav) nav.classList.toggle('solid', window.scrollY > 80); }
  if (!sdt) { window.addEventListener('scroll', onScroll, { passive: true }); onScroll(); }

  // Reveal on scroll for browsers without scroll timelines
  if (!sdt && !reduce && 'IntersectionObserver' in window) {
    root.classList.add('no-sdt');
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add('in'); io.unobserve(e.target); } });
    }, { rootMargin: '0px 0px -8% 0px' });
    document.querySelectorAll('.rv,.rv2,.rv3,.rv4,.sl,.sr,.vs,.big,.bar,.draw').forEach(function (el) { io.observe(el); });
  }

  // Count-up numbers
  function countUp(el) {
    var end = parseInt(el.getAttribute('data-count'), 10);
    if (isNaN(end) || end < 2 || reduce) return;
    var start = null, dur = Math.min(1800, 600 + end * 8);
    function step(t) {
      if (!start) start = t;
      var p = Math.min(1, (t - start) / dur), eased = 1 - Math.pow(1 - p, 3);
      el.textContent = Math.round(end * eased).toLocaleString('en-GB');
      if (p < 1) requestAnimationFrame(step);
    }
    el.textContent = '0';
    requestAnimationFrame(step);
  }
  var counters = document.querySelectorAll('[data-count]');
  if ('IntersectionObserver' in window) {
    var co = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) { if (e.isIntersecting) { countUp(e.target); co.unobserve(e.target); } });
    }, { threshold: 0.4 });
    counters.forEach(function (el) { co.observe(el); });
  }

  // Countdown
  var cd = document.querySelector('[data-countdown]');
  if (cd) {
    var target = parseInt(cd.getAttribute('data-countdown'), 10) * 1000;
    var parts = {};
    cd.querySelectorAll('[data-unit]').forEach(function (el) { parts[el.getAttribute('data-unit')] = el; });
    var pad = function (n) { return String(n).padStart(2, '0'); };
    var tick = function () {
      var left = Math.max(0, Math.floor((target - Date.now()) / 1000));
      var d = Math.floor(left / 86400); left -= d * 86400;
      var h = Math.floor(left / 3600); left -= h * 3600;
      var m = Math.floor(left / 60), s = left - m * 60;
      parts.d.textContent = pad(d); parts.h.textContent = pad(h); parts.m.textContent = pad(m); parts.s.textContent = pad(s);
    };
    tick(); setInterval(tick, 1000);
  }

  // Rankings tabs
  var tabs = document.querySelectorAll('[data-tab]');
  tabs.forEach(function (tab) {
    tab.addEventListener('click', function (ev) {
      ev.preventDefault();
      var name = tab.getAttribute('data-tab');
      var group = tab.closest('[role=tablist]');
      var scope = tab.closest('.view') || document;
      group.querySelectorAll('[data-tab]').forEach(function (t) { t.setAttribute('aria-selected', t === tab ? 'true' : 'false'); });
      var kind = tab.classList.contains('lb-tab') ? '.lb-panel' : '.rank-panel';
      scope.querySelectorAll(kind + '[data-panel]').forEach(function (p) {
        var on = p.getAttribute('data-panel') === name;
        p.hidden = !on;
        if (on) { p.classList.remove('show'); void p.offsetWidth; p.classList.add('show'); }
      });
      if (tab.classList.contains('lb-tab')) { history.replaceState(null, '', '#board-' + name); }
      else { history.replaceState(null, '', '?d=' + encodeURIComponent(name)); }
    });
  });

  // Open a leaderboard from a link like /leaderboards#board-ko
  var want = location.hash.indexOf('#board-') === 0 ? location.hash.slice(7) : null;
  if (want) { var t = document.querySelector('.lb-tab[data-tab="' + want + '"]'); if (t) t.click(); }

  // Fighter search + division filter
  var search = document.getElementById('fsearch');
  if (search) {
    var cards = document.querySelectorAll('#fgrid .fcard');
    var chips = document.querySelectorAll('[data-filter]');
    var none = document.getElementById('fnone');
    var div = '';
    var apply = function () {
      var q = search.value.trim().toLowerCase(), shown = 0;
      cards.forEach(function (c) {
        var ok = (!q || c.getAttribute('data-name').indexOf(q) !== -1) && (!div || c.getAttribute('data-div') === div);
        c.hidden = !ok; if (ok) shown++;
      });
      if (none) none.hidden = shown > 0;
    };
    search.addEventListener('input', apply);
    chips.forEach(function (chip) {
      chip.addEventListener('click', function () {
        div = chip.getAttribute('data-filter');
        chips.forEach(function (c) { c.setAttribute('aria-pressed', c === chip ? 'true' : 'false'); });
        apply();
      });
    });
  }
})();
"""


V2_JS = r"""
(function () {
  var P = window.PFO = window.PFO || { me: null, waiting: [] };
  function $(s, r) { return (r || document).querySelector(s); }
  function $$(s, r) { return [].slice.call((r || document).querySelectorAll(s)); }
  var esc = function (s) { return P.esc ? P.esc(s) : String(s); };
  function store(key, value) { try { if (value === undefined) return localStorage.getItem(key); localStorage.setItem(key, value); } catch (e) { return null; } }
  function num(n) { return Number(n || 0).toLocaleString('en-GB'); }
  function loginUrl() { return '/login?next=' + encodeURIComponent(location.pathname + location.search + location.hash); }
  function needLogin(text) {
    if (P.me && P.me.login) P.toast((text || 'Log in with Discord first.') + ' Tap here to log in.', 'warn', loginUrl());
    else P.toast('Logging in isn\'t switched on yet. Use Discord for now.', 'warn');
  }
  P.toast = function (text, kind, href) {
    var t = document.createElement(href ? 'a' : 'div');
    t.className = 'pfo-toast ' + (kind || ''); t.setAttribute('role', 'status'); t.textContent = text;
    if (href) t.href = href;
    document.body.appendChild(t); setTimeout(function () { t.remove(); }, 4800);
  };
  function busy(btn, on) { if (!btn) return; btn.disabled = !!on; btn.classList.toggle('is-busy', !!on); }

  // ============ Times in the visitor's own time zone ============
  var here = 'Europe/London';
  try { here = Intl.DateTimeFormat().resolvedOptions().timeZone || here; } catch (e) {}
  var away = here !== 'Europe/London';
  var mode = store('pfo_tz') || 'local';
  function times(root) {
    $$('time[data-utc]', root).forEach(function (t) {
      if (!t.dataset.uk) t.dataset.uk = t.textContent;
      if (!away || mode === 'uk') { t.textContent = t.dataset.uk; t.removeAttribute('title'); return; }
      var d = new Date(+t.dataset.utc * 1000);
      var txt = d.toLocaleDateString('en-GB', { weekday: 'short', day: 'numeric', month: 'short' }).replace(',', '') + ' · ' +
        d.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }) + ' your time';
      t.textContent = t.dataset.up ? txt.toUpperCase() : txt;
      t.title = t.dataset.uk;
    });
  }
  P.times = times;
  times();
  var tzb = $('#tzbtn');
  if (tzb && away) {
    tzb.hidden = false;
    var label = function () { tzb.textContent = mode === 'uk' ? 'Times: UK' : 'Times: your time'; };
    label();
    tzb.addEventListener('click', function () { mode = mode === 'uk' ? 'local' : 'uk'; store('pfo_tz', mode); label(); times(); });
  }

  // Small countdowns ("2d 4h")
  function countdowns() {
    $$('[data-countdown-small]').forEach(function (el) {
      var left = Math.max(0, Math.floor(+el.getAttribute('data-countdown-small') - Date.now() / 1000));
      var d = Math.floor(left / 86400), h = Math.floor(left % 86400 / 3600), m = Math.floor(left % 3600 / 60);
      el.textContent = left <= 0 ? 'now' : (d ? d + 'd ' : '') + (d || h ? h + 'h ' : '') + m + 'm';
    });
  }
  countdowns(); setInterval(countdowns, 30000);

  // ============ Back links ============
  (function () {
    var ref = document.referrer;
    if (!ref || ref.indexOf(location.origin) !== 0) return;
    var from = new URL(ref), path = from.pathname;
    if (path === location.pathname && from.search === location.search) return;
    var label = null;
    if (path === '/rankings') label = from.searchParams.get('d') ? decodeURIComponent(from.searchParams.get('d')) + ' rankings' : 'Rankings';
    else if (path.indexOf('/event/') === 0) label = decodeURIComponent(path.slice(7));
    else if (path.indexOf('/fighter/') === 0 && location.pathname !== path) label = 'Back to fighter';
    else {
      var names = { '/live': 'Live card', '/results': 'Results', '/fighters': 'Fighters', '/sportsbook': 'Sportsbook', '/fantasy': 'Fantasy',
        '/titles': 'Titles', '/leaderboards': 'Leaderboards', '/compare': 'Head to head', '/me': 'My PFO', '/staff': 'Staff', '/dashboard': 'Staff dashboard', '/commentary': 'Commentary', '/cardbuilder': 'Card builder', '/eventdesk': 'Event desk', '/signupdms': 'Sign-up DMs', '/discipline': 'Warnings', '/teams': 'Teams', '/social': 'Social',
        '/records': 'Records', '/awards': 'Awards', '/week': 'The week', '/hall-of-fame': 'Hall of Fame', '/': 'Home' };
      label = names[path] || null;
    }
    if (!label || location.pathname === '/') return;
    var a = document.createElement('a');
    a.className = 'backlink'; a.href = ref; a.textContent = '← ' + label;
    a.addEventListener('click', function (e) { if (history.length > 1) { e.preventDefault(); history.back(); } });
    var main = $('#main');
    if (main) main.insertBefore(a, main.firstChild);
  })();

  // ============ Home page panel ============
  P.onMe(function (me) {
    var slot = $('#homepanel');
    if (!slot || !me.logged_in) return;
    fetch('/api/home', { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
      slot.innerHTML = d.html || ''; times(slot); countdowns();
    }).catch(function () {});
  });

  // ============ Coins shown on the page ============
  function showCoins(n) { $$('[data-my-coins]').forEach(function (el) { el.textContent = num(n); }); if (P.me) P.me.coins = n; }
  P.onMe(function (me) { if (me.logged_in) showCoins(me.coins); else $$('[data-my-coins]').forEach(function (el) { el.textContent = 'Log in'; }); });

  // ============ Sign-ups ============
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-signup]');
    if (!b) return;
    if (!P.me || !P.me.logged_in) { needLogin('Log in to sign up.'); return; }
    var leaving = b.getAttribute('data-signed') === '1';
    if (leaving && !confirm('Take yourself off the sign-up list?')) return;
    busy(b, true);
    P.post('/api/signup', { session_id: b.getAttribute('data-signup'), action: leaving ? 'withdraw' : 'join' }).then(function (d) {
      busy(b, false);
      P.toast(d.message, d.ok ? 'ok' : 'bad');
      if (!d.ok) return;
      b.setAttribute('data-signed', d.signed ? '1' : '0');
      b.textContent = d.signed ? 'WITHDRAW' : 'SIGN UP';
      b.classList.toggle('btn-gold', !d.signed); b.classList.toggle('btn-ghost', !!d.signed);
      $$('[data-count-for="' + b.getAttribute('data-signup') + '"]').forEach(function (el) { el.textContent = d.count; });
      var card = b.closest('.sucard'); if (card) card.classList.toggle('sucard-on', !!d.signed);
    });
  });

  // ============ Follow ============
  var follows = $$('[data-follow]');
  if (follows.length) P.onMe(function (me) {
    var paint = function (b, on) {
      b.setAttribute('data-on', on ? '1' : '0');
      b.textContent = on ? '★ FOLLOWING' : '☆ FOLLOW';
      b.classList.toggle('is-on', on);
    };
    var setup = function (ids) {
      follows.forEach(function (b) {
        if (me.logged_in && b.getAttribute('data-follow') === me.id) return;
        b.hidden = false;
        paint(b, ids.indexOf(b.getAttribute('data-follow')) >= 0 || b.getAttribute('data-on') === '1');
        b.addEventListener('click', function () {
          if (!me.logged_in) { needLogin('Log in to follow fighters.'); return; }
          busy(b, true);
          P.post('/api/follow', { fighter_id: b.getAttribute('data-follow') }).then(function (d) {
            busy(b, false);
            if (!d.ok) { P.toast(d.message, 'bad'); return; }
            paint(b, d.following); P.toast(d.following ? 'Following. Their fights show on your home page and in My PFO.' : 'Unfollowed.', 'ok');
          });
        });
      });
    };
    if (!me.logged_in) { setup([]); return; }
    fetch('/api/following', { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) { setup(d.ids || []); });
  });

  // ============ Weekly tasks ============
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-claim-tasks]');
    if (!b) return;
    busy(b, true);
    P.post('/api/tasks/claim', {}).then(function (d) {
      busy(b, false); P.toast(d.message, d.ok ? 'ok' : 'bad');
      if (d.ok) { showCoins(d.balance); b.outerHTML = '<span class="muted">Claimed. Nice work.</span>'; }
    });
  });

  // ============ My bets (with cash out) ============
  function loadMyBets() {
    var slots = $$('[data-mybets]');
    if (!slots.length) return;
    fetch('/api/bets/me', { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
      if (!d.ok) return;
      var section = $('#mybets'); if (section) section.hidden = !d.bets.length && !(d.duels || []).length;
      var icons = { open: '⏳', won: '✅', lost: '❌', void: '↩️', cashed: '💸' };
      var html = d.bets.length ? d.bets.map(function (b) {
        var legs = b.legs.map(function (l) {
          return '<li class="leg leg-' + esc(l.status) + '"><span>' + esc(l.label) + '</span><span class="tab">' + Number(l.odds).toFixed(2) + '</span></li>';
        }).join('');
        var right = b.status === 'open' ? 'Returns <b>' + num(b.returns) + '</b>' : b.status === 'won' || b.status === 'cashed' ? 'Paid <b class="gold">' + num(b.payout) + '</b>' : '';
        var co = b.cashout ? '<button type="button" class="btn btn-gold btn-sm" data-cashout="' + b.id + '" data-amount="' + b.cashout + '">CASH OUT ' + num(b.cashout) + '</button>' : '';
        if (b.refund !== null && b.refund !== undefined) co += '<button type="button" class="btn btn-ghost btn-sm" data-betrefund="' + b.id + '" data-stake="' + b.stake + '" title="' + b.refund + ' min left">REFUND</button>';
        return '<article class="mybet mybet-' + esc(b.status) + '"><div class="mybet-h"><span>' + (icons[b.status] || '') + ' ' +
          (b.legs.length > 1 ? b.legs.length + '-FOLD' : 'SINGLE') + ' · ' + esc(b.event) + '</span><span class="tab">' + num(b.stake) + ' @ ' +
          Number(b.odds).toFixed(2) + '</span></div><ol class="mybet-legs">' + legs + '</ol><div class="mybet-f"><span>' + right + '</span>' + co + '</div></article>';
      }).join('') : '<p class="muted">No bets yet.</p>';
      if ((d.duels || []).length) html = (d.bets.length ? html : '') + d.duels.map(function (h) {
        var state = h.status === 'open' ? 'Waiting for ' + esc(h.who || 'someone') + ' to take it' : h.status === 'matched' ? 'Winner takes <b>' + num(h.pot) + '</b>' :
          h.won === 'back' ? 'Coins back' : h.won ? 'Won <b class="gold">' + num(h.pot - h.stake) + '</b>' : 'Lost';
        return '<article class="mybet"><div class="mybet-h"><span>Head-to-head' + (h.who ? ' vs ' + esc(h.who) : '') + '</span><span class="tab">' + num(h.stake) + '</span></div><ol class="mybet-legs"><li class="leg"><span>' +
          esc(h.mine) + ' to beat ' + esc(h.theirs) + '</span></li></ol><div class="mybet-f"><span>' + state + '</span>' + (h.cancel ? '<button type="button" class="btn btn-ghost btn-sm" data-duel-cancel="' + h.id + '">Cancel</button>' : '') + '</div></article>';
      }).join('');
      slots.forEach(function (s) { s.innerHTML = '<div class="mybets">' + html + '</div>'; });
    }).catch(function () {});
  }
  P.loadMyBets = loadMyBets;
  P.onMe(function (me) { if (me.logged_in) loadMyBets(); else $$('[data-mybets]').forEach(function (s) { s.innerHTML = ''; }); });
  document.addEventListener('click', function (e) {
    var r = e.target.closest && e.target.closest('[data-betrefund]');
    if (!r) return;
    if (!confirm('Refund this bet? You get ' + num(r.getAttribute('data-stake')) + ' coins back and the bet is cancelled.')) return;
    busy(r, true);
    P.post('/api/bets/refund', { bet_id: r.getAttribute('data-betrefund') }).then(function (d) {
      busy(r, false); P.toast(d.message, d.ok ? 'ok' : 'bad');
      if (d.ok) showCoins(d.balance);
      loadMyBets();
    });
  });
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-cashout]');
    if (!b) return;
    var amount = b.getAttribute('data-amount');
    if (!confirm('Cash out now for ' + num(amount) + ' coins? The bet ends and the rest of the legs no longer count.')) return;
    busy(b, true);
    P.post('/api/bets/cashout', { bet_id: b.getAttribute('data-cashout'), expected: amount }).then(function (d) {
      busy(b, false); P.toast(d.message, d.ok ? 'ok' : 'bad');
      if (d.ok) showCoins(d.balance);
      loadMyBets();
    });
  });

  // ============ Sportsbook: slip and live odds ============
  var markets = $$('.sbmarket[data-open]');
  if (markets.length) {
    var slip = { market: null, event: '', legs: {} };
    var box = $('#slip');
    var paint = function () {
      var keys = Object.keys(slip.legs);
      $$('.obtn').forEach(function (b) {
        var leg = slip.legs[b.getAttribute('data-pos')];
        var m = b.closest('.sbmarket').getAttribute('data-market');
        b.classList.toggle('is-picked', !!leg && m === slip.market && leg.pick === b.getAttribute('data-pick') && (leg.method || '') === b.getAttribute('data-method'));
      });
      if (!box) return;
      box.hidden = !keys.length;
      var total = 1;
      $('#sliplegs').innerHTML = keys.map(function (k) {
        var l = slip.legs[k]; var o = currentOdds(slip.market, k, l.pick, l.method); total *= o;
        return '<li><span>' + esc(l.label) + '</span><span class="tab">' + o.toFixed(2) + '</span><button type="button" data-unpick="' + k + '" aria-label="Remove">✕</button></li>';
      }).join('');
      var cap = parseFloat(box.getAttribute('data-cap')) || 0, capped = cap && total > cap;
      if (capped) total = cap;
      $('#slipodds').textContent = keys.length ? (keys.length > 1 ? keys.length + '-fold @ ' : 'Single @ ') + total.toFixed(2) + (capped ? ' (max)' : '') + ' · ' + slip.event : '';
      var stake = parseInt($('#slipstake').value, 10) || 0;
      $('#slipret').textContent = stake ? 'Returns ' + num(Math.round(stake * total)) : '';
      document.body.classList.toggle('has-slip', !!keys.length);
    };
    var currentOdds = function (market, pos, pick, method) {
      var b = $('.sbmarket[data-market="' + market + '"] [data-o="' + pos + ':' + pick + ':' + (method || '') + '"]');
      if (!b) return 1;
      var el = b.querySelector('.odds') || b.querySelector('b');
      return parseFloat(el ? el.textContent : '1') || 1;
    };
    document.addEventListener('click', function (e) {
      var b = e.target.closest && e.target.closest('.obtn');
      if (b) {
        if (!P.me || !P.me.logged_in) { needLogin('Log in to bet.'); return; }
        var section = b.closest('.sbmarket'), m = section.getAttribute('data-market'), pos = b.getAttribute('data-pos');
        if (slip.market && slip.market !== m) { slip.legs = {}; P.toast('Your slip can only have one card. Started a new slip.', 'warn'); }
        slip.market = m; slip.event = section.getAttribute('data-event');
        var same = slip.legs[pos] && slip.legs[pos].pick === b.getAttribute('data-pick') && (slip.legs[pos].method || '') === b.getAttribute('data-method');
        if (same) delete slip.legs[pos];
        else slip.legs[pos] = { pick: b.getAttribute('data-pick'), method: b.getAttribute('data-method') || null, label: b.getAttribute('data-label') };
        if (!Object.keys(slip.legs).length) slip.market = null;
        paint(); return;
      }
      var x = e.target.closest && e.target.closest('[data-unpick]');
      if (x) { delete slip.legs[x.getAttribute('data-unpick')]; if (!Object.keys(slip.legs).length) slip.market = null; paint(); }
    });
    if (box) {
      $('#slipstake').addEventListener('input', paint);
      $('#slipclear').addEventListener('click', function () { slip.legs = {}; slip.market = null; paint(); });
      $('#slipgo').addEventListener('click', function () {
        var stake = parseInt($('#slipstake').value, 10) || 0;
        if (stake < 1) { P.toast('Put in a stake first.', 'warn'); return; }
        var legs = Object.keys(slip.legs).map(function (k) { return { pos: +k, pick: slip.legs[k].pick, method: slip.legs[k].method }; });
        var btn = this; busy(btn, true);
        P.post('/api/bet', { market_id: slip.market, legs: legs, stake: stake }).then(function (d) {
          busy(btn, false); P.toast(d.message, d.ok ? 'ok' : 'bad');
          if (!d.ok) return;
          showCoins(d.balance); slip.legs = {}; slip.market = null; $('#slipstake').value = ''; paint(); loadMyBets();
        });
      });
    }
    var how = $('[data-howbet]');
    P.onMe(function (me) { if (how && me.logged_in) how.textContent = 'Tap any odds to add them to your slip. ' + num(me.coins) + ' coins to play with.'; });

    // Live odds every 10 seconds
    var refresh = function () {
      if (document.hidden) return;
      markets.forEach(function (section) {
        var id = section.getAttribute('data-market');
        fetch('/api/odds?market=' + id, { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
          if (!d.ok) return;
          if (!d.open) { $$('.obtn', section).forEach(function (b) { b.disabled = true; }); return; }
          Object.keys(d.odds).forEach(function (pos) {
            var o = d.odds[pos];
            ['a', 'b'].forEach(function (pick) {
              var main = $('[data-o="' + pos + ':' + pick + ':"] .odds', section);
              if (main) flash(main, o[pick].toFixed(2), +main.textContent);
              ['KO/TKO', 'SUB', 'DEC', 'R1', 'R2', 'R3'].forEach(function (m) {
                var el = $('[data-o="' + pos + ':' + pick + ':' + m + '"] b', section);
                if (el && o.methods[pick + m]) flash(el, o.methods[pick + m].toFixed(2), +el.textContent);
              });
            });
          });
          if (slip.market === id) paint();
        }).catch(function () {});
      });
    };
    var flash = function (el, text, before) {
      if (el.textContent === text) return;
      var cls = parseFloat(text) < before ? 'flash-down' : 'flash-up';
      el.textContent = text; el.classList.remove('flash-up', 'flash-down'); void el.offsetWidth; el.classList.add(cls);
    };
    setInterval(refresh, 10000);
  }

  // ============ Fantasy manager ============
  var teamSlot = $('[data-myteam]');
  if (teamSlot) {
    var F = null;
    var act = function (body, btn) {
      busy(btn, true);
      return P.post('/api/fantasy', body).then(function (d) { busy(btn, false); P.toast(d.message, d.ok ? 'ok' : 'bad'); if (d.ok) loadTeam(); return d; });
    };
    var loadTeam = function () {
      fetch('/api/fantasy/me', { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
        if (!d.ok) return;
        F = d; drawTeam(); drawPrices();
      });
    };
    var drawTeam = function () {
      var d = F, spent = d.team.reduce(function (a, p) { return a + p.paid; }, 0);
      var rules = d.round ? 'Swaps open for <b>' + esc(d.round.event || 'this card') + '</b> · ' + d.swaps_left + ' swap' + (d.swaps_left === 1 ? '' : 's') + ' left · ' +
        d.captain_left + ' captain change' + (d.captain_left === 1 ? '' : 's') + ' left · locks <time data-utc="' + d.round.locks_at + '">' + esc(d.round.locks_text) + '</time>'
        : d.free_changes ? 'Changes are free until your first card locks.' : 'Swaps open when the next card is announced.';
      var picks = d.team.map(function (p) {
        return '<li class="mypick' + (p.captain ? ' is-cap' : '') + '"><span class="mypick-n"><a href="/fighter/' + p.id + '">' + esc(p.name) + '</a>' +
          (p.captain ? ' <span class="cap">★ CAPTAIN</span>' : '') + '<span class="muted">' + esc(p.division) + ' · paid ' + p.paid + ' · ' + p.points + ' pts</span></span>' +
          (p.captain ? '' : '<button type="button" class="btn btn-ghost btn-sm" data-fcap="' + p.pick_id + '">MAKE CAPTAIN</button>') +
          '<button type="button" class="btn btn-ghost btn-sm" data-fdrop="' + p.pick_id + '">REMOVE</button></li>';
      }).join('');
      for (var i = d.team.length; i < d.size; i++) picks += '<li class="mypick mypick-empty"><span class="muted">Empty slot · add from the price list below</span></li>';
      var leagues = d.leagues.map(function (l) {
        return '<div class="pbox"><h3 class="pbox-h">' + esc(l.name.toUpperCase()) + '</h3><p class="muted">Code <b class="tab">' + esc(l.code) + '</b> · ' + l.members + ' in it</p><ol class="prank">' +
          l.table.map(function (t, n) { return '<li' + (t.me ? ' class="is-me"' : '') + '><span class="prank-n">' + (n + 1) + '</span><span class="prank-who">' + esc(t.name) + '</span><span class="prank-v tab">' + t.points + '</span></li>'; }).join('') +
          '</ol><button type="button" class="btn btn-ghost btn-sm" data-fleave="' + l.id + '">LEAVE</button></div>';
      }).join('');
      var history = d.history.length ? '<div class="tscroll"><table class="ftable"><thead><tr><th>CARD</th><th class="r">POINTS</th><th>CAPTAIN</th><th>BEST PICK</th><th class="r">RANK AFTER</th></tr></thead><tbody>' +
        d.history.slice().reverse().map(function (h) { return '<tr><td>' + esc(h.event) + '</td><td class="tab r">' + h.points + '</td><td>' + esc(h.captain) + '</td><td>' + esc(h.best) + ' (' + h.best_points + ')</td><td class="tab r">' + (h.rank ? '#' + h.rank + ' of ' + h.of : '–') + '</td></tr>'; }).join('') +
        '</tbody></table></div>' : '<p class="muted">Your points for each card show here once a card you played is scored.</p>';
      teamSlot.innerHTML =
        '<div class="mt-top"><div class="mt-num"><span class="d fan-big">' + d.points + '</span><span class="muted">POINTS' + (d.rank ? ' · #' + d.rank + ' of ' + d.of : '') + '</span></div>' +
        '<div class="mt-num"><span class="d fan-big">' + d.bank + '</span><span class="muted">BANK · ' + spent + '/' + d.budget + ' SPENT</span></div><p class="mt-rules">' + rules + '</p></div>' +
        '<ol class="mypicks">' + picks + '</ol>' +
        '<h3 class="sec-h">MINI LEAGUES</h3><div class="pgrid">' + leagues +
        '<div class="pbox"><h3 class="pbox-h">START OR JOIN</h3><div class="mt-form"><input id="lgname" maxlength="40" placeholder="League name"><button type="button" class="btn btn-gold btn-sm" id="lgmake">START</button></div>' +
        '<div class="mt-form"><input id="lgcode" maxlength="12" placeholder="Code, e.g. ABC-1234"><button type="button" class="btn btn-ghost btn-sm" id="lgjoin">JOIN</button></div></div></div>' +
        '<h3 class="sec-h">MY HISTORY</h3>' + history;
      times(teamSlot);
      $('#lgmake').addEventListener('click', function () { act({ action: 'league_create', name: $('#lgname').value }, this); });
      $('#lgjoin').addEventListener('click', function () { act({ action: 'league_join', code: $('#lgcode').value }, this); });
    };
    var drawPrices = function () {
      var mine = {}; F.team.forEach(function (p) { mine[p.id] = p; });
      $$('#ptable tbody tr').forEach(function (tr) {
        var id = tr.getAttribute('data-id'), cell = tr.querySelector('.td-act');
        if (!cell) return;
        if (mine[id]) { cell.innerHTML = '<span class="muted">IN TEAM</span>'; return; }
        var full = F.team.length >= F.size, price = +tr.getAttribute('data-price');
        cell.innerHTML = '<button type="button" class="btn btn-ghost btn-sm" data-fadd="' + id + '"' + (full || price > F.bank ? ' disabled title="' + (full ? 'Team full: remove someone first' : 'Not enough in the bank') + '"' : '') + '>ADD</button>';
      });
    };
    teamSlot.parentNode.addEventListener('click', function (e) {
      var t = e.target.closest('button'); if (!t) return;
      if (t.hasAttribute('data-fcap')) act({ action: 'captain', pick_id: t.getAttribute('data-fcap') }, t);
      if (t.hasAttribute('data-fdrop') && confirm('Remove them from your team? Once a card is announced this uses a swap.')) act({ action: 'remove', pick_id: t.getAttribute('data-fdrop') }, t);
      if (t.hasAttribute('data-fleave') && confirm('Leave this league?')) act({ action: 'league_leave', league_id: t.getAttribute('data-fleave') }, t);
    });
    var ptable = $('#ptable');
    if (ptable) ptable.addEventListener('click', function (e) {
      var t = e.target.closest('[data-fadd]'); if (t) act({ action: 'add', fighter_id: t.getAttribute('data-fadd') }, t);
    });
    P.onMe(function (me) { if (me.logged_in) loadTeam(); });
  }

  // ============ Shop ============
  var dlg = $('#buydialog');
  if (dlg) {
    var item = null, target = null;
    var field = function (name, on) { var f = $('[data-f="' + name + '"]', dlg); if (f) f.hidden = !on; };
    var total = function () {
      var amount = parseInt($('#buyamount').value, 10) || 0, cost = item.price;
      if (item.key === 'gift') cost = amount ? amount + Math.max(1, Math.round(amount * item.fee)) : 0;
      if (item.key === 'bounty') cost = amount;
      $('#buyfee').textContent = item.key === 'gift' && amount ? 'Fee ' + num(cost - amount) : item.key === 'bounty' ? 'At least ' + num(item.min) : '';
      $('#buytotal').textContent = cost ? 'Costs ' + num(cost) + ' coins' + (P.me && P.me.logged_in ? ' · you have ' + num(P.me.coins) : '') : '';
    };
    document.addEventListener('click', function (e) {
      var b = e.target.closest && e.target.closest('[data-buy]');
      if (!b) return;
      if (!P.me || !P.me.logged_in) { needLogin('Log in to buy from the shop.'); return; }
      item = JSON.parse(b.getAttribute('data-buy')); target = null;
      $('#buyname').textContent = item.name.toUpperCase();
      $('#buyabout').textContent = item.staff ? 'Staff check this one first. If they say no, you get your coins back.' : '';
      field('target', item.target); field('amount', item.amount); field('choices', !!item.choices); field('text', !!item.text);
      $('#buytarget').value = ''; $('#buyresults').innerHTML = ''; $('#buyamount').value = item.min || ''; $('#buytext').value = '';
      if (item.text) { $('#buytextl').textContent = item.text[0]; $('#buytext').maxLength = item.text[1]; }
      if (item.choices) $('#buychoice').innerHTML = Object.keys(item.choices).map(function (k) { return '<option value="' + esc(k) + '">' + esc(item.choices[k]) + '</option>'; }).join('');
      $('#buygo').textContent = item.key === 'gift' ? 'SEND' : item.key === 'bounty' ? 'PLACE BOUNTY' : item.key === 'mystery_box' ? 'OPEN A BOX' : 'BUY';
      total();
      if (dlg.showModal) dlg.showModal(); else dlg.setAttribute('open', '');
    });
    $('#buyamount').addEventListener('input', total);
    var timer = null;
    $('#buytarget').addEventListener('input', function () {
      var q = this.value.trim(); target = null; clearTimeout(timer);
      if (q.length < 2) { $('#buyresults').innerHTML = ''; return; }
      timer = setTimeout(function () {
        fetch('/api/members?q=' + encodeURIComponent(q) + (item.key === 'gift' ? '' : '&fighters=1'), { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
          $('#buyresults').innerHTML = (d.results || []).map(function (m) { return '<button type="button" data-pickm="' + m.id + '">' + esc(m.name) + '</button>'; }).join('') || '<span class="muted">Nobody found.</span>';
        });
      }, 250);
    });
    $('#buyresults').addEventListener('click', function (e) {
      var b = e.target.closest('[data-pickm]'); if (!b) return;
      target = b.getAttribute('data-pickm'); $('#buytarget').value = b.textContent; $('#buyresults').innerHTML = '';
    });
    $('#buygo').addEventListener('click', function () {
      if (item.target && !target) { P.toast('Pick who first.', 'warn'); return; }
      var btn = this; busy(btn, true);
      P.post('/api/shop/buy', { item: item.key, target_id: target, amount: $('#buyamount').value, choice: item.choices ? $('#buychoice').value : null, text: $('#buytext').value })
        .then(function (d) {
          busy(btn, false);
          if (!d.ok) { P.toast(d.message, 'bad'); return; }
          showCoins(d.balance); dlg.close ? dlg.close() : dlg.removeAttribute('open');
          P.toast(d.message, 'ok');
          if (d.pack_id) { location.href = '/me/cards?pack=' + d.pack_id; }
        });
    });
  }

  // ============ Social ============
  var feed = $('#feed');
  if (feed) {
    var sort = 'new', oldest = null, me = null;
    var ago = function (t) {
      var s = Math.floor(Date.now() / 1000 - t);
      if (s < 60) return 'now'; if (s < 3600) return Math.floor(s / 60) + 'm'; if (s < 86400) return Math.floor(s / 3600) + 'h';
      return new Date(t * 1000).toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
    };
    var card = function (p, staff) {
      var av = p.avatar ? '<img class="av av-sm" src="' + esc(p.avatar) + '" alt="" loading="lazy">' : '<span class="av av-sm">' + esc(p.name.slice(0, 1)) + '</span>';
      var comments = p.comments.map(function (c) {
        return '<li><b>' + esc(c.name) + '</b>' + (c.fighter ? ' <span class="sbadge">FIGHTER</span>' : '') + ' ' + esc(c.text) +
          (staff ? ' <button type="button" class="linkbtn" data-sremove="' + p.id + '" data-comment="' + c.id + '">remove</button>' : '') + '</li>';
      }).join('');
      return '<article class="post" id="post-' + p.id + '" data-post="' + p.id + '"><header class="post-h">' + av + '<span class="post-who"><a href="/fighter/' + p.user_id + '" class="d">' + esc(p.name) + '</a>' +
        (p.badge ? ' <span class="sbadge sbadge-' + p.badge.toLowerCase() + '">' + p.badge + '</span>' : '') + (p.rank ? ' <span class="muted">' + esc(p.rank) + '</span>' : '') +
        '</span><span class="muted post-t">' + ago(p.at) + '</span></header>' +
        (p.event ? '<span class="post-tag">#' + esc(p.event) + '</span>' : '') + '<p class="post-text">' + esc(p.text) + '</p>' +
        (p.image ? '<img class="post-img" src="' + esc(p.image) + '" alt="Photo from ' + esc(p.name) + '" loading="lazy">' : '') +
        '<div class="post-acts"><button type="button" class="pbtn' + (p.mine === 1 ? ' is-on' : '') + '" data-vote="1">▲ <span>' + p.likes + '</span></button>' +
        '<button type="button" class="pbtn' + (p.mine === -1 ? ' is-on' : '') + '" data-vote="-1">▼ <span>' + p.dislikes + '</span></button>' +
        '<button type="button" class="pbtn" data-copen>💬 ' + p.comment_count + '</button>' +
        (p.own || staff ? '<button type="button" class="pbtn" data-sremove="' + p.id + '">Remove</button>' : '<button type="button" class="pbtn" data-sreport>Report</button>') +
        '</div><ul class="post-c">' + comments + '</ul><div class="post-cf" hidden><input maxlength="300" placeholder="Write a comment"><button type="button" class="btn btn-ghost btn-sm" data-csend>SEND</button></div></article>';
    };
    var load = function (more) {
      var url = '/api/social/feed?sort=' + sort + (more && oldest ? '&before=' + oldest : '');
      fetch(url, { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
        var html = d.posts.map(function (p) { return card(p, d.staff); }).join('');
        if (more) feed.insertAdjacentHTML('beforeend', html);
        else feed.innerHTML = html || '<p class="muted">' + esc(d.empty || 'No posts yet. Be the first.') + '</p>';
        if (d.posts.length) oldest = d.posts[d.posts.length - 1].id;
        $('#feedmore').hidden = d.posts.length < 20 || sort === 'top';
        if (location.hash.indexOf('#post-') === 0 && !more) { var t = $(location.hash); if (t) { t.classList.add('is-target'); t.scrollIntoView({ block: 'center' }); } }
      });
    };
    $$('[data-sort]').forEach(function (b) {
      b.addEventListener('click', function () {
        sort = b.getAttribute('data-sort'); oldest = null;
        $$('[data-sort]').forEach(function (o) { o.setAttribute('aria-selected', o === b ? 'true' : 'false'); });
        load(false);
      });
    });
    $('#feedmore').addEventListener('click', function () { load(true); });
    P.onMe(function (m) {
      me = m; $('#compose').hidden = !m.logged_in; $('#soclogin').hidden = !!m.logged_in; load(false);
    });
    var text = $('#soctext'), img = $('#socimg');
    if (text) text.addEventListener('input', function () { $('#soccount').textContent = text.value.length + '/500'; });
    if (img) img.addEventListener('change', function () {
      var f = img.files[0]; $('#socpreview').innerHTML = '';
      if (!f) return;
      if (f.size > 5 * 1024 * 1024) { P.toast('Images can be up to 5 MB.', 'bad'); img.value = ''; return; }
      var u = URL.createObjectURL(f); $('#socpreview').innerHTML = '<img src="' + u + '" alt="Your photo"><button type="button" class="linkbtn" id="socimgx">remove photo</button>';
      $('#socimgx').addEventListener('click', function () { img.value = ''; $('#socpreview').innerHTML = ''; });
    });
    var postBtn = $('#socpost');
    if (postBtn) postBtn.addEventListener('click', function () {
      if (!text.value.trim() && !(img.files && img.files[0])) { P.toast('Write something first.', 'warn'); return; }
      var fd = new FormData(); fd.append('text', text.value); fd.append('event', $('#socevent').value);
      if (img.files && img.files[0]) fd.append('image', img.files[0]);
      busy(postBtn, true);
      fetch('/api/social/post', { method: 'POST', credentials: 'same-origin', headers: { 'X-CSRF': me.csrf }, body: fd })
        .then(function (r) { return r.json(); }).then(function (d) {
          busy(postBtn, false); P.toast(d.message, d.ok ? 'ok' : 'bad');
          if (d.ok) { text.value = ''; img.value = ''; $('#socpreview').innerHTML = ''; $('#soccount').textContent = '0/500'; sort = 'new'; load(false); }
        }).catch(function () { busy(postBtn, false); P.toast('Couldn\'t post. Try again.', 'bad'); });
    });
    feed.addEventListener('click', function (e) {
      var post = e.target.closest('[data-post]'); if (!post) return;
      var id = post.getAttribute('data-post'), b;
      if ((b = e.target.closest('[data-vote]'))) {
        if (!me || !me.logged_in) { needLogin('Log in to vote.'); return; }
        P.post('/api/social/vote', { post_id: id, value: b.getAttribute('data-vote') }).then(function (d) {
          if (!d.ok) { P.toast(d.message, 'bad'); return; }
          var btns = $$('[data-vote]', post);
          btns[0].querySelector('span').textContent = d.likes; btns[1].querySelector('span').textContent = d.dislikes;
          btns[0].classList.toggle('is-on', d.mine === 1); btns[1].classList.toggle('is-on', d.mine === -1);
        });
      } else if (e.target.closest('[data-copen]')) {
        if (!me || !me.logged_in) { needLogin('Log in to comment.'); return; }
        var f = $('.post-cf', post); f.hidden = !f.hidden; if (!f.hidden) $('input', f).focus();
      } else if ((b = e.target.closest('[data-csend]'))) {
        var input = $('.post-cf input', post);
        if (!input.value.trim()) return;
        busy(b, true);
        P.post('/api/social/comment', { post_id: id, text: input.value }).then(function (d) {
          busy(b, false);
          if (!d.ok) { P.toast(d.message, 'bad'); return; }
          $('.post-c', post).insertAdjacentHTML('beforeend', '<li><b>' + esc(d.name) + '</b> ' + esc(input.value) + '</li>'); input.value = '';
        });
      } else if (e.target.closest('[data-sreport]')) {
        if (!me || !me.logged_in) { needLogin('Log in to report posts.'); return; }
        if (!confirm('Report this post to staff?')) return;
        P.post('/api/social/report', { post_id: id }).then(function (d) { P.toast(d.message, d.ok ? 'ok' : 'bad'); });
      } else if ((b = e.target.closest('[data-sremove]'))) {
        if (!confirm('Remove this ' + (b.hasAttribute('data-comment') ? 'comment' : 'post') + '? It goes from Discord too.')) return;
        P.post('/api/social/remove', { post_id: id, comment_id: b.getAttribute('data-comment') }).then(function (d) {
          P.toast(d.message, d.ok ? 'ok' : 'bad');
          if (d.ok) { if (b.hasAttribute('data-comment')) b.closest('li').remove(); else post.remove(); }
        });
      }
    });
  }

  // ============ Awards filters ============
  var alist = $('#alist');
  if (alist) {
    var kind = '', ev = $('#aevent');
    var apply = function () {
      var shown = 0;
      $$('.awrow', alist).forEach(function (r) {
        var ok = (!kind || r.getAttribute('data-kind') === kind) && (!ev.value || r.getAttribute('data-event') === ev.value);
        r.hidden = !ok; if (ok) shown++;
      });
      $('#anone').hidden = shown > 0;
    };
    $$('[data-akind]').forEach(function (b) {
      b.addEventListener('click', function () {
        kind = b.getAttribute('data-akind');
        $$('[data-akind]').forEach(function (o) { o.setAttribute('aria-pressed', o === b ? 'true' : 'false'); });
        apply();
      });
    });
    ev.addEventListener('change', apply);
  }

  // ============ Staff dashboard buttons ============
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-shopreq]');
    if (!b) return;
    var ok = b.getAttribute('data-ok') === '1';
    if (!confirm(ok ? 'Approve this request?' : 'Refund this request? The coins go back to them.')) return;
    busy(b, true);
    P.post('/api/staff/shop', { item_id: b.getAttribute('data-shopreq'), approve: ok }).then(function (d) {
      busy(b, false); P.toast(d.message, d.ok ? 'ok' : 'bad');
      if (d.ok) b.closest('.sreq').classList.add('sreq-done');
    });
  });

  // ============ Staff tools on pages ============
  P.onMe(function (me) {
    if (!me.logged_in || !me.levels.staff) return;
    document.body.classList.add('is-staff');
    $$('[data-staff-only]').forEach(function (el) { el.hidden = false; });
    // Results: edit / swap winner / remove
    var rows = $$('.res[data-fight]');
    rows.forEach(function (r) {
      var t = document.createElement('button');
      t.type = 'button'; t.className = 'stool'; t.textContent = 'EDIT'; t.setAttribute('aria-label', 'Edit this fight (staff)');
      t.addEventListener('click', function (e) { e.preventDefault(); fightEditor(r.getAttribute('data-fight')); });
      r.appendChild(t);
    });
    // Rankings: up / down / remove / place
    $$('[data-rank-uid]').forEach(function (r) {
      var rank = r.getAttribute('data-rank'), w = r.getAttribute('data-rank-w'), uid = r.getAttribute('data-rank-uid');
      var bar = document.createElement('span'); bar.className = 'stools';
      var add = function (label, title, value) {
        var b = document.createElement('button'); b.type = 'button'; b.className = 'stool'; b.textContent = label; b.title = title;
        b.addEventListener('click', function (e) {
          e.preventDefault(); e.stopPropagation();
          var v = value;
          if (v === 'ask') { v = prompt('Place at which rank? (0 = champion, 1 to 15)'); if (v === null || v === '') return; }
          if (v === 'remove' && !confirm('Take them out of the ' + w + ' rankings?')) return;
          busy(b, true);
          P.post('/api/staff/rank', { weight: w, user_id: uid, rank: v }).then(function (d) {
            busy(b, false); P.toast(d.message, d.ok ? 'ok' : 'bad'); if (d.ok) setTimeout(function () { location.reload(); }, 700);
          });
        });
        bar.appendChild(b);
      };
      if (rank === '') add('+ RANK', 'Place in the rankings', 'ask');
      else {
        var n = +rank;
        if (n > 1) add('▲', 'Move up one', n - 1);
        if (n >= 1 && n < 15) add('▼', 'Move down one', n + 1);
        add('#', 'Place at a rank', 'ask');
        add('✕', 'Remove from this ranking', 'remove');
      }
      r.appendChild(bar);
    });
    // Fighter page bar
    var fb = $('[data-staff-fighter]');
    if (fb) {
      fb.hidden = false;
      fb.innerHTML = '<span class="eyebrow-grey">STAFF</span><span class="muted">Edit fights from the list below. Records, stats, belts, transfers and warnings: ' +
        '/editstats, /belt, /transfer and /warn in Discord.</span>' + (me.levels.mod ? '' : '');
      if (me.levels.mod) staffNotes(fb.getAttribute('data-staff-fighter'), fb);
    }
  });

  // Staff fighter notes (Moderator+ only; the server checks this too)
  function staffNotes(uid, bar) {
    var box = document.createElement('section'); box.className = 'snotes wrap'; box.id = 'staff-notes';
    var hero = bar.closest('section'); (hero || bar).insertAdjacentElement('afterend', box);
    var kinds = {}, chosen = 'general';
    function load() {
      fetch('/api/staff/notes?user_id=' + encodeURIComponent(uid), { credentials: 'same-origin', cache: 'no-store' })
        .then(function (r) { return r.json(); }).then(function (d) { if (d.ok) { kinds = d.kinds; draw(d.notes); } });
    }
    function tagButtons(sel) {
      return Object.keys(kinds).map(function (k) {
        return '<button type="button" class="ntag nt-' + k + (k === sel ? ' on' : '') + '" data-kind="' + k + '">' + esc(kinds[k]) + '</button>';
      }).join('');
    }
    function draw(notes) {
      box.innerHTML = '<div class="snotes-in"><div class="snotes-h"><div><h2 class="d h-s">STAFF NOTES</h2>' +
        '<p class="muted">Only Moderators and above can see this. The fighter can\'t.</p></div><span class="nlock">🔒 MOD+ ONLY</span></div>' +
        '<div class="nadd"><label class="muted" for="nnew">Add a note</label><textarea id="nnew" maxlength="1000" rows="3"></textarea>' +
        '<div class="nrow"><div class="ntags" data-newkinds>' + tagButtons(chosen) + '</div><button type="button" class="btn btn-gold btn-sm" data-nadd>ADD NOTE</button></div></div>' +
        '<div class="nlist">' + (notes.length ? notes.map(function (n) {
          return '<div class="nitem' + (n.pinned ? ' pinned' : '') + '" data-note="' + n.id + '"><div class="nmeta">' + (n.pinned ? '📌 ' : '') +
            '<span class="ntag on nt-' + esc(n.kind) + '">' + esc(n.kind_name) + '</span><b>' + esc(n.author) + '</b> · ' +
            new Date(n.at * 1000).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' }) + (n.edited ? ' · edited' : '') + '</div>' +
            '<div class="ntext">' + esc(n.text) + '</div><div class="nacts"><button type="button" class="btn btn-ghost btn-sm" data-npin>' + (n.pinned ? 'Unpin' : 'Pin') + '</button>' +
            (n.can_edit ? '<button type="button" class="btn btn-ghost btn-sm" data-nedit>Edit</button><button type="button" class="btn btn-ghost btn-sm" data-ndel>Delete</button>' : '') +
            '</div></div>';
        }).join('') : '<p class="muted">No notes on this fighter yet.</p>') + '</div></div>';
      box._notes = notes;
    }
    box.addEventListener('click', function (e) {
      var t = e.target.closest('button'); if (!t) return;
      if (t.hasAttribute('data-kind') && t.closest('[data-newkinds]')) {
        chosen = t.getAttribute('data-kind');
        $$('[data-newkinds] .ntag', box).forEach(function (b) { b.classList.toggle('on', b === t); });
        return;
      }
      if (t.hasAttribute('data-nadd')) {
        var text = $('#nnew', box).value.trim(); if (!text) { P.toast('Write a note first.', 'bad'); return; }
        busy(t, true);
        P.post('/api/staff/notes', { action: 'add', user_id: uid, text: text, kind: chosen }).then(function (d) {
          busy(t, false); P.toast(d.message, d.ok ? 'ok' : 'bad'); if (d.ok) load();
        });
        return;
      }
      var item = t.closest('[data-note]'); if (!item) return;
      var id = item.getAttribute('data-note');
      var note = (box._notes || []).filter(function (n) { return String(n.id) === id; })[0];
      if (t.hasAttribute('data-npin')) { P.post('/api/staff/notes', { action: 'pin', note_id: id }).then(function (d) { P.toast(d.message, d.ok ? 'ok' : 'bad'); if (d.ok) load(); }); return; }
      if (t.hasAttribute('data-ndel')) {
        if (t.getAttribute('data-sure') !== '1') { t.setAttribute('data-sure', '1'); t.textContent = 'Tap again to delete'; return; }
        P.post('/api/staff/notes', { action: 'delete', note_id: id }).then(function (d) { P.toast(d.message, d.ok ? 'ok' : 'bad'); if (d.ok) load(); });
        return;
      }
      if (t.hasAttribute('data-nedit') && note) {
        var editKind = note.kind;
        item.innerHTML = '<textarea class="nedit" maxlength="1000" rows="3" aria-label="Edit note">' + esc(note.text) + '</textarea>' +
          '<div class="nrow"><div class="ntags" data-editkinds>' + tagButtons(editKind) + '</div><div class="btns">' +
          '<button type="button" class="btn btn-gold btn-sm" data-nsave>SAVE</button><button type="button" class="btn btn-ghost btn-sm" data-ncancel>CANCEL</button></div></div>';
        item.addEventListener('click', function (ev) {
          var b = ev.target.closest('button'); if (!b) return; ev.stopPropagation();
          if (b.hasAttribute('data-kind')) { editKind = b.getAttribute('data-kind'); $$('[data-editkinds] .ntag', item).forEach(function (x) { x.classList.toggle('on', x === b); }); return; }
          if (b.hasAttribute('data-ncancel')) { load(); return; }
          if (b.hasAttribute('data-nsave')) {
            busy(b, true);
            P.post('/api/staff/notes', { action: 'edit', note_id: id, text: $('.nedit', item).value, kind: editKind }).then(function (d) {
              busy(b, false); P.toast(d.message, d.ok ? 'ok' : 'bad'); if (d.ok) load();
            });
          }
        });
      }
    });
    load();
  }

  function fightEditor(id) {
    fetch('/api/staff/fight?id=' + id, { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (f) {
      if (!f.ok) { P.toast('Couldn\'t load that fight.', 'bad'); return; }
      var d = document.createElement('dialog'); d.className = 'pfo-dialog';
      var methods = [['KO/TKO', 'KO / TKO'], ['SUB', 'Submission'], ['DEC', 'Decision'], ['DQ', 'DQ'], ['DRAW', 'Draw'], ['NC', 'No contest']];
      d.innerHTML = '<form method="dialog" class="dlg-in"><h2 class="d h-s">FIGHT #' + f.id + '</h2><p class="muted">' + esc(f.winner) + ' def. ' + esc(f.loser) + '</p>' +
        '<div class="dlg-field"><label>Method</label><select name="method">' + methods.map(function (m) { return '<option value="' + m[0] + '"' + (m[0] === f.method ? ' selected' : '') + '>' + m[1] + '</option>'; }).join('') + '</select></div>' +
        '<div class="dlg-field"><label>Round (0 = none)</label><input name="round" type="number" min="0" max="5" value="' + (f.round || 0) + '"></div>' +
        '<div class="dlg-field"><label>Event</label><input name="event" maxlength="80" value="' + esc(f.event) + '"></div>' +
        '<label class="fbox"><input type="checkbox" name="title"' + (f.title_fight ? ' checked' : '') + '> Title fight</label>' +
        '<label class="fbox"><input type="checkbox" name="swap"> Swap the winner and loser</label>' +
        '<div class="btns"><button type="button" class="btn btn-gold" data-save>SAVE</button><button type="button" class="btn btn-ghost" data-del>REMOVE FIGHT</button><button class="btn btn-ghost" value="cancel">CANCEL</button></div>' +
        '<p class="note">Same as /editfight and /removefight. Logged in pfo-bot.</p></form>';
      document.body.appendChild(d); d.showModal();
      d.addEventListener('close', function () { d.remove(); });
      var form = d.querySelector('form');
      d.querySelector('[data-save]').addEventListener('click', function () {
        var body = { fight_id: f.id, method: form.method.value, round: form.round.value, event: form.event.value || 'none', title_fight: form.title.checked, swap: form.swap.checked };
        var b = this; busy(b, true);
        P.post('/api/staff/fight', body).then(function (r) { busy(b, false); P.toast(r.message, r.ok ? 'ok' : 'bad'); if (r.ok) { d.close(); setTimeout(function () { location.reload(); }, 700); } });
      });
      d.querySelector('[data-del]').addEventListener('click', function () {
        if (!confirm('Remove fight #' + f.id + '? This can\'t be undone.')) return;
        var b = this; busy(b, true);
        P.post('/api/staff/fight', { fight_id: f.id, action: 'remove' }).then(function (r) { busy(b, false); P.toast(r.message, r.ok ? 'ok' : 'bad'); if (r.ok) { d.close(); setTimeout(function () { location.reload(); }, 700); } });
      });
    });
  }

  // ============ Add to Home Screen ============
  if ('serviceWorker' in navigator && location.protocol === 'https:') {
    addEventListener('load', function () { navigator.serviceWorker.register('/sw.js').catch(function () {}); });
  }
  var deferred = null;
  addEventListener('beforeinstallprompt', function (e) {
    e.preventDefault(); deferred = e;
    var b = $('#installbtn'); if (b) b.hidden = false;
  });
  var ib = $('#installbtn');
  if (ib) ib.addEventListener('click', function () { if (deferred) { deferred.prompt(); deferred = null; ib.hidden = true; } });
})();
"""


CARDS_JS = r"""
(function () {
  var P = window.PFO = window.PFO || { me: null, waiting: [] };
  function $(q, el) { return (el || document).querySelector(q); }
  function $$(q, el) { return Array.prototype.slice.call((el || document).querySelectorAll(q)); }
  function esc(t) { var d = document.createElement('div'); d.textContent = t == null ? '' : String(t); return d.innerHTML; }
  function busy(btn, on) { if (!btn) return; btn.disabled = !!on; btn.classList.toggle('is-busy', !!on); }
  function post(url, body, btn, reload) {
    busy(btn, true);
    return P.post(url, body).then(function (d) {
      busy(btn, false);
      if (!d.ok) { P.toast(d.message, 'bad'); return d; }
      P.toast(d.message, 'ok');
      if (reload) setTimeout(function () { location.reload(); }, 700);
      return d;
    });
  }

  // ---- fighter page tabs ----
  $$('[data-ftabs]').forEach(function (nav) {
    var keys = $$('[data-ftab]', nav).map(function (b) { return b.getAttribute('data-ftab'); });
    function show(k) {
      $$('[data-fpanel]').forEach(function (p) { p.hidden = p.getAttribute('data-fpanel') !== k; });
      $$('[data-ftab]', nav).forEach(function (b) {
        var on = b.getAttribute('data-ftab') === k; b.classList.toggle('on', on); b.setAttribute('aria-selected', on ? 'true' : 'false');
      });
    }
    nav.addEventListener('click', function (e) {
      var b = e.target.closest('[data-ftab]'); if (!b) return;
      var k = b.getAttribute('data-ftab'); show(k);
      try { history.replaceState(null, '', '#' + k); } catch (err) {}
    });
    var h = (location.hash || '').slice(1);
    show(keys.indexOf(h) >= 0 ? h : 'overview');
    nav.hidden = false;
  });

  // ---- /cards filter ----
  $$('[data-cardfilter]').forEach(function (bar) {
    bar.addEventListener('click', function (e) {
      var b = e.target.closest('[data-ct]'); if (!b) return;
      var t = b.getAttribute('data-ct');
      $$('[data-ct]', bar).forEach(function (x) { x.classList.toggle('on', x === b); });
      $$('.cardgrid [data-tier]').forEach(function (c) { c.hidden = !!t && c.getAttribute('data-tier') !== t; });
    });
  });

  // ---- my cards ----
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-packdecide]');
    if (b) { post('/api/cards/pack', { pack_id: b.getAttribute('data-packdecide'), decision: b.getAttribute('data-d') }, b, true); return; }
    b = e.target.closest('[data-sellspares]');
    if (b) {
      if (b.getAttribute('data-sure') !== '1') { b.setAttribute('data-sure', '1'); b.textContent = 'TAP AGAIN TO SELL'; return; }
      post('/api/cards/sell', {}, b, true); return;
    }
    b = e.target.closest('[data-trade]');
    if (b) { post('/api/cards/trade/respond', { trade_id: b.getAttribute('data-trade'), action: b.getAttribute('data-a') }, b, true); return; }
    b = e.target.closest('[data-usetheme]');
    if (b) { post('/api/themes/use', { theme: b.getAttribute('data-usetheme') }, b, true); return; }
    b = e.target.closest('[data-upgrade]');
    if (b) {
      if (b.getAttribute('data-sure') !== '1') { b.setAttribute('data-sure', '1'); b.textContent = 'TAP AGAIN · ' + (+b.getAttribute('data-price')).toLocaleString() + ' COINS'; return; }
      post('/api/cards/upgrade', { card_id: b.getAttribute('data-upgrade') }, b, true);
    }
  });

  // ---- daily spin ----
  var wheel = $('[data-spinwheel]');
  if (wheel) {
    var prizes = []; try { prizes = JSON.parse(wheel.getAttribute('data-spinwheel')); } catch (err) {}
    var cx = wheel.getContext('2d'), N = prizes.length, SEG = 2 * Math.PI / Math.max(N, 1), rot = 0;
    var draw = function () {
      var r = 270; cx.clearRect(0, 0, 560, 560); cx.save(); cx.translate(280, 280); cx.rotate(rot);
      prizes.forEach(function (p, i) {
        cx.beginPath(); cx.moveTo(0, 0); cx.arc(0, 0, r, i * SEG, (i + 1) * SEG); cx.closePath();
        cx.fillStyle = p[1]; cx.fill(); cx.strokeStyle = '#08080a'; cx.lineWidth = 3; cx.stroke();
        cx.save(); cx.rotate(i * SEG + SEG / 2); cx.textAlign = 'right'; cx.fillStyle = '#f4f4f5';
        cx.font = '600 22px Inter, system-ui, sans-serif'; cx.fillText(p[0], r - 18, 8); cx.restore();
      });
      cx.beginPath(); cx.arc(0, 0, r, 0, 2 * Math.PI); cx.strokeStyle = '#c9a24a'; cx.lineWidth = 9; cx.stroke();
      cx.rotate(-rot); cx.beginPath(); cx.arc(0, 0, 44, 0, 2 * Math.PI); cx.fillStyle = '#08080a'; cx.fill();
      cx.strokeStyle = '#c9a24a'; cx.lineWidth = 4; cx.stroke(); cx.fillStyle = '#c9a24a'; cx.textAlign = 'center';
      cx.font = '800 30px Inter, system-ui, sans-serif'; cx.fillText('PFO', 0, 11); cx.restore();
    };
    draw();
    var spinBtn = $('[data-spin]');
    if (spinBtn) spinBtn.addEventListener('click', function () {
      if (spinBtn.disabled) return;
      spinBtn.disabled = true;
      P.post('/api/spin', {}).then(function (d) {
        if (!d.ok) { P.toast(d.message, 'bad'); spinBtn.disabled = false; return; }
        var target = -Math.PI / 2 - (d.index * SEG + SEG / 2) + (Math.random() - 0.5) * SEG * 0.6, end = target;
        while (end < rot + 2 * Math.PI * 5) end += 2 * Math.PI;
        var start = rot, t0 = performance.now(), quick = window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;
        var dur = quick ? 1 : 3400;
        (function step(now) {
          var k = Math.min(1, (now - t0) / dur), ease = 1 - Math.pow(1 - k, 4);
          rot = start + (end - start) * ease; draw();
          if (k < 1) { requestAnimationFrame(step); return; }
          rot = rot % (2 * Math.PI);
          P.toast(d.message, 'ok');
          var st = $('[data-spinstate]'); if (st) st.textContent = d.message;
          if (d.again) { spinBtn.disabled = false; spinBtn.textContent = 'SPIN AGAIN'; }
          else { spinBtn.textContent = 'COME BACK TOMORROW'; }
          if (d.pack_id) setTimeout(function () { location.href = '/me/cards?pack=' + d.pack_id; }, 1600);
        })(t0);
      }).catch(function () { spinBtn.disabled = false; P.toast('Something went wrong. Try again.', 'bad'); });
    });
  }

  var form = $('[data-tradeform]');
  if (form) {
    var who = null, timer = null;
    $('#trwho').addEventListener('input', function () {
      var q = this.value.trim(); clearTimeout(timer); who = null;
      if (q.length < 2) { $('#trwhores').innerHTML = ''; return; }
      timer = setTimeout(function () {
        fetch('/api/members?q=' + encodeURIComponent(q), { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
          $('#trwhores').innerHTML = (d.results || []).map(function (m) { return '<button type="button" data-trwho="' + m.id + '">' + esc(m.name) + '</button>'; }).join('') || '<span class="muted">Nobody found.</span>';
        });
      }, 250);
    });
    $('#trwhores').addEventListener('click', function (e) {
      var b = e.target.closest('[data-trwho]'); if (!b) return;
      who = b.getAttribute('data-trwho'); $('#trwho').value = b.textContent; $('#trwhores').innerHTML = '';
      $('#trtheirs').innerHTML = '<p class="muted">Loading…</p>';
      fetch('/api/cards/of?user=' + who, { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
        $('#trtheirs').innerHTML = (d.cards || []).map(function (c) {
          return '<label class="tr-pick"><input type="checkbox" name="want" value="' + c.id + '"> ' + esc(c.label) + '</label>';
        }).join('') || '<p class="muted">They have no cards free to trade.</p>';
      });
    });
    $('#trsend').addEventListener('click', function () {
      if (!who) { P.toast('Pick who you are trading with.', 'warn'); return; }
      var give = $$('input[name=give]:checked', form).map(function (i) { return i.value; });
      var want = $$('input[name=want]:checked', form).map(function (i) { return i.value; });
      if (give.length > 3 || want.length > 3) { P.toast('Up to 3 cards a side.', 'warn'); return; }
      post('/api/cards/trade', { to: who, give: give, want: want, give_coins: $('#trgivec').value, want_coins: $('#trwantc').value }, this, true);
    });
  }

  // ---- replays: loop the video ----
  var frames = $$('[data-replay]').filter(function (f) { return f.getAttribute('data-replay'); });
  if (frames.length) {
    var s = document.createElement('script');
    s.src = 'https://player.twitch.tv/js/embed/v1.js';
    s.onload = function () {
      if (!window.Twitch || !window.Twitch.Player) return;
      frames.forEach(function (f, i) {
        var id = 'replay-' + i; var box = document.createElement('div'); box.id = id; box.className = 'replay-player';
        f.innerHTML = ''; f.appendChild(box);
        var player = new window.Twitch.Player(id, { video: 'v' + f.getAttribute('data-replay'), parent: [f.getAttribute('data-host'), location.hostname],
                                                  autoplay: true, muted: true, width: '100%', height: '100%' });
        player.addEventListener(window.Twitch.Player.ENDED, function () { try { player.seek(0); player.play(); } catch (err) {} });
      });
    };
    document.head.appendChild(s);
  }
})();
"""

CARDS_CSS = r"""
/* fighter tabs */
.ftabs[hidden],[data-fpanel][hidden],.cardtile[hidden]{display:none!important}
.ftabs{display:flex;gap:6px;flex-wrap:wrap;margin:28px 0 4px;border-bottom:1px solid var(--line)}
.ftabs button{background:none;border:0;border-bottom:2px solid transparent;color:var(--muted);font:600 12px/1 Inter,system-ui,sans-serif;letter-spacing:.16em;padding:12px 14px;cursor:pointer}
.ftabs button.on{color:var(--text);border-bottom-color:var(--gold)}
.ftabs button:focus-visible{outline:2px solid var(--gold);outline-offset:2px}
/* fights like */
.like{display:flex;gap:20px;align-items:center;flex-wrap:wrap}
.like-ring{--p:50;width:92px;height:92px;border-radius:50%;display:grid;place-items:center;background:conic-gradient(var(--gold) calc(var(--p)*1%),#26262d 0);position:relative;flex:none}
.like-ring::after{content:"";position:absolute;inset:7px;border-radius:50%;background:var(--bg,#08080A)}
.like-ring span{position:relative;z-index:1;font-size:26px}
.like-t{display:grid;gap:4px;min-width:0}
.like-name{font-size:clamp(28px,5vw,40px);line-height:1}
.lk-legend{display:flex;gap:16px;font-size:12px;color:var(--muted);margin:18px 0 10px}
.lk-dot{display:inline-block;width:9px;height:9px;border-radius:2px;background:var(--gold);margin-right:6px}
.lk-dot-u{background:#c9c6be}
.lk-bars{display:grid;gap:9px;max-width:620px}
.lk-bar{display:grid;grid-template-columns:62px 1fr 1fr;gap:10px;align-items:center;font-size:12px}
.lk-k{color:var(--muted);letter-spacing:.12em;font-weight:600}
.lk-t{height:8px;border-radius:4px;background:#1f1f25;overflow:hidden;position:relative}
.lk-t i{position:absolute;inset:0 auto 0 0;border-radius:4px;background:var(--gold)}
.lk-u i{background:#c9c6be}
/* cards */
.cardimg{display:block;width:100%;height:auto;aspect-ratio:5/7;border-radius:14px;background:#111}
.cardgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:18px;margin-top:18px}
.cardtile{position:relative;display:block;transition:transform .2s}
.cardtile:hover{transform:translateY(-4px)}
.cardcount,.cardheld{position:absolute;top:8px;right:8px;background:rgba(0,0,0,.75);color:#fff;font:700 12px/1 Inter,system-ui,sans-serif;padding:5px 8px;border-radius:6px}
.cardheld{top:auto;bottom:8px;left:8px;right:auto;color:var(--gold)}
.cardfilter{display:flex;gap:6px;flex-wrap:wrap}
.cardfilter button{background:none;border:1px solid var(--line);color:var(--muted);border-radius:999px;padding:7px 12px;font:600 11px/1 Inter,system-ui,sans-serif;letter-spacing:.12em;cursor:pointer}
.cardfilter button.on{border-color:var(--gold);color:var(--text)}
.fcard-in{display:grid;grid-template-columns:minmax(0,320px) 1fr;gap:28px;align-items:center}
.fcard-t{display:grid;gap:10px;min-width:0}
.packrow{display:grid;grid-template-columns:repeat(3,minmax(0,240px));gap:18px;margin:18px 0}
.packcard{display:grid;gap:8px;text-align:center}
.trade{border:1px solid var(--line);border-radius:12px;padding:16px;display:grid;gap:12px;margin-top:12px}
.trade-sides{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.trade-sides>div{display:flex;flex-wrap:wrap;gap:6px;align-content:flex-start}
.trade-sides .num-l{width:100%}
.tr-card{border:1px solid var(--line);border-radius:6px;padding:5px 9px;font-size:13px}
.tr-card.tier-champion,.tr-card.tier-double,.tr-card.tier-goat,.tr-card.tier-former{border-color:var(--gold)}
.tradeform{display:grid;gap:10px;max-width:760px}
.tr-in{background:#0A0A0D;border:1px solid var(--line2);border-radius:10px;color:var(--text);padding:10px 12px;font:14px Inter,sans-serif;width:100%;box-sizing:border-box}
.tr-cols{display:grid;grid-template-columns:1fr 1fr;gap:18px}
.tr-list{display:grid;gap:4px;max-height:260px;overflow:auto;border:1px solid var(--line);border-radius:10px;padding:8px;margin-bottom:8px}
.tr-pick{display:flex;gap:8px;align-items:center;font-size:13px;padding:4px}
.pickres{display:flex;gap:6px;flex-wrap:wrap}
.pickres button{background:var(--panel,#121216);border:1px solid var(--line);color:inherit;border-radius:6px;padding:6px 10px;cursor:pointer}
/* replay */
.replay-grid{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(0,1fr);gap:20px;align-items:start}
.replay-solo{grid-template-columns:1fr}
.replay-res{display:grid;gap:10px;min-width:0}
.replay-res .btn{justify-self:start}
.replay-player,.replay-player iframe{width:100%;height:100%}
@media (max-width:760px){
  .replay-grid,.fcard-in,.tr-cols,.trade-sides{grid-template-columns:1fr}
  .packrow{grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
  .cardgrid{grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
  .fcard-in{max-width:340px}
}
"""

LIVE_TAPE_JS = r"""
(function () {
  var tapes = Array.prototype.slice.call(document.querySelectorAll('[data-lvtape]'));
  if (!tapes.length) return;
  var key = 'pfo-live-tapes:' + location.pathname, open = [];
  try { open = JSON.parse(sessionStorage.getItem(key) || '[]'); } catch (e) { open = []; }
  tapes.forEach(function (t, i) {
    if (open.indexOf(i) !== -1) t.open = true;
    t.addEventListener('toggle', function () {
      var now = tapes.map(function (x, j) { return x.open ? j : -1; }).filter(function (j) { return j !== -1; });
      try { sessionStorage.setItem(key, JSON.stringify(now)); } catch (e) {}
    });
  });
})();
"""

COMMENTARY_JS = r"""
(function () {
  var card = document.querySelector('.ccard');
  if (!card) return;
  var P = window.PFO = window.PFO || { me: null, waiting: [] };
  function toggle(b, open) {
    var panel = b.querySelector('.cpanel'), head = b.querySelector('.cbout-h');
    if (open === undefined) open = panel.hidden;
    panel.hidden = !open; b.classList.toggle('open', open); head.setAttribute('aria-expanded', open ? 'true' : 'false');
  }
  card.addEventListener('click', function (e) {
    var h = e.target.closest('.cbout-h'); if (h) { toggle(h.parentElement); return; }
    var t = e.target.closest('[data-ctitle]');
    if (t) {
      t.disabled = true;
      P.post('/api/commentary/title', { card_id: t.getAttribute('data-card'), pair: t.getAttribute('data-ctitle'), on: t.getAttribute('data-on') === '1' }).then(function (d) {
        P.toast(d.message, d.ok ? 'ok' : 'bad');
        if (d.ok) setTimeout(function () { location.reload(); }, 500); else t.disabled = false;
      });
    }
  });
  var all = document.querySelector('[data-copen]');
  if (all) all.addEventListener('click', function () {
    var boxes = Array.prototype.slice.call(card.querySelectorAll('.cbout'));
    var open = boxes.some(function (b) { return b.querySelector('.cpanel').hidden; });
    boxes.forEach(function (b) { toggle(b, open); });
    all.textContent = open ? 'CLOSE ALL' : 'OPEN ALL';
  });
  // Open the fight up next straight away
  var next = document.getElementById('up-next');
  if (next) toggle(next, true);
  if (location.hash === '#up-next' && next) next.scrollIntoView({ block: 'center' });
  // Shared notes save by themselves
  Array.prototype.slice.call(card.querySelectorAll('[data-cnote]')).forEach(function (t) {
    var timer = null, status = t.parentElement.querySelector('[data-cnote-status]'), last = t.value;
    function save() {
      if (t.value === last) return;
      var value = t.value;
      if (status) status.textContent = 'Saving…';
      P.post('/api/commentary/note', { card_id: t.getAttribute('data-card'), pair: t.getAttribute('data-cnote'), text: value }).then(function (d) {
        if (d.ok) { last = value; if (status) status.textContent = 'Saved'; }
        else if (status) { status.textContent = d.message || 'Couldn\'t save. Check your connection.'; }
      }).catch(function () { if (status) status.textContent = 'Couldn\'t save. Check your connection.'; });
    }
    t.addEventListener('input', function () { clearTimeout(timer); if (status) status.textContent = 'Typing…'; timer = setTimeout(save, 1200); });
    t.addEventListener('blur', save);
  });
})();
"""
CARDBUILDER_CSS = r"""
/* ---------- card builder (Moderator+) ---------- */
.cb-wrap{padding-top:36px;padding-bottom:100px}
.cb-idx{display:grid;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));gap:14px}
.cb-row{display:flex;align-items:center;gap:12px;justify-content:space-between;padding:12px 0;border-top:1px solid var(--line)}
.cb-row:first-of-type{border-top:0}
.cb-btns{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}.cb-copy{padding:20px}.cb-copy textarea{width:100%;margin:12px 0;font:14px/1.5 monospace}
.cb-row:has(.cb-btns){flex-wrap:wrap}.cb-row .cb-btns{width:100%;justify-content:flex-start}
.cb-row b,.cb-row .muted{display:block}.cb-row .muted{font-size:13px}
.cb-bar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:18px}
.cb-bar .ninput{flex:1 1 260px;font-size:17px;font-weight:700;min-height:44px}
.cb-status{font-size:13px;color:var(--muted);min-width:112px}
.cb-status.bad{color:#FF8A8D}
.cb-grid{display:grid;grid-template-columns:minmax(270px,340px) minmax(0,1fr);gap:22px;align-items:start}
.cb-side{position:sticky;top:84px;max-height:calc(100vh - 100px);overflow:auto;scrollbar-width:thin;scrollbar-color:#3A3A42 transparent;border:1px solid var(--line2);border-radius:16px;background:var(--panel);padding:16px}
.cb-live{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--muted);margin:0 0 12px}
.cb-live i{width:8px;height:8px;border-radius:50%;background:#3DD68C}.cb-live.off i{background:var(--dim)}
.cb-h{display:flex;justify-content:space-between;align-items:center;margin:18px 0 8px;font-size:12px;font-weight:800;letter-spacing:.14em;color:var(--gold)}
.cb-side .ninput{width:100%;min-height:42px}
.cb-list{display:flex;flex-direction:column;gap:6px;min-height:44px;border-radius:12px}
.cb-f{display:flex;align-items:center;gap:10px;width:100%;text-align:left;border:1px solid var(--line2);border-radius:12px;background:var(--panel2);color:var(--text);padding:7px 10px;min-height:48px;font:14px Inter,sans-serif;cursor:grab;user-select:none;-webkit-user-select:none}
.cb-f:hover{border-color:#3A3A42}
.cb-f.sel{border-color:var(--gold);box-shadow:0 0 0 1px var(--gold)}
.cb-f.done{opacity:.62;cursor:pointer}
.cb-f img,.cb-av{width:32px;height:32px;border-radius:50%;flex:none;object-fit:cover;background:#1C1C21;display:grid;place-items:center;font-size:12px;font-weight:700;color:var(--muted);pointer-events:none}
.cb-n{min-width:0;flex:1}.cb-n b,.cb-n span{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.cb-n b{font-weight:600}.cb-n span{font-size:12px;color:var(--muted)}
.cb-n .cb-flag{color:#FFB454}.cb-n .cb-why{white-space:normal;color:#B9B9C2}
.cb-grip{flex:none;color:var(--dim);font-size:18px;line-height:1;padding:8px 4px;margin:-6px -4px;touch-action:none;cursor:grab}
.cb-tick{flex:none;color:#3DD68C}
.cb-sizes{display:flex;flex-wrap:wrap;gap:10px 22px;padding:14px 16px;border:1px solid var(--line2);border-radius:16px;background:var(--panel);margin-bottom:18px}
.cb-size{display:flex;align-items:center;gap:8px;font-size:14px}
.cb-size output{min-width:22px;text-align:center;font-weight:700;font-variant-numeric:tabular-nums}
.cb-ib{width:40px;height:40px;flex:none;display:grid;place-items:center;border:1px solid var(--line2);border-radius:10px;background:none;color:var(--text);font-size:16px;cursor:pointer}
.cb-ib:hover{border-color:var(--gold)}.cb-ib:disabled{opacity:.35;cursor:default}
.cb-sec{margin:0 0 26px}
.cb-sec h2{margin:0 0 10px;font-size:22px}
.cb-sec h2 span{color:var(--muted);font-size:15px;margin-left:8px}
.cb-fight{border:1px solid var(--line2);border-radius:16px;background:var(--panel);padding:10px 12px;margin-bottom:10px}
.cb-fight.over{border-color:var(--gold)}
.cb-top{display:flex;align-items:center;gap:8px;margin-bottom:8px;font-size:12px;font-weight:700;letter-spacing:.1em;color:var(--muted)}
.cb-top .cb-lbl{flex:1}
.cb-fight.main .cb-lbl{color:var(--gold)}
.cb-vs{display:grid;grid-template-columns:minmax(0,1fr) auto minmax(0,1fr);gap:8px;align-items:center}
.cb-vs>em{font:700 13px Inter,sans-serif;color:var(--dim)}
.cb-slot{border-radius:12px;min-height:50px;display:flex}
.cb-empty{width:100%;border:1px dashed #3A3A42;border-radius:12px;background:none;color:var(--muted);font:13px Inter,sans-serif;min-height:50px;cursor:pointer}
.cb-slot.over .cb-empty,.cb-slot.over .cb-f,.cb-list.over{border-color:var(--gold);background:rgba(201,162,74,.12)}
.cb-picking .cb-empty{border-color:var(--gold);color:var(--text)}
.cb-foot{display:flex;flex-wrap:wrap;align-items:center;gap:8px 14px;margin-top:8px;font-size:13px;color:var(--muted)}
.cb-foot select{background:#111115;color:var(--text);border:1px solid var(--line2);border-radius:8px;padding:6px 8px;min-height:36px;font:13px Inter,sans-serif;max-width:100%}
.cb-warn{color:#FFB454}
.cb-ghost{position:fixed;z-index:999;pointer-events:none;width:240px;margin:0;box-shadow:0 18px 40px rgba(0,0,0,.6);border-color:var(--gold);opacity:.96}
.cb-dragging{cursor:grabbing;user-select:none;-webkit-user-select:none}
.cb-wrap :focus-visible{outline:2px solid var(--gold);outline-offset:2px}
#cardbuilder button,#cardbuilder select{touch-action:manipulation;-webkit-touch-callout:none;-webkit-tap-highlight-color:transparent}
#cardbuilder .cb-grip{touch-action:none}
.cb-slot.target .cb-empty,.cb-slot.target .cb-f{border-color:var(--gold);box-shadow:0 0 0 1px var(--gold);color:var(--text)}
.cb-sheeth,.cb-dock,.cb-shade,.cb-mob{display:none}
#cb-off:not(:empty){margin-bottom:12px}
.cb-tabs{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin-bottom:12px}
.cb-tabs button{min-height:44px;border:1px solid var(--line2);border-radius:10px;background:none;color:var(--muted);font:700 12px Inter,sans-serif;letter-spacing:.05em;cursor:pointer}
.cb-tabs button[aria-pressed=true]{border-color:var(--gold);color:var(--gold2)}
.cb-best{display:flex;gap:8px;align-items:center;margin-bottom:6px}.cb-best .cb-f{flex:1;min-width:0}.cb-best .cb-grip{display:none}.cb-best .btn{flex:none;padding:12px 12px}
.cb-place{display:flex;gap:8px;align-items:center}.cb-place>b{flex:none;width:32px;color:var(--gold2);font:700 17px var(--d)}.cb-place .cb-f{flex:1;min-width:0}
.cb-say{margin:-4px 0 8px;font-size:13px;color:var(--muted)}.cb-div{margin-top:12px}
@media (pointer:coarse){.cb-grip{padding:14px 12px;margin:-12px -10px}.cb-wrap .ninput,.cb-foot select{font-size:16px!important}}
@media (max-width:900px){
  .cb-wrap{padding-top:20px;padding-bottom:calc(120px + env(safe-area-inset-bottom,0px))}
  .cb-grid{grid-template-columns:minmax(0,1fr)}
  .cb-pc,.cb-grip,.cb-bar [data-publish]{display:none}
  .cb-mob{display:inline}
  .cb-bar .ninput{flex:1 1 100%;order:-1}
  .cb-status{flex:1 1 100%;order:5;min-height:20px}
  .cb-wrap .ninput,.cb-foot select{font-size:16px!important}
  .cb-foot select{flex:1 1 100%;min-height:44px}
  .cb-ib{width:44px;height:44px}
  .cb-sizes{flex-direction:column}
  .cb-size span{flex:1}
  .cb-side{position:fixed;inset:auto 0 0 0;z-index:60;height:86vh;height:86dvh;max-height:none;border-radius:20px 20px 0 0;border-bottom:0;padding:0 16px calc(24px + env(safe-area-inset-bottom,0px));
    visibility:hidden;transform:translateY(100%);transition:transform .22s ease,visibility 0s .22s;overscroll-behavior:contain;-webkit-overflow-scrolling:touch}
  .cb-side.open{visibility:visible;transform:none;transition:transform .22s ease}
  .cb-sheeth{display:flex;align-items:center;justify-content:space-between;gap:12px;position:sticky;top:0;z-index:2;background:var(--panel);padding:12px 0;margin-bottom:4px;font-size:16px}
  .cb-shade{display:block;position:fixed;inset:0;z-index:55;background:rgba(0,0,0,.65)}
  .cb-shade[hidden]{display:none}
  .cb-lock{overflow:hidden}
  .cb-dock{display:flex;gap:10px;position:fixed;left:0;right:0;bottom:0;z-index:40;padding:10px 16px calc(10px + env(safe-area-inset-bottom,0px));background:rgba(8,8,10,.96);border-top:1px solid var(--line2)}
  .cb-dock .btn{flex:1;justify-content:center;text-align:center;padding:12px 10px;font-size:12px;letter-spacing:.06em}
  body:has(#cardbuilder .cb-dock) .pfo-toast{bottom:calc(84px + env(safe-area-inset-bottom,0px))}
}
@media (max-width:560px){
  .cb-vs{grid-template-columns:minmax(0,1fr);gap:4px}.cb-vs>em{justify-self:center}
}
"""


CARDBUILDER_JS = r"""
(function () {
  // ---- card builder (/cardbuilder, Moderator+) ----
  var root = document.getElementById('cardbuilder');
  if (!root) return;
  var P = window.PFO, esc = P.esc, API = '/api/cardbuilder';
  var NAMES = ['Main Card', 'Prelims', 'Early Prelims'];
  var S = null;          // the card, as shown
  var picked = null;     // fighter chosen by tapping (id)
  var target = null;     // slot chosen by tapping ([fight, side]): the next fighter tapped goes there
  var later = false;     // something changed during a drag: draw when it ends
  var phone = window.matchMedia('(max-width:900px)');
  var undo = [], dirty = 0, sending = null, timer = null, drag = null, extra = [], filter = '', failed = false, gone = false;
  var tab = 'f', ranks = null, ranksAt = 0, division = '';     // the side panel: fighters, rankings or titles
  var best = {}, asked = '';                                   // best opponents, by fighter

  function get(q) {
    return fetch(API + q, { credentials: 'same-origin' }).then(function (r) { return r.json(); })
      .catch(function () { return { ok: false, offline: true, message: 'No connection. Trying again…' }; });
  }
  function draftId() { return Number(new URLSearchParams(location.search).get('draft')) || 0; }
  function go(id) { history.pushState(null, '', '/cardbuilder' + (id ? '?draft=' + id : '')); start(); }
  function el(id) { return document.getElementById(id); }

  // ---------- first screen ----------
  function start() {
    sheet(false); S = null; picked = null; target = null; undo = []; dirty = 0; extra = []; best = {}; asked = ''; filter = ''; failed = false; gone = false;
    clearTimeout(timer);
    if (draftId()) load(); else index();
  }
  function index() {
    get('').then(function (d) {
      if (draftId()) return;
      if (!d.ok) { root.innerHTML = '<p class="cb-warn">' + esc(d.message) + '</p>'; return; }
      function plural(n) { return n + ' fight' + (n === 1 ? '' : 's'); }
      function row(title, sub, btn) { return '<div class="cb-row"><div><b>' + esc(title) + '</b><span class="muted">' + esc(sub) + '</span></div>' + btn + '</div>'; }
      function box(title, rows, none) { return '<div class="pbox"><h2 class="pbox-h">' + title + '</h2><div>' + (rows.join('') || '<p class="muted">' + none + '</p>') + '</div></div>'; }
      root.innerHTML = '<div class="cb-idx">' +
        box('BUILD FROM SIGN-UPS', d.signups.map(function (s) {
          return row(s.title, s.count + ' signed up · ' + (s.open ? 'open' : 'closed'),
            '<button type="button" class="btn btn-gold btn-sm" data-open="' + s.type + '">' + (s.draft ? 'CARRY ON' : 'BUILD CARD') + '</button>');
        }).concat([row('Blank card', 'No sign-up list', '<button type="button" class="btn btn-ghost btn-sm" data-open="">START</button>')]), '') +
        box('UNFINISHED CARDS', d.drafts.map(function (s) {
          return row(s.event, plural(s.fights) + ' · started by ' + s.by + (s.editing ? ' · changing a saved card' : ''),
            '<button type="button" class="btn btn-ghost btn-sm" data-draft="' + s.id + '">OPEN</button>');
        }), 'None. Cards started here or with /createfights show up here for 3 days.') +
        box('SAVED CARDS', d.saved.map(function (s) {
          var where = { no: '🔒 Private until the DMs go out', shown: 'On the website', dms: 'On the website (DMs sent)', bets: 'On the website (betting opened)', vote: 'On the website (vote opened)' }[s.public];
          texts[s.id] = s.text;
          return row(s.event, plural(s.fights) + ' · saved ' + s.at + (where ? ' · ' + where : ''), '<div class="cb-btns">' +
            '<button type="button" class="btn btn-ghost btn-sm" data-copy="' + s.id + '">COPY TEXT</button>' +
            (s.public === 'no' ? '<button type="button" class="btn btn-ghost btn-sm" data-show="' + s.id + '">SHOW NOW</button>' : s.public === 'shown' ? '<button type="button" class="btn btn-ghost btn-sm" data-hide="' + s.id + '">HIDE</button>' : '') +
            '<button type="button" class="btn btn-ghost btn-sm" data-edit="' + s.id + '">EDIT</button></div>');
        }), 'No saved cards yet.') + '</div>';
    });
  }
  // ---------- copy the card as text, Main Event first ----------
  var texts = {};
  function copy(text) {
    if (!text) return P.toast('No finished fights to copy yet.', 'bad');
    function byHand() {
      var d = document.createElement('dialog'); d.className = 'pfo-dialog cb-copy';
      d.innerHTML = '<b>Copy this text</b><textarea class="ninput" readonly rows="12" aria-label="Card as text"></textarea><button type="button" class="btn btn-ghost btn-sm">CLOSE</button>';
      d.querySelector('textarea').value = text;
      d.querySelector('button').onclick = function () { d.close(); };
      d.addEventListener('close', function () { d.remove(); });
      document.body.appendChild(d); d.showModal(); d.querySelector('textarea').select();
    }
    if (!navigator.clipboard) return byHand();
    navigator.clipboard.writeText(text).then(function () { P.toast('Card copied, Main Event first.', 'ok'); }, byHand);
  }
  function act(body, btn) {
    if (btn) btn.disabled = true;
    P.post(API, body).then(function (d) {
      if (btn) btn.disabled = false;
      P.toast(d.message, d.ok ? 'ok' : 'bad');
      if (d.ok) go(d.draft);
    });
  }

  // ---------- loading and live updates ----------
  function take(d) {
    var keep = S ? S.fighters : {};
    S = d;
    Object.keys(keep).forEach(function (id) { if (!S.fighters[id]) S.fighters[id] = keep[id]; });
  }
  function load() {
    var id = draftId();
    get('?draft=' + id).then(function (d) {
      if (id !== draftId()) return;
      if (!d.ok) { root.innerHTML = '<p>' + esc(d.message) + '</p><button type="button" class="btn btn-ghost" data-home>ALL CARDS</button>'; return; }
      take(d); shell(); draw(); tick();
    });
  }
  function tick() { clearTimeout(timer); timer = setTimeout(poll, 4000); }
  function poll() {
    if (!S || gone) return;
    if (document.hidden || dirty || sending || drag) return tick();
    var id = S.id, rev = S.rev;
    get('?draft=' + id + '&key=' + encodeURIComponent(S.key)).then(function (d) {
      if (!S || S.id !== id) return;
      if (!d.ok) {
        status(d.message, true);
        if (d.offline) return tick();
        gone = true; P.toast(d.message, 'bad'); return;
      }
      if (!failed) status('Live · all saved');
      // Skip it if something was changed here while waiting: that save brings its own answer.
      if (!d.same && !dirty && !sending && !drag && S.rev === rev) {
        var before = S.signed, other = d.rev !== rev;
        take(d);
        var joined = S.signed.filter(function (f) { return before.indexOf(f) < 0; });
        if (other) { undo = []; P.toast('Card updated by someone else', 'ok'); }
        else if (joined.length) P.toast(joined.map(function (f) { return S.fighters[f].name; }).join(', ') + ' signed up', 'ok');
        draw();
      }
      tick();
    });
  }
  function status(text, bad) { var s = el('cb-status'); if (s) { s.textContent = text; s.className = 'cb-status' + (bad ? ' bad' : ''); } }

  // ---------- saving (by itself, half a second after a change) ----------
  var wait = null;
  function snapshot() { return JSON.stringify([S.bouts, S.sizes]); }
  function change(fn) {
    if (gone) return;
    var before = snapshot();
    if (fn() === false) return;
    if (snapshot() !== before) { undo.push(before); if (undo.length > 50) undo.shift(); }
    touched(); draw();
  }
  function touched() { dirty++; status('Saving…'); clearTimeout(wait); wait = setTimeout(save, 500); }
  function save() {
    clearTimeout(wait);
    if (sending) return sending.then(function (ok) { return ok && dirty ? save() : ok; });
    if (!dirty || !S) return Promise.resolve(!failed);
    var n = dirty, id = S.id;
    sending = P.post(API, { action: 'save', draft: id, rev: S.rev, event: S.event, bouts: S.bouts, sizes: S.sizes }).then(function (d) {
      sending = null;
      if (!S || S.id !== id) return false;
      if (d.ok) {
        failed = false;
        if (dirty === n) { dirty = 0; take(d); status('Live · all saved'); draw(); }
        else { dirty -= n; S.rev = d.rev; S.key = d.key; clearTimeout(wait); wait = setTimeout(save, 300); }
        return true;
      }
      P.toast(d.message, 'bad'); failed = true;
      if (/newest version|already been saved/.test(d.message)) { dirty = 0; undo = []; failed = false; load(); }
      else { status('Not saved: ' + d.message, true); if (/connection|Slow down/.test(d.message)) wait = setTimeout(save, 5000); }
      return false;
    });
    return sending;
  }
  window.addEventListener('beforeunload', function (e) { if (S && (dirty || sending)) { e.preventDefault(); e.returnValue = ''; } });

  // ---------- changing the card ----------
  function where(id) {
    for (var i = 0; i < S.bouts.length; i++) for (var s = 0; s < 2; s++) if (S.bouts[i][s] === id) return { i: i, s: s };
    return null;
  }
  function place(id, i, s) {
    change(function () {
      var from = where(id), there = S.bouts[i][s];
      if (there === id) return false;
      S.bouts[i][s] = id; S.bouts[i][2] = 'auto';
      if (from) { S.bouts[from.i][from.s] = there; S.bouts[from.i][2] = 'auto'; }
      picked = null; target = null;
    });
  }
  function takeOff(id) {
    change(function () { var f = where(id); picked = null; target = null; if (!f) return; S.bouts[f.i][f.s] = null; S.bouts[f.i][2] = 'auto'; });
  }
  function moveFight(from, to) {
    if (to < 0 || to >= S.bouts.length || from === to) return;
    change(function () { S.bouts.splice(to, 0, S.bouts.splice(from, 1)[0]); });
  }
  function resize(k, by) {
    change(function () {
      var first = S.sizes.slice(0, k).reduce(function (a, b) { return a + b; }, 0), end = first + S.sizes[k];
      if (by > 0) {
        if (S.bouts.length >= S.max) { P.toast('A card can have up to ' + S.max + ' fights.', 'bad'); return false; }
        S.bouts.splice(end, 0, [null, null, null]); S.sizes[k]++; return;
      }
      for (var i = end - 1; i >= first; i--) if (!S.bouts[i][0] && !S.bouts[i][1]) { S.bouts.splice(i, 1); S.sizes[k]--; return; }
      if (S.sizes[k]) P.toast('Every fight on the ' + NAMES[k] + ' has a fighter. Clear or move one first.', 'bad');
      return false;
    });
  }

  // ---------- drawing ----------
  // Only touches what really changed, so nothing jumps, flickers or closes an open menu.
  function put(box, html) { if (box && box._html !== html) { box._html = html; box.innerHTML = html; } }
  // On phones the fighter list is a sheet that slides up over the card.
  function sheet(open) {
    var side = el('cb-side'); if (!side) return;
    open = !!open && phone.matches;
    side.classList.toggle('open', open); el('cb-shade').hidden = !open;
    document.documentElement.classList.toggle('cb-lock', open);
    if (open) { side.scrollTop = 0; el('cb-shut').focus({ preventScroll: true }); }
  }
  function spotName(i) { return i === 0 ? 'Main Event' : i === 1 && S.sizes[0] > 1 ? 'Co-Main Event' : 'Fight ' + (i + 1); }
  function card(id, opts) {
    var f = S.fighters[id]; opts = opts || {};
    var sub = [f.rank, f.record, f.streak, f.weight].filter(Boolean).join(' · ');
    var pic = f.avatar ? '<img src="' + esc(f.avatar) + '" alt="" draggable="false">' : '<span class="cb-av">' + esc(f.name.slice(0, 1)) + '</span>';
    return '<button type="button" class="cb-f' + (picked === id ? ' sel' : '') + (opts.done ? ' done' : '') + '" data-f="' + id + '" data-k="' + (opts.k || 'l') + id +
      '" aria-pressed="' + (picked === id) + '">' + pic + '<span class="cb-n"><b>' + esc(f.name) + '</b><span>' + esc(sub) + '</span>' +
      (opts.note ? '<span class="cb-why">' + esc(opts.note) + '</span>' : '') +
      (f.flags.length ? '<span class="cb-flag">⚠ ' + esc(f.flags.join(', ')) + '</span>' : '') + '</span>' +
      (opts.done ? '<span class="cb-tick" aria-hidden="true">✓</span>' : '<span class="cb-grip" aria-hidden="true">⠿</span>') + '</button>';
  }
  function shell() {
    root.innerHTML = '<div class="cb-bar"><button type="button" class="btn btn-ghost btn-sm" data-home>← ALL CARDS</button>' +
      '<input class="ninput" id="cb-event" maxlength="80" aria-label="Event name">' +
      '<span class="cb-status" id="cb-status" role="status">Live · all saved</span>' +
      '<button type="button" class="btn btn-ghost btn-sm" data-undo>UNDO</button>' +
      '<button type="button" class="btn btn-ghost btn-sm" data-auto>MATCH THE REST</button>' +
      '<button type="button" class="btn btn-ghost btn-sm" data-copy>COPY TEXT</button>' +
      '<button type="button" class="btn btn-gold btn-sm" data-publish>SAVE CARD</button></div>' +
      '<div class="cb-shade" id="cb-shade" data-shut hidden></div>' +
      '<div class="cb-grid"><aside class="cb-side" id="cb-side" aria-label="Fighters"><div class="cb-sheeth"><b id="cb-what"></b><button type="button" class="cb-ib" id="cb-shut" data-shut aria-label="Close">×</button></div>' +
      '<div id="cb-off"></div><p class="cb-live" id="cb-live"></p>' +
      '<div class="cb-tabs" id="cb-tabs"></div>' +
      '<input class="ninput" id="cb-find" type="search" placeholder="Find or add a fighter" aria-label="Find or add a fighter" autocomplete="off">' +
      '<div id="cb-lists"></div></aside><div><div class="cb-sizes" id="cb-sizes" role="group" aria-label="Number of fights"></div><div id="cb-card"></div>' +
      '<p class="note"><span class="cb-pc">Drag a fighter onto the card, or click a slot and then a fighter. Drag the ⠿ next to a fight to move it. </span>' +
      '<span class="cb-mob">Tap a slot to pick a fighter. Use the arrows to move a fight. </span>' +
      'Saving keeps the card private. It shows on the website once you send the DMs from the <a href="/eventdesk">event desk</a> (or with /dmlivecard or /dmfightnight, using the same event name), or if you open its betting or vote. You can also show it yourself from ALL CARDS.</p>' +
      '<button type="button" class="btn btn-ghost btn-sm" data-discard>THROW AWAY DRAFT</button></div></div>' +
      '<div class="cb-dock"><button type="button" class="btn btn-ghost" data-sheet id="cb-dock"></button><button type="button" class="btn btn-gold" data-publish>SAVE CARD</button></div>';
    el('cb-event').value = S.event;
    el('cb-find').value = filter;
  }
  function draw() {
    if (!S || !el('cb-card')) return;
    if (drag) { later = true; return; }
    if (target && target[0] >= S.bouts.length) target = null;
    var active = document.activeElement, focusKey = active && active.getAttribute && active.getAttribute('data-k');
    var name = el('cb-event');
    if (active !== name) name.value = S.event;
    var on = {}, q = filter.trim().toLowerCase();
    S.bouts.forEach(function (b) { if (b[0]) on[b[0]] = 1; if (b[1]) on[b[1]] = 1; });
    function match(id) { return !q || (S.fighters[id].name + ' ' + S.fighters[id].weight).toLowerCase().indexOf(q) >= 0; }
    var off = S.signed.filter(function (id) { return !on[id]; });
    var fighting = S.bouts.reduce(function (all, b) { return all.concat(b.slice(0, 2).filter(Boolean)); }, []);

    var live = el('cb-live');
    live.className = 'cb-live' + (S.session && S.session.open ? '' : ' off');
    put(live, '<i aria-hidden="true"></i>' + (S.session
      ? '<span><b>' + S.signed.length + '</b> signed up · ' + esc(S.session.title) + ' sign-ups ' + (S.session.open ? 'open, updating live' : 'closed') + '</span>'
      : '<span>No sign-up list on this card. Search to add fighters.</span>'));

    var found = extra.filter(function (id) { return !on[id] && S.signed.indexOf(id) < 0; });
    function list(ids, done, none) { return ids.filter(match).map(function (id) { return card(id, { done: done }); }).join('') || '<p class="muted">' + none + '</p>'; }
    var there = target && S.bouts[target[0]][target[1]];
    put(el('cb-what'), target ? spotName(target[0]) + ': pick a fighter' : 'Fighters');
    put(el('cb-off'), there ? '<button type="button" class="btn btn-ghost btn-sm" data-takeoff="' + there + '">TAKE ' + esc(S.fighters[there].name) + ' OFF</button>' : '');
    put(el('cb-dock'), picked ? 'CANCEL ' + esc(S.fighters[picked].name) : 'FIGHTERS · ' + off.length + ' LEFT');
    put(el('cb-tabs'), [['f', 'FIGHTERS'], ['r', 'RANKINGS'], ['t', 'TITLES']].map(function (t) {
      return '<button type="button" data-tab="' + t[0] + '" data-k="tab' + t[0] + '" aria-pressed="' + (tab === t[0]) + '">' + t[1] + '</button>'; }).join(''));
    if (tab !== 'f') put(el('cb-lists'), panel(on, match));
    else put(el('cb-lists'), opponents(on, q) +
      (q && found.length ? '<h3 class="cb-h">NOT SIGNED UP</h3><div class="cb-list">' + found.map(function (id) { return card(id); }).join('') + '</div>' : '') +
      '<h3 class="cb-h"><span>NOT FIGHTING</span><span>' + off.length + '</span></h3><div class="cb-list" data-off>' +
      list(off, false, q ? 'No match.' : S.signed.length ? 'Everyone has a fight.' : 'Nobody yet.') + '</div>' +
      '<h3 class="cb-h"><span>FIGHTING</span><span>' + fighting.length + '</span></h3><div class="cb-list">' + list(fighting, true, q ? 'No match.' : 'Nobody yet.') + '</div>');

    put(el('cb-sizes'), NAMES.map(function (n, k) {
      return '<div class="cb-size"><span>' + n + '</span><button type="button" class="cb-ib" data-size="' + k + '" data-by="-1" data-k="s-' + k + '" aria-label="One fewer fight on the ' + n + '"' +
        (S.sizes[k] ? '' : ' disabled') + '>−</button><output>' + S.sizes[k] + '</output><button type="button" class="cb-ib" data-size="' + k + '" data-by="1" data-k="s+' + k + '" aria-label="One more fight on the ' + n + '">+</button></div>';
    }).join(''));

    var i = 0, rows = [];
    put(el('cb-card'), NAMES.map(function (n, k) {
      if (!S.sizes[k]) return '';
      var html = '';
      for (var x = 0; x < S.sizes[k]; x++, i++) { rows.push(fight(i, k)); html += '<div id="cb-row' + i + '"></div>'; }
      return '<section class="cb-sec" aria-label="' + n + '"><h2 class="d">' + n.toUpperCase() + '<span id="cb-n' + k + '"></span></h2>' + html + '</section>';
    }).join('') || '<p class="muted">Add some fights with the + buttons above.</p>');
    rows.forEach(function (html, at) { put(el('cb-row' + at), html); });
    var from = 0;
    S.sizes.forEach(function (size, k) {
      put(el('cb-n' + k), S.bouts.slice(from, from + size).filter(function (b) { return b[0] && b[1]; }).length + ' of ' + size); from += size;
    });

    root.classList.toggle('cb-picking', !!picked);
    root.querySelector('[data-undo]').disabled = !undo.length;
    if (focusKey) { var again = root.querySelector('[data-k="' + focusKey + '"]'); if (again) again.focus({ preventScroll: true }); }
  }
  // Everyone in the rankings, or the title fights worth making. Any of them can be put on the card.
  function panel(on, match) {
    if (!ranks) return '<p class="muted">Loading…</p>';
    function person(id, k, note) {
      return card(id, { k: k, done: on[id], note: [note, on[id] ? 'On the card' : S.session ? S.signed.indexOf(id) < 0 ? 'Not signed up' : 'Signed up' : ''].filter(Boolean).join(' · ') });
    }
    if (tab === 't') {
      return (ranks.alerts.map(function (a, n) {
        return '<h3 class="cb-h">' + esc(a.title) + '</h3><p class="cb-say">' + esc(a.text) + '</p><div class="cb-list">' + a.ids.filter(match).map(function (id) { return person(id, 't' + n + '-'); }).join('') + '</div>';
      }).join('') || '<p class="muted">No title fights are overdue.</p>') +
        (ranks.waiting.length ? '<h3 class="cb-h">WAITING LONGEST FOR A FIGHT</h3><div class="cb-list">' + ranks.waiting.filter(function (w) { return match(w.id); }).map(function (w) { return person(w.id, 'w', w.text); }).join('') + '</div>' : '');
    }
    if (!ranks.divisions.length) return '<p class="muted">Nobody is ranked yet.</p>';
    var all = !!filter.trim();
    if (!ranks.divisions.some(function (d) { return d.name === division; })) division = ranks.divisions[0].name;
    var html = ranks.divisions.map(function (d) {
      if (!all && d.name !== division) return '';
      var rows = d.rows.filter(function (r) { return match(r.id); });
      return rows.length ? '<h3 class="cb-h">' + esc(d.name.toUpperCase()) + '</h3><div class="cb-list">' + rows.map(function (r) { return '<div class="cb-place"><b>' + r.place + '</b>' + person(r.id, 'r') + '</div>'; }).join('') + '</div>' : '';
    }).join('');
    return (all ? '' : '<select class="ninput cb-div" data-division data-k="div" aria-label="Division">' + ranks.divisions.map(function (d) {
      return '<option' + (d.name === division ? ' selected' : '') + '>' + esc(d.name) + '</option>'; }).join('') + '</select>') + (html || '<p class="muted">No match.</p>');
  }
  function openTab(name) {
    tab = name;
    var who = target && S.bouts[target[0]][1 - target[1]] || picked;
    if (who && S.fighters[who].weight) division = S.fighters[who].weight;
    draw();
    if (name === 'f' || (ranks && Date.now() - ranksAt < 60000)) return;
    ranksAt = Date.now();
    get('?rankings=1').then(function (d) {
      if (!S) return;
      if (!d.ok) { ranksAt = 0; tab = 'f'; P.toast(d.message, 'bad'); return draw(); }
      Object.keys(d.fighters).forEach(function (id) { if (!S.fighters[id]) S.fighters[id] = d.fighters[id]; });
      ranks = d; draw();
    });
  }
  // The five best opponents for the fighter who's picked, or who's waiting in the chosen slot's fight.
  function opponents(on, q) {
    var who = (target && S.bouts[target[0]][1 - target[1]]) || picked;
    if (!who || q) return '';
    var key = who + '.' + S.signed.length, id = S.id;
    if (!best[key]) {
      if (asked !== key) {
        asked = key;
        get('?draft=' + id + '&opponents=' + who).then(function (d) {
          if (!S || S.id !== id) return;
          if (!d.ok) { asked = ''; return; }
          Object.keys(d.fighters).forEach(function (f) { if (!S.fighters[f]) S.fighters[f] = d.fighters[f]; });
          best[key] = d.best; draw();
        });
      }
      return '<h3 class="cb-h">BEST OPPONENTS FOR ' + esc(S.fighters[who].name.toUpperCase()) + '</h3><p class="muted">Working it out…</p>';
    }
    var spot = where(who), full = !target && spot && S.bouts[spot.i][1 - spot.s];
    var list = best[key].filter(function (b) { return !on[b.id]; }).slice(0, 5);
    return '<h3 class="cb-h">BEST OPPONENTS FOR ' + esc(S.fighters[who].name.toUpperCase()) + '</h3>' + (list.map(function (b) {
      return '<div class="cb-best">' + card(b.id, { k: 'b', note: b.why.join(' · ') + ' · ' + S.fighters[who].name + ' wins ' + b.chance + '%' }) +
        '<button type="button" class="btn btn-gold btn-sm" data-add="' + b.id + '" data-for="' + who + '" aria-label="' + (full ? 'Swap in ' : 'Add ') + esc(S.fighters[b.id].name) + '">' + (full ? 'SWAP IN' : 'ADD') + '</button></div>';
    }).join('') || '<p class="muted">Nobody else on the list is free.</p>');
  }
  function addAgainst(who, id) {
    var spot = where(who);
    sheet(false);
    if (spot) return place(id, spot.i, 1 - spot.s);
    for (var i = 0; i < S.bouts.length; i++) if (!S.bouts[i][0] && !S.bouts[i][1]) {
      return change(function () { S.bouts[i] = [who, id, 'auto']; picked = null; target = null; });
    }
    P.toast('No empty fight left. Add one with the + buttons first.', 'bad');
  }
  function fight(i, k) {
    var b = S.bouts[i], a = b[0], c = b[1], check = S.checks[a + '-' + c], foot = '';
    var label = i === 0 ? 'MAIN EVENT' : i === 1 && k === 0 ? 'CO-MAIN EVENT' : 'FIGHT ' + (i + 1);
    function slot(s) {
      return '<div class="cb-slot' + (target && target[0] === i && target[1] === s ? ' target' : '') + '" data-slot="' + i + '-' + s + '">' + (b[s] ? card(b[s], { k: 'c' })
        : '<button type="button" class="cb-empty" data-k="e' + i + '-' + s + '">' + (picked ? 'Put here' : phone.matches ? '+ Pick a fighter' : 'Drop or click to pick') + '</button>') + '</div>';
    }
    if (a && c) {
      foot = '<div class="cb-foot"><select data-weight="' + i + '" data-k="w' + i + '" aria-label="Weight class for fight ' + (i + 1) + '">' +
        '<option value="">' + (b[2] === 'auto' ? 'Working out weight…' : 'No weight class') + '</option>' +
        S.weights.map(function (w) { return '<option' + (w === b[2] ? ' selected' : '') + '>' + esc(w) + '</option>'; }).join('') + '</select>' +
        (check ? '<span>Win chance ' + check.chance + '% / ' + (100 - check.chance) + '%</span>' +
          (check.chance > 75 || check.chance < 25 ? '<span class="cb-warn">⚠ One-sided</span>' : '') +
          check.warnings.map(function (w) { return '<span class="cb-warn">⚠ ' + esc(w) + '</span>'; }).join('') : '') + '</div>';
    }
    return '<div class="cb-fight' + (i === 0 ? ' main' : '') + '" data-fight="' + i + '"><div class="cb-top"><span class="cb-grip" data-grip="' + i + '" title="Drag to move this fight">⠿</span>' +
      '<span class="cb-lbl">' + label + '</span>' +
      '<button type="button" class="cb-ib" data-move="' + i + '" data-by="-1" data-k="u' + i + '" aria-label="Move fight ' + (i + 1) + ' up"' + (i ? '' : ' disabled') + '>↑</button>' +
      '<button type="button" class="cb-ib" data-move="' + i + '" data-by="1" data-k="d' + i + '" aria-label="Move fight ' + (i + 1) + ' down"' + (i < S.bouts.length - 1 ? '' : ' disabled') + '>↓</button>' +
      '<button type="button" class="cb-ib" data-clear="' + i + '" data-k="x' + i + '" aria-label="Clear fight ' + (i + 1) + '"' + (a || c ? '' : ' disabled') + '>×</button></div>' +
      '<div class="cb-vs">' + slot(0) + '<em>VS</em>' + slot(1) + '</div>' + foot + '</div>';
  }

  // ---------- tapping ----------
  root.addEventListener('click', function (e) {
    var t = e.target.closest('button,[data-shut]'); if (!t) return;
    function v(n) { return t.getAttribute('data-' + n); }
    if (v('home') !== null) { save().then(function (ok) { if (ok || !S || gone || confirm('Your last change isn\'t saved. Leave anyway?')) go(0); }); return; }
    if (v('open') !== null) return act({ action: 'open', type: v('open') }, t);
    if (v('draft') !== null) return go(v('draft'));
    if (v('edit') !== null) return act({ action: 'edit', card: v('edit') }, t);
    if (v('copy')) return copy(texts[v('copy')]);
    if (v('show') !== null || v('hide') !== null) {
      var show = v('show') !== null;
      if (show && !confirm('Show this card on the website now, before the DMs? Everyone will be able to see the fights.')) return;
      t.disabled = true;
      P.post(API, { action: 'show', card: show ? v('show') : v('hide'), show: show }).then(function (d) { P.toast(d.message, d.ok ? 'ok' : 'bad'); if (d.ok) index(); else t.disabled = false; });
      return;
    }
    if (v('shut') !== null) { target = null; sheet(false); draw(); return; }
    if (v('sheet') !== null) { if (picked) picked = null; else { target = null; sheet(true); } draw(); return; }
    if (!S || gone) return;
    if (v('tab')) return openTab(v('tab'));
    if (v('add')) return addAgainst(v('for'), v('add'));
    if (v('takeoff') !== null) { sheet(false); return takeOff(v('takeoff')); }
    if (v('size') !== null) return resize(Number(v('size')), Number(v('by')));
    if (v('move') !== null) return moveFight(Number(v('move')), Number(v('move')) + Number(v('by')));
    if (v('clear') !== null) return change(function () { S.bouts[Number(v('clear'))] = [null, null, null]; });
    if (v('undo') !== null) {
      if (undo.length) { var old = JSON.parse(undo.pop()); S.bouts = old[0]; S.sizes = old[1]; touched(); draw(); }
      return;
    }
    if (v('copy') !== null) { if (!dirty && !sending) copy(S.text); else save().then(function (ok) { if (ok && S) copy(S.text); }); return; }
    if (v('auto') !== null) {
      t.disabled = true;
      save().then(function (ok) { return ok && P.post(API, { action: 'auto', draft: S.id, rev: S.rev }); }).then(function (d) {
        t.disabled = false; if (!d) return;
        P.toast(d.message, d.ok ? 'ok' : 'bad');
        if (d.ok) { if (d.rev !== S.rev) undo.push(snapshot()); take(d); draw(); } else load();
      });
      return;
    }
    if (v('publish') !== null || v('discard') !== null) {
      var out = v('discard') !== null, half = S.bouts.filter(function (b) { return !b[0] !== !b[1]; }).length;
      if (out && !confirm('Throw away this draft? It goes for everyone, in Discord too, and can\'t be undone.' + (S.editing ? ' The saved card stays as it was.' : ''))) return;
      if (!out && half) return P.toast(half + ' fight' + (half === 1 ? ' only has' : 's only have') + ' one fighter. Add an opponent or clear it.', 'bad');
      t.disabled = true;
      save().then(function (ok) { return (ok || out) && P.post(API, { action: out ? 'discard' : 'publish', draft: S.id, rev: S.rev }); }).then(function (d) {
        t.disabled = false; if (!d) return;
        P.toast(d.message, d.ok ? 'ok' : 'bad');
        if (d.ok) { dirty = 0; go(0); } else if (/newest version/.test(d.message)) load();
      });
      return;
    }
    var slot = t.closest('[data-slot]'), id = v('f');
    if (slot) {
      var p = slot.getAttribute('data-slot').split('-').map(Number);
      if (picked && picked !== id) return place(picked, p[0], p[1]);
      if (id && !phone.matches) { picked = picked === id ? null : id; target = null; draw(); return; }
      var same = target && target[0] === p[0] && target[1] === p[1];
      picked = null; target = same ? null : p; draw();
      if (target) sheet(true);
      return;
    }
    if (!id) return;
    if (target) { sheet(false); var spot = target; target = null; if (S.bouts[spot[0]][spot[1]] === id) draw(); else place(id, spot[0], spot[1]); return; }
    if (t.classList.contains('done')) {
      sheet(false);
      var w = where(id), box = w && root.querySelector('[data-fight="' + w.i + '"]');
      if (box) box.scrollIntoView({ block: 'center', behavior: 'smooth' });
      return;
    }
    picked = picked === id ? null : id; sheet(false); draw();
  });
  root.addEventListener('change', function (e) {
    var i = e.target.getAttribute('data-weight');
    if (e.target.hasAttribute('data-division')) { division = e.target.value; draw(); }
    if (i !== null && S) change(function () { S.bouts[Number(i)][2] = e.target.value || null; });
  });

  // ---------- name and search ----------
  var asking = 0;
  root.addEventListener('input', function (e) {
    if (!S) return;
    if (e.target.id === 'cb-event') { if (e.target.value.trim()) { S.event = e.target.value; touched(); } else status('Give the card a name', true); }
    if (e.target.id === 'cb-find') {
      filter = e.target.value; extra = []; draw();
      var mine = ++asking, q = filter.trim();
      if (q.length < 2) return;
      setTimeout(function () {
        if (mine !== asking) return;
        fetch('/api/members?q=' + encodeURIComponent(q), { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
          return Promise.all((d.results || []).map(function (m) {
            return S.fighters[m.id] ? m.id : get('?fighter=' + m.id).then(function (x) { if (x.ok && S) S.fighters[m.id] = x.fighter; return x.ok ? m.id : null; });
          }));
        }).then(function (ids) { if (mine === asking && S && !drag) { extra = ids.filter(Boolean); draw(); } }).catch(function () {});
      }, 250);
    }
  });
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape' || !S) return;
    if (drag) stop(false); else if (picked || target) { picked = null; target = null; sheet(false); draw(); }
  });

  // ---------- drag and drop (mouse, pen and touch) ----------
  root.addEventListener('pointerdown', function (e) {
    if (!S || gone || drag || e.button || phone.matches) return;
    var grip = e.target.closest('[data-grip]'), f = e.target.closest('.cb-f:not(.done)');
    // Phones tap instead. On a touch tablet only the ⠿ drags, so the lists can still be scrolled.
    if (!grip && (!f || (e.pointerType === 'touch' && !e.target.closest('.cb-grip')))) return;
    drag = { id: f && f.getAttribute('data-f'), fight: grip ? Number(grip.getAttribute('data-grip')) : null, x: e.clientX, y: e.clientY, pointer: e.pointerId, from: f || grip.closest('.cb-fight') };
    if (e.pointerType !== 'mouse') e.preventDefault();
  });
  document.addEventListener('pointermove', function (e) {
    if (!drag || e.pointerId !== drag.pointer) return;
    if (!drag.ghost) {
      if (Math.abs(e.clientX - drag.x) + Math.abs(e.clientY - drag.y) < 6) return;
      var g = document.createElement('div');
      if (drag.id) { g.className = 'cb-f cb-ghost'; g.innerHTML = drag.from.innerHTML; }
      else {
        var b = S.bouts[drag.fight];
        g.className = 'cb-fight cb-ghost';
        g.textContent = b.slice(0, 2).map(function (id) { return id ? S.fighters[id].name : 'Empty'; }).join(' vs ');
      }
      document.body.appendChild(g); drag.ghost = g;
      document.body.classList.add('cb-dragging');
      drag.scroll = setInterval(function () {
        var edge = 70, dy = drag.cy < edge ? -14 : drag.cy > innerHeight - edge ? 14 : 0;
        if (dy) { scrollBy({ top: dy, behavior: 'instant' }); aim(); }
      }, 16);
    }
    drag.cx = e.clientX; drag.cy = e.clientY;
    drag.ghost.style.left = Math.min(e.clientX + 10, innerWidth - 250) + 'px'; drag.ghost.style.top = (e.clientY + 10) + 'px';
    aim();
  });
  function aim() {
    var under = document.elementFromPoint(drag.cx, drag.cy);
    var over = under && (drag.id ? under.closest('[data-slot],[data-off]') : under.closest('[data-fight]'));
    // Dropping anywhere on the fighter list takes someone off the card.
    if (drag.id && !over && under && under.closest('#cb-side')) over = el('cb-lists');
    if (over !== drag.over) { if (drag.over) drag.over.classList.remove('over'); if (over) over.classList.add('over'); drag.over = over; }
  }
  function stop(drop) {
    var d = drag; drag = null; if (!d) return;
    clearInterval(d.scroll); document.body.classList.remove('cb-dragging');
    if (d.over) d.over.classList.remove('over');
    if (d.ghost) d.ghost.remove();
    if (later) { later = false; draw(); }
    if (!d.ghost) return;
    // The click that follows a drag isn't a tap.
    function eat(e) { e.stopPropagation(); e.preventDefault(); }
    window.addEventListener('click', eat, true); setTimeout(function () { window.removeEventListener('click', eat, true); }, 0);
    if (!drop || !d.over) return;
    if (d.fight !== null) return moveFight(d.fight, Number(d.over.getAttribute('data-fight')));
    var s = d.over.getAttribute('data-slot');
    if (s) { s = s.split('-'); place(d.id, Number(s[0]), Number(s[1])); } else if (where(d.id)) takeOff(d.id);
  }
  document.addEventListener('pointerup', function (e) { if (drag && e.pointerId === drag.pointer) stop(true); });
  document.addEventListener('pointercancel', function (e) { if (drag && e.pointerId === drag.pointer) stop(false); });
  document.addEventListener('visibilitychange', function () { if (!document.hidden && S) poll(); });
  window.addEventListener('popstate', start);
  phone.addEventListener('change', function () { sheet(false); target = null; draw(); });

  P.onMe(start);
})();
"""


DESK_CSS = r"""
/* ---------- event desk, sign-up DMs, warnings (Moderator+) ---------- */
.sd-wrap{padding-top:36px;padding-bottom:100px}
.sd-g2{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr));gap:14px;margin-bottom:14px}
.sd-row{display:flex;align-items:center;gap:10px 12px;flex-wrap:wrap;padding:12px 0;border-top:1px solid var(--line)}
.sd-row:first-child{border-top:0}
.sd-row .sd-t{flex:1 1 200px;min-width:0}.sd-t b,.sd-t span{display:block;overflow-wrap:anywhere}.sd-t span{font-size:13px;color:var(--muted)}
.sd-row img,.sd-av{width:36px;height:36px;border-radius:50%;flex:none;object-fit:cover;background:#1C1C21;display:grid;place-items:center;font-weight:700;color:var(--muted)}
.sd-row input[type=checkbox],.sd-check input{width:22px;height:22px;accent-color:var(--gold);flex:none;margin:0}
.sd-row label.sd-t{cursor:pointer}
.sd-num{font:700 26px/1 var(--d);color:var(--gold2);min-width:30px}
.sd-vs{font:700 21px/1.15 var(--d)!important;letter-spacing:.02em}
.sd-tag{display:inline-block;font-size:12px;font-weight:700;border-radius:6px;padding:3px 9px;background:#1D1D23;color:#CFCFD6}
.sd-tag.ok{background:rgba(61,214,140,.14);color:#5FE3A4}.sd-tag.bad{background:rgba(229,72,77,.16);color:#FF9A9D}.sd-tag.go{background:rgba(201,162,74,.16);color:var(--gold2)}
.sd-bar{height:8px;border-radius:9px;background:#24242A;overflow:hidden}.sd-bar i{display:block;height:100%;background:var(--gold);transition:width .3s}
.sd-form{display:flex;flex-direction:column;gap:14px}
.sd-f{display:flex;flex-direction:column;gap:6px;font-size:13px;color:var(--muted);font-weight:600}
.sd-f .ninput,.sd-find{flex:none;width:100%;min-height:44px;font-size:16px}
.sd-pick{border:0;margin:0;padding:0;min-width:0}.sd-pick legend{font-size:13px;color:var(--muted);font-weight:600;margin-bottom:8px;padding:0}
.sd-opts{display:flex;flex-wrap:wrap;gap:8px}
.sd-opts label{position:relative;cursor:pointer}.sd-opts input{position:absolute;opacity:0;inset:0;width:100%;height:100%;cursor:pointer}
.sd-opts span{display:inline-flex;align-items:center;min-height:44px;padding:6px 16px;border:1px solid var(--line2);border-radius:999px;font-size:14px;font-weight:600}
.sd-opts input:checked+span{border-color:var(--gold);background:rgba(201,162,74,.14);color:var(--gold2)}.sd-opts input:focus-visible+span{outline:2px solid var(--gold);outline-offset:2px}
.sd-check{display:flex;gap:10px;align-items:center;font-size:14px}
.sd-dlg{max-height:calc(100dvh - 32px);overflow:auto}.sd-dlg>form{padding:22px;display:flex;flex-direction:column;gap:16px}.sd-dlg h2{outline:0;margin:0;font:700 26px/1.1 var(--d)}
.sd-dlg p{margin:0}.sd-end{display:flex;gap:10px;flex-wrap:wrap}.sd-end .btn{flex:1 1 auto;justify-content:center}
.sd-dm{border-left:4px solid var(--gold);background:#2B2D31;color:#DBDEE1;border-radius:6px;padding:14px;font-size:14px;overflow-wrap:anywhere}
.sd-dm small{display:block;font-weight:600;margin-bottom:6px}.sd-dm b.sd-h{display:block;color:#fff;font-size:16px;margin-bottom:6px}.sd-dm p{margin:0 0 10px;white-space:pre-line}.sd-dm p:last-child{margin:0}
.sd-dbs{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}.sd-dbs span{background:#4E5058;color:#fff;border-radius:6px;padding:7px 13px;font-size:14px;font-weight:600}.sd-dbs span:first-child{background:#248046}
.sd-tabs{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px}
.sd-tabs button{min-height:44px;padding:8px 16px;border-radius:999px;border:1px solid var(--line2);background:none;color:var(--muted);font:600 14px Inter,sans-serif;cursor:pointer}
.sd-tabs button[aria-pressed=true]{border-color:var(--gold);color:var(--gold2)}
.sd-found{display:flex;flex-direction:column;gap:6px}.sd-found button{min-height:44px;text-align:left;padding:8px 14px;border:1px solid var(--line2);border-radius:10px;background:var(--panel2);color:var(--text);font:600 14px Inter,sans-serif;cursor:pointer}
.sd-found button:hover,.sd-found button.on{border-color:var(--gold)}
@media(max-width:600px){.sd-row>.btn{flex:1 1 auto;justify-content:center}}
"""

DESK_JS = r"""
(function () {
  // ---- event desk, sign-up DMs and warnings (Moderator+) ----
  var root = document.getElementById('eventdesk') || document.getElementById('signupdms') || document.getElementById('discipline');
  if (!root) return;
  var P = window.PFO, esc = P.esc, API = '/api/' + root.id, timer = null, drawn = '';

  function get(q) {
    return fetch(API + (q || ''), { credentials: 'same-origin' }).then(function (r) { return r.json(); })
      .catch(function () { return { ok: false, offline: true, message: 'No connection. Trying again…' }; });
  }
  function put(html) { if (html !== drawn) { drawn = html; root.innerHTML = html; } }
  function btn(label, data, look) { return '<button type="button" class="btn btn-sm ' + (look || 'btn-ghost') + '" ' + data + '>' + label + '</button>'; }
  function box(title, html) { return '<section class="pbox"><h2 class="pbox-h">' + title + '</h2><div>' + html + '</div></section>'; }
  function pic(f) { return f.avatar ? '<img src="' + esc(f.avatar) + '" alt="">' : '<span class="sd-av">' + esc(f.name.slice(0, 1)) + '</span>'; }
  function tag(text, look) { return '<span class="sd-tag ' + (look || '') + '">' + esc(text) + '</span>'; }
  function many(n, one) { return n + ' ' + one + (n === 1 ? '' : 's'); }
  function day(at) { return new Date(at * 1000).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' }); }
  function moment(at) { return new Date(at * 1000).toLocaleString('en-GB', { weekday: 'long', day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' }); }

  // A Discord message, as it will look.
  function words(text) {
    return esc(text).replace(/ ?\(&lt;t:\d+:R&gt;\)/g, '').replace(/&lt;t:(\d+)(:\w)?&gt;/g, function (all, at) { return moment(Number(at)); })
      .replace(/ ?\(?&lt;@!?\d+&gt;\)?/g, '').replace(/\*\*(.+?)\*\*/g, '<b>$1</b>');
  }
  function message(m, buttons) {
    return '<div><div class="sd-dm"><small>' + esc(m.author) + '</small><b class="sd-h">' + words(m.title) + '</b><p>' + words(m.text) + '</p>' +
      m.fields.map(function (f) { return '<p><b>' + words(f[0]) + '</b>\n' + words(f[1]) + '</p>'; }).join('') + '</div>' +
      (buttons.length ? '<div class="sd-dbs">' + buttons.map(function (b) { return '<span>' + esc(b) + '</span>'; }).join('') + '</div>' : '') + '</div>';
  }

  // A box on top of the page. ok(form) sends it: the box only closes if that worked.
  function ask(title, html, go, ok, look) {
    var d = document.createElement('dialog'); d.className = 'pfo-dialog sd-dlg';
    d.innerHTML = '<form method="dialog"><h2 tabindex="-1" autofocus>' + esc(title) + '</h2>' + html + '<p class="cb-warn" role="alert" hidden></p><div class="sd-end">' +
      '<button type="button" class="btn btn-ghost btn-sm" data-close>' + (go ? 'NOT NOW' : 'CLOSE') + '</button>' + (go ? '<button class="btn btn-sm ' + (look || 'btn-gold') + '">' + esc(go) + '</button>' : '') + '</div></form>';
    var form = d.querySelector('form'), bad = d.querySelector('[role=alert]');
    d.querySelector('[data-close]').onclick = function () { d.close(); };
    d.addEventListener('close', function () { d.remove(); });
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      if (!ok) return;
      var send = ok(form), main = form.querySelector('.sd-end button:last-child');
      if (typeof send === 'string') { bad.textContent = send; bad.hidden = false; return; }
      main.disabled = true; bad.hidden = true;
      send.then(function (r) {
        main.disabled = false;
        if (r.ok) { d.close(); if (r.message) P.toast(r.message, 'ok'); load(); if (r.after) r.after(); }
        else { bad.textContent = r.message; bad.hidden = false; if (/newest card|already/.test(r.message)) load(); }
      });
    });
    document.body.appendChild(d); d.showModal();
    return d;
  }
  function choice(name, title, options, on) {
    return '<fieldset class="sd-pick"><legend>' + esc(title) + '</legend><div class="sd-opts">' + options.map(function (o) {
      return '<label><input type="radio" name="' + name + '" value="' + esc(o[0]) + '"' + (o[0] === on ? ' checked' : '') + '><span>' + esc(o[1]) + '</span></label>';
    }).join('') + '</div></fieldset>';
  }
  function tick(name, text) { return '<label class="sd-check"><input type="checkbox" name="' + name + '" checked>' + esc(text) + '</label>'; }
  function picked(form, name) { var x = form.querySelector('[name="' + name + '"]:checked'); return x ? x.value : ''; }
  // Find a member by typing. The chosen one ends up in form.dataset.who.
  function finder(label) {
    return '<label class="sd-f sd-find-l">' + esc(label) + '<input class="ninput sd-find" type="search" autocomplete="off" placeholder="Type a name"></label><div class="sd-found" role="group" aria-label="Members found"></div>';
  }
  function find(form, only, then) {
    var input = form.querySelector('.sd-find'), list = form.querySelector('.sd-found'), n = 0;
    input.addEventListener('input', function () {
      var mine = ++n, q = input.value.trim(); delete form.dataset.who;
      if (q.length < 2) { list.innerHTML = ''; return; }
      setTimeout(function () {
        if (mine !== n) return;
        fetch('/api/members?' + (only ? 'fighters=1&' : '') + 'q=' + encodeURIComponent(q), { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
          if (mine !== n) return;
          list.innerHTML = (d.results || []).map(function (m) { return '<button type="button" data-id="' + m.id + '">' + esc(m.name) + '</button>'; }).join('') || '<p class="muted">Nobody found.</p>';
        }).catch(function () {});
      }, 250);
    });
    list.addEventListener('click', function (e) {
      var b = e.target.closest('[data-id]'); if (!b) return;
      form.dataset.who = b.getAttribute('data-id'); input.value = b.textContent; n++; b.className = 'on'; list.innerHTML = b.outerHTML;
      if (then) then(form.dataset.who);
    });
  }

  // ==================== event desk ====================
  var S = null, I = null;
  function cardId() { return Number(new URLSearchParams(location.search).get('card')) || 0; }
  function open(id) { history.pushState(null, '', '/eventdesk' + (id ? '?card=' + id : '')); S = null; load(); }
  function deskIndex(d) {
    I = d;
    put('<div class="sd-g2">' + box('SEND THE CARD DMS', d.cards.length ?
      '<form class="sd-form" id="sd-send"><label class="sd-f">Card<select class="ninput" name="saved">' + d.cards.map(function (c) {
        return '<option value="' + c.id + '">' + esc(c.event) + ' (' + many(c.fights, 'fight') + ')</option>'; }).join('') + '</select></label>' +
      choice('kind', 'Send as', [['live_card', 'Live Card'], ['fight_night', 'Fight Night']], d.cards[0].kind) +
      '<label class="sd-f">Date and UK time (for a Fight Night, the deadline)<input class="ninput" name="when" placeholder="09/01/2027 20:00" autocomplete="off"></label>' +
      '<p class="muted">You\'ll see the DM before anything is sent.</p><div><button class="btn btn-gold btn-sm">SEE THE DM</button></div></form>' :
      '<p class="muted">No saved card is waiting. Make one in the <a href="/cardbuilder">card builder</a> first.</p>') +
      box('CARDS ALREADY SENT', d.notices.map(function (n) {
        return '<div class="sd-row"><div class="sd-t"><b>' + esc(n.name) + '</b><span>' + esc(n.kind) + (n.when ? ' · ' + day(n.when) : '') + '</span></div>' + btn('OPEN', 'data-open="' + n.id + '"') + '</div>';
      }).join('') || '<p class="muted">None in the last 30 days.</p>') + '</div>');
  }
  function preview(form) {
    var data = { saved: form.saved.value, kind: picked(form, 'kind'), when: form.when.value.trim() };
    var b = form.querySelector('button'); b.disabled = true;
    P.post(API, Object.assign({ action: 'preview' }, data)).then(function (r) {
      b.disabled = false;
      if (!r.ok) return P.toast(r.message, 'bad');
      ask('Send ' + r.count + ' DMs?', '<p class="muted">This is what ' + esc(r.to) + ' gets. Everyone\'s shows their own opponent and place on the card.</p>' + message(r.embed, r.button ? [r.button] : []) +
        (r.missing.length ? '<p class="cb-warn">⚠ Not in the server, so they won\'t get one: ' + esc(r.missing.join(', ')) + '</p>' : '') +
        '<p class="muted">The card also goes public on the website.</p>', 'SEND ' + r.count + ' DMS', function () {
        return P.post(API, Object.assign({ action: 'send' }, data)).then(function (x) { if (x.ok) x.after = function () { open(x.card); }; return x; });
      });
    });
  }
  function desk(d) {
    S = d;
    var all = Object.keys(d.fighters).map(function (id) { return d.fighters[id]; }).filter(function (f) { return !f.off; });
    var failed = all.filter(function (f) { return f.dm !== 'sent'; }), waiting = all.filter(function (f) { return !f.in; });
    function names(list) { return esc(list.map(function (f) { return f.name; }).join(', ')); }
    function bar(n) { return '<div class="sd-bar"><i style="width:' + (d.total ? Math.round(100 * n / d.total) : 0) + '%"></i></div>'; }
    put('<p>' + btn('← ALL CARDS', 'data-open="0"') + '</p><h2 class="d h-m">' + esc(d.name) + '</h2><p class="muted">' + (d.when ? esc(moment(d.when)) : esc(d.when_text)) + '</p><div class="sd-g2">' +
      box('DMS: ' + d.sent + ' OF ' + d.total, bar(d.sent) + (d.sending ? '<p class="muted" role="status">Sending now…</p>' : failed.length ?
        '<p>' + tag('Not delivered', 'bad') + ' ' + names(failed) + '</p><p class="muted">Their DMs are probably closed, so tell them another way or try again.</p>' + btn('TRY AGAIN', 'data-do="resend"') : '<p class="muted">Everyone has theirs.</p>')) +
      (d.live ? box('CHECK-IN: ' + d.in + ' OF ' + d.total, bar(d.in) + (waiting.length ? '<p><b>Waiting for</b><br>' + names(waiting) + '</p>' +
        (d.active && !d.sending ? btn('REMIND THE ' + waiting.length + ' WHO HAVEN\'T', 'data-do="remind"') : '') : '<p class="muted">Everyone has checked in.</p>')) : '') + '</div>' +
      box('THE CARD', d.fights.map(function (f, i) {
        var a = d.fighters[f.a], b = d.fighters[f.b], left = [a, b].filter(function (x) { return !x.in; });
        return '<div class="sd-row"><span class="sd-num">' + (i + 1) + '</span><div class="sd-t"><b class="sd-vs">' + esc(a.name) + ' vs ' + esc(b.name) + '</b><span>' +
          esc([f.spot, f.weight].filter(Boolean).join(' · ')) + (d.live && !f.cancelled && !f.result ? ' · ' + (left.length ? 'waiting for ' + names(left) : 'both checked in') : '') + '</span></div>' +
          (f.result ? tag(f.result, 'ok') : f.cancelled ? tag('Cancelled', 'bad') + btn('PUT BACK ON', 'data-fight="' + i + '" data-do="restore"') :
            btn('ENTER RESULT', 'data-fight="' + i + '" data-do="result"', 'btn-gold') + btn('REPLACE', 'data-fight="' + i + '" data-do="replace"') + btn('CANCEL', 'data-fight="' + i + '" data-do="cancel"')) + '</div>';
      }).join('')));
  }
  function deskDo(what, i) {
    var id = S.id;
    if (what === 'resend' || what === 'remind') {
      return ask(what === 'remind' ? 'Send a check-in reminder?' : 'Try the DMs again?', '<p>Only fighters who ' + (what === 'remind' ? 'haven\'t checked in' : 'haven\'t had their DM') + ' get one.</p>', 'SEND',
        function () { return P.post(API, { action: what, card: id }); });
    }
    var f = S.fights[i], a = S.fighters[f.a].name, b = S.fighters[f.b].name, both = a + ' vs ' + b;
    function send(body) { return P.post(API, Object.assign({ action: what, card: id, a: f.a, b: f.b }, body)); }
    if (what === 'cancel') return ask('Cancel ' + both + '?', '<p>Single bets on it are refunded and it comes out of accumulators. You can put it back on afterwards.</p>' + tick('dm', 'DM both fighters'), 'CANCEL THE FIGHT',
      function (form) { return send({ dm: form.dm.checked }); });
    if (what === 'restore') return ask('Put ' + both + ' back on?', '<p>Its bets count again, so the refunds are taken back.</p>' + tick('dm', 'DM both fighters'), 'PUT IT BACK ON', function (form) { return send({ dm: form.dm.checked }); });
    if (what === 'replace') {
      var d = ask('Replace a fighter', choice('out', 'Who is out?', [[f.a, a], [f.b, b]], '') + finder('Who is in?') +
        '<p class="muted">The replacement gets the card DM. The website changes, and betting reopens with new odds and single bets refunded.</p>' + tick('dm', 'Tell the opponent too'), 'REPLACE',
        function (form) {
          if (!picked(form, 'out')) return 'Choose who is out.';
          if (!form.dataset.who) return 'Choose the replacement from the list.';
          return send({ out: picked(form, 'out'), new: form.dataset.who, dm: form.dm.checked });
        });
      return find(d.querySelector('form'), true);
    }
    var r = ask(both, choice('winner', 'Winner', [[f.a, a], [f.b, b], ['DRAW', 'Draw'], ['NC', 'No contest']], '') +
      choice('method', 'How', [['KO/TKO', 'KO/TKO'], ['SUB', 'Submission'], ['DEC', 'Decision'], ['DQ', 'DQ']], '') +
      choice('round', 'Round', [['1', '1'], ['2', '2'], ['3', '3'], ['4', '4'], ['5', '5']], '') +
      '<label class="sd-f">Weight class<select class="ninput" name="division"><option value="">None</option>' + S.weights.map(function (w) { return '<option' + (w === f.weight ? ' selected' : '') + '>' + esc(w) + '</option>'; }).join('') + '</select></label>' +
      choice('belt', 'Belt', [['', 'No belt'], ['title', 'Title fight'], ['interim', 'Interim title']], '') +
      '<p class="muted">This posts in fights-results and updates records, bets, votes, fight pay and rankings.</p>', 'POST RESULT', function (form) {
        var w = picked(form, 'winner'), how = picked(form, 'method');
        if (!w) return 'Choose the winner.';
        if (w === 'DRAW' || w === 'NC') { how = w; w = f.a; }
        if (!how) return 'Choose how it ended.';
        if ((how === 'KO/TKO' || how === 'SUB') && !picked(form, 'round')) return 'Choose the round.';
        return send({ winner: w, method: how, round: picked(form, 'round'), division: form.division.value, belt: picked(form, 'belt') });
      });
    // Only ask for what this kind of result needs.
    r.addEventListener('change', function () {
      var form = r.querySelector('form'), w = picked(form, 'winner'), even = w === 'DRAW' || w === 'NC', sets = form.querySelectorAll('.sd-pick');
      sets[1].hidden = even; sets[2].hidden = even || picked(form, 'method') === 'DEC';
    });
  }

  // ==================== sign-up DMs ====================
  var L = null, tab = 0;
  function dms(d) {
    L = d;
    if (tab > d.lists.length) tab = 0;
    var l = d.lists[tab], html = '<div class="sd-tabs">' + d.lists.map(function (x, i) {
      return '<button type="button" data-tab="' + i + '" aria-pressed="' + (i === tab) + '">' + esc(x.label + (d.lists.length > 2 ? ': ' + x.event : '')) + ' · ' +
        ({ sending: 'sending', sent: 'sent', skipped: 'skipped' }[x.status] || x.people.length) + '</button>';
    }).join('') + '<button type="button" data-tab="' + d.lists.length + '" aria-pressed="' + (tab === d.lists.length) + '">Sent before</button></div>';
    if (tab === d.lists.length) html += (d.lists.length ? '' : '<p class="muted">No sign-ups are open, so there\'s nothing to approve.</p>') + (d.before.map(function (b) {
      var sent = b.people.filter(function (p) { return p.status === 'sent'; }).length, joined = b.people.filter(function (p) { return p.answer === 'signed'; }).length;
      return box(esc(b.label.toUpperCase() + ': ' + b.event), '<p class="muted">' + day(b.at) + ', approved by ' + esc(b.by) + '. ' + (b.sending ? 'Sending now: ' : '') + sent + ' of ' + b.people.length + ' delivered. ' + joined + ' signed up.</p>' + b.people.map(function (p) {
        return '<div class="sd-row"><div class="sd-t"><b>' + esc(p.name) + '</b></div>' + ({ sent: tag('Sent', 'ok'), closed: tag('DMs closed', 'bad'), error: tag('Not delivered', 'bad'), skipped: tag('No longer needed'), queued: tag('Waiting') }[p.status] || '') +
          ({ signed: tag('Signed up', 'go'), no: tag('Not this time'), stopped: tag('Stopped these DMs') }[p.answer] || '') + '</div>';
      }).join(''));
    }).join('') || '<p class="muted">Nothing has been sent yet.</p>') + (d.off.length ? '<p class="note">Turned these DMs off: ' + esc(d.off.join(', ')) + '</p>' : '');
    else if (l.status === 'sending' || l.status === 'sent') html += '<p>' + (l.status === 'sent' ? 'These have been sent for ' + esc(l.event) + '. See who got one under Sent before.' : 'Sending now…') + '</p>';
    else {
      var on = l.people.filter(function (p) { return p.ticked; }).length;
      html += box(esc(l.label.toUpperCase() + ': ' + l.event), '<p class="muted">' + (l.kind === 'comeback' ? 'Fighters who\'ve missed 2 or more sign-ups in a row.' : 'Fighters active in the last 45 days who aren\'t on the list.') +
        ' Anyone away, suspended, already signed up, already messaged about this sign-up or who stopped these DMs is left out.' +
        (l.due ? ' The bot will remind you ' + esc(moment(l.due)) + '. You can send it sooner.' : l.kind === 'lastcall' && !l.closes ? ' This sign-up has no closing time, so send it when you\'re ready.' : '') + (l.status === 'skipped' ? ' You skipped this one, but you can still send it.' : '') + '</p>' +
        '<p>' + btn('ADD A FIGHTER', 'data-more') + '</p>' + (l.people.length ? l.people.map(function (p) {
          return '<div class="sd-row"><input type="checkbox" id="p' + p.id + '" data-person="' + p.id + '"' + (p.ticked ? ' checked' : '') + '>' + pic(p) + '<label class="sd-t" for="p' + p.id + '"><b>' + esc(p.name) + '</b><span>' +
            esc([p.added ? 'Added by staff' : '', p.missed ? 'Missed ' + many(p.missed, 'sign-up') : p.signup ? 'last signed up ' + p.signup : '', p.fight ? 'last fought ' + p.fight : 'no fight logged', p.opponent ? 'match: ' + p.opponent : ''].filter(Boolean).join(' · ')) + '</span></label>' +
            (l.kind === 'comeback' ? tag(p.days === null ? 'Never messaged' : 'Last DM ' + many(p.days, 'day') + ' ago') : '') + btn('SEE DM', 'data-see="' + p.id + '" aria-label="See the DM for ' + esc(p.name) + '"') + (p.added ? btn('REMOVE', 'data-drop="' + p.id + '" aria-label="Remove ' + esc(p.name) + '"') : '') + '</div>';
        }).join('') + '<div class="sd-end" style="margin-top:14px">' + btn('APPROVE AND SEND TO ' + on, 'data-send' + (on ? '' : ' disabled'), 'btn-gold') + (l.status === 'ready' ? btn('SKIP THIS TIME', 'data-skip') : '') + '</div>' : '<p>Nobody needs this DM right now.</p>'));
    }
    put(html);
  }

  // ==================== warnings ====================
  var D = null, view = 'suspended';
  function discipline(d) {
    D = d;
    var names = { suspended: 'Suspended', warned: 'Warned', away: 'Away', history: 'History' };
    function row(p, sub, more) { return '<div class="sd-row">' + pic(p) + '<div class="sd-t"><b>' + esc(p.name) + (p.here ? '' : ' (left)') + '</b><span>' + esc(sub) + '</span></div>' + more + '</div>'; }
    var rows = d[view].map(function (p) {
      var who = 'data-id="' + p.id + '" data-name="' + esc(p.name) + '" data-act=';
      if (view === 'suspended') return row(p, 'Until ' + moment(p.until), btn('LIFT SUSPENSION', who + '"lift"'));
      if (view === 'warned') return row(p, p.count + '/' + d.max + (p.reason ? ' · “' + p.reason + '”' : '') + ' · ' + p.by + ', ' + day(p.at), btn('REMOVE WARNING', who + '"unwarn"') + (p.here ? btn('WARN AGAIN', who + '"warn"') : ''));
      if (view === 'away') return row(p, 'Until ' + day(p.until) + (p.reason ? ' · ' + p.reason : ''), btn('MARK AS BACK', who + '"back"'));
      return row(p, p.what + (p.until ? ' until ' + day(p.until) : '') + (p.reason ? ' · “' + p.reason + '”' : '') + (p.by ? ' · ' + p.by : '') + ' · ' + day(p.at), '');
    });
    put('<div class="sd-end" style="margin-bottom:18px;justify-content:flex-start">' + btn('GIVE A WARNING', 'data-act="warn"', 'btn-gold') + btn('MARK SOMEONE AWAY', 'data-act="away"') + '</div><div class="sd-tabs">' + Object.keys(names).map(function (k) {
      return '<button type="button" data-view="' + k + '" aria-pressed="' + (k === view) + '">' + names[k] + (k === 'history' ? '' : ' · ' + d[k].length) + '</button>';
    }).join('') + '</div>' + box(names[view].toUpperCase(), rows.join('') || '<p class="muted">' + ({ suspended: 'Nobody is suspended.', warned: 'Nobody has a warning.', away: 'Nobody is away.', history: 'Nothing yet.' })[view] + '</p>'));
  }
  function act(what, id, name) {
    function send(body) { return P.post(API, Object.assign({ action: what, user: id }, body)); }
    if (what === 'lift') return ask('Lift ' + name + '\'s suspension?', '<p>They can sign up again straight away, and their warnings are cleared.</p>', 'LIFT IT', send);
    if (what === 'unwarn') return ask('Remove a warning from ' + name + '?', '<p>This takes off their newest one.</p>', 'REMOVE IT', send);
    if (what === 'back') return ask('Mark ' + name + ' as back?', '<p>Missed sign-ups count for them again.</p>', 'MARK AS BACK', send);
    var warn = what === 'warn', count = null;
    var d = ask((warn ? 'Warn ' : 'Mark ') + (name || 'a fighter') + (warn ? '' : ' away'), (id ? '' : finder('Who?')) + (warn ? '<p data-say role="status"></p>' : '<label class="sd-f">For how many days?<input class="ninput" name="days" inputmode="numeric" value="14"></label>') +
      '<label class="sd-f">Reason (optional)<input class="ninput" name="reason" maxlength="200" autocomplete="off"></label>' + (warn ? tick('dm', 'DM them about it') : ''), warn ? 'GIVE WARNING' : 'MARK AWAY', function (form) {
      if (!id) return 'Choose someone from the list.';
      if (warn) return count === null ? 'Still checking their warnings. Try again.' : send({ count: count, reason: form.reason.value, dm: form.dm.checked });
      return send({ days: form.days.value, reason: form.reason.value });
    });
    var form = d.querySelector('form');
    function look() {
      if (!warn) return;
      count = null;
      P.post(API, { action: 'count', user: id }).then(function (r) {
        var say = form.querySelector('[data-say]');
        if (!r.ok) { say.textContent = r.message; return; }
        if (r.suspended) { say.textContent = 'They\'re already suspended.'; return; }
        count = r.count;
        say.className = r.count + 1 >= D.max ? 'cb-warn' : 'muted';
        say.textContent = 'This will be warning ' + (r.count + 1) + '/' + D.max + '.' + (r.count + 1 >= D.max ? ' It also suspends them for ' + D.days + ' days and takes them off open sign-ups.' : '');
      });
    }
    if (id) look(); else {
      find(form, false, function (who) { id = who; look(); });
      form.querySelector('.sd-find').addEventListener('input', function () { id = null; count = null; });
    }
  }

  // ==================== loading and clicks ====================
  function load() {
    clearTimeout(timer);
    var q = '', card = root.id === 'eventdesk' && cardId();
    if (card) q = '?card=' + card + (S && S.id === card ? '&key=' + S.key : '');
    get(q).then(function (d) {
      if (root.id === 'eventdesk' && card !== cardId()) return;
      if (!d.ok) { if (!d.offline || !drawn) put('<p class="cb-warn">' + esc(d.message) + '</p>' + (card ? btn('ALL CARDS', 'data-open="0"') : '')); }
      else if (!d.same) (root.id === 'signupdms' ? dms : root.id === 'discipline' ? discipline : card ? desk : deskIndex)(d);
      // The card updates live, and so do sign-up DMs while they're going out.
      if (card && (d.ok || d.offline)) timer = setTimeout(live, 4000);
      else if (d.offline || (d.before && d.before.some(function (b) { return b.sending; }))) timer = setTimeout(live, 3000);
    });
  }
  function live() { if (document.hidden) timer = setTimeout(live, 4000); else load(); }
  root.addEventListener('submit', function (e) { e.preventDefault(); if (e.target.id === 'sd-send') preview(e.target); });
  root.addEventListener('change', function (e) {
    var id = e.target.getAttribute('data-person');
    if (id) { var l = L.lists[tab], p = l.people.filter(function (x) { return x.id === id; })[0]; p.ticked = e.target.checked; dms(L);
      P.post(API, { action: p.ticked ? 'tick' : 'untick', kind: l.kind, session: l.session, user: id }).then(function (r) { if (!r.ok) { P.toast(r.message, 'bad'); load(); } });
      var again = document.getElementById('p' + id); if (again) again.focus({ preventScroll: true }); }
    if (e.target.name === 'saved' && I) {
      var c = I.cards.filter(function (x) { return String(x.id) === e.target.value; })[0], k = c && root.querySelector('[name=kind][value=' + c.kind + ']');
      if (k) k.checked = true;
    }
  });
  root.addEventListener('click', function (e) {
    var t = e.target.closest('button'); if (!t) return;
    function v(n) { return t.getAttribute('data-' + n); }
    if (v('open') !== null) return open(Number(v('open')));
    if (v('do')) return deskDo(v('do'), Number(v('fight')));
    if (v('view')) { view = v('view'); return discipline(D); }
    if (v('act')) return act(v('act'), v('id'), v('name'));
    if (v('tab') !== null) { tab = Number(v('tab')); return dms(L); }
    var l = L && L.lists[tab];
    if (!l) return;
    var body = { kind: l.kind, session: l.session };
    if (v('see')) {
      t.disabled = true;
      return P.post(API, Object.assign({ action: 'preview', user: v('see') }, body)).then(function (r) {
        t.disabled = false;
        if (r.ok) ask('DM to ' + r.to, message(r.embed, r.buttons)); else P.toast(r.message, 'bad');
      });
    }
    if (v('drop')) {
      t.disabled = true;
      return P.post(API, Object.assign({ action: 'remove', user: v('drop') }, body)).then(function (r) { P.toast(r.message, r.ok ? 'ok' : 'bad'); load(); });
    }
    if (v('more') !== null) {
      var more = ask('Add a fighter', finder('Who?') + '<p class="muted">They go on this list only. Nothing is sent until you approve it.</p>', 'ADD', function (form) {
        if (!form.dataset.who) return 'Choose someone from the list.';
        return P.post(API, Object.assign({ action: 'add', user: form.dataset.who }, body));
      });
      find(more.querySelector('form'), false);
      return more.querySelector('.sd-find').focus();
    }
    if (v('send') !== null) {
      var chosen = l.people.filter(function (p) { return p.ticked; });
      return ask('Send this to ' + many(chosen.length, 'fighter') + '?', '<p>' + esc(chosen.map(function (p) { return p.name; }).join(', ')) + '</p><p class="muted">Each kind of DM can only be sent once per sign-up.</p>', 'SEND', function () {
        return P.post(API, Object.assign({ action: 'send', people: chosen.map(function (p) { return p.id; }) }, body)).then(function (r) { if (r.ok) r.after = function () { tab = L.lists.length; }; return r; });
      });
    }
    if (v('skip') !== null) return ask('Skip these DMs?', '<p>Nobody gets this one. You can still send it later while sign-ups are open.</p>', 'SKIP', function () { return P.post(API, Object.assign({ action: 'skip' }, body)); });
  });
  document.addEventListener('visibilitychange', function () { if (!document.hidden && timer) load(); });
  window.addEventListener('popstate', function () { S = null; load(); });
  P.onMe(load);
})();
"""


SITE_JS += EXTRA_JS
SITE_JS += NAV_JS
SITE_JS += ACCOUNT_JS
SITE_JS += V2_JS
SITE_JS += CARDS_JS
SITE_JS += COMMENTARY_JS
SITE_JS += OVERLAY_CTRL_JS
SITE_JS += LIVE_TAPE_JS
SITE_JS += CARDBUILDER_JS
SITE_JS += DESK_JS
SITE_CSS += V2_CSS
SITE_CSS += CARDS_CSS
SITE_CSS += OVERLAY_CSS
SITE_CSS += CARDBUILDER_CSS
SITE_CSS += DESK_CSS

# ============================================================
# THE LOOK (black, gold and steel)
#
# Loaded after every other style, so it sets how the whole site looks.
# Gold frames and plates mean champion, steel is everyone else.
# The rankings page keeps its own simpler look (no .mat on the body).
# The belt on the home page and champions' profiles is drawn by
# /assets/belt.js.
# ============================================================

LOOK_CSS = r"""
:root{--lea:url(/assets/grain.webp);--bru:url(/assets/brush.webp)}
/* calmer type: fewer spaced-out capitals, no ghost lettering */
.drift,.phero-mark,.fhero-mark,.hero-mark,.hero-grid,.cue{display:none!important}
.eyebrow,.eyebrow-grey,.num-l,.list-head,.sec-h,.champ-div,.card-sec,.card-slot,.corner-tag,.res-m,.res-w,.card-weight,.tl-when,.fcard-sub,.mbar-l,.ftable th,.evchip-l,.sb-spot,.belt-label,.res-note,.more,.tick-tag,.tick-chip,.tick-m,.badge,.fbadge,.def,.vs-s,.countdown span,.feature-stats,.corner-stats{letter-spacing:.045em!important}
.eyebrow,.eyebrow-grey{font-size:14px;font-weight:600;color:var(--muted)}
.eyebrow .dot{display:none}
.num-l,.list-head,.sec-h,.champ-div,.card-sec,.res-w,.card-weight,.fcard-sub,.ftable th{font-size:13px;font-weight:600;color:var(--muted)}
.feature .eyebrow,.card-slot.gold,.fbadge{color:var(--gold2)}
.phero-title,.fhero-name{background:none;color:var(--text);animation:fadeUp .7s var(--ease) both!important}
.phero{background:radial-gradient(90% 130% at 50% -50%,rgba(201,162,74,.10),transparent 62%)}
.phero-in{padding-top:58px;padding-bottom:34px;gap:10px}.phero-title{font-size:clamp(60px,8vw,112px);line-height:.88}
.block{padding:84px 0}#event{padding-top:84px;gap:40px}.bt{border-color:#17171B}
.dot{animation:none}.nlive{animation:none}
/* menu */
.nav-links{font-size:15px;letter-spacing:0;text-transform:none;gap:2px 30px}.nlink,.ndrop summary{position:relative}
.nlink[aria-current],.ndrop.is-current summary{box-shadow:none}
.nlink::after{content:"";position:absolute;left:0;right:0;bottom:4px;height:2px;background:var(--gold);transform:scaleX(0);transform-origin:left;transition:transform .35s var(--ease)}.nlink:hover::after,.nlink[aria-current]::after{transform:none}
.ndrop-menu{animation:mIn .28s var(--ease)}.nd-s{font-size:13px;letter-spacing:0}.nd-t{font-size:15px;letter-spacing:0}@keyframes mIn{from{opacity:0;transform:translateY(-8px)}}
.btn{border-radius:10px;letter-spacing:.01em;text-transform:none;font-size:15px}.btn-gold,.btn-gold-solid{background:linear-gradient(180deg,#E4C582,#C39A42);border-color:#D6B260;box-shadow:inset 0 1px 0 rgba(255,255,255,.35)}
.sbtn{display:flex;align-items:center;gap:10px;min-height:44px;padding:0 14px;border-radius:10px;border:1px solid var(--line2);background:var(--panel);color:var(--muted);font:500 15px Inter,sans-serif;cursor:pointer;margin-left:auto;transition:border-color .2s,color .2s}.sbtn:hover{border-color:#4A3D1E;color:var(--text)}.sbtn+*{margin-left:0!important}
.login{white-space:nowrap}
/* home: the belt */
.hero{min-height:min(880px,100svh);align-items:flex-end;background:radial-gradient(70% 55% at 50% 34%,rgba(201,162,74,.10),transparent 70%)}
.hero-glow{display:none}.beltc{position:absolute;left:0;right:0;top:78px;width:100%;height:calc(100% - 400px);min-height:280px;opacity:0;transition:opacity 1.1s}.beltc.ready{opacity:1}
.hero-in{padding:0 20px 46px;width:100%}.s-hero{display:none}.hero-name{margin:0;gap:10px}
.hero-big{font-size:clamp(58px,8.2vw,118px);letter-spacing:.02em;background:none;color:var(--text);animation:fadeUp .9s var(--ease) .25s both!important}.hero-sub{letter-spacing:.34em;margin-right:-.34em;font-size:clamp(13px,1.7vw,20px)}.hero-rule{display:none}
.bpick{display:flex;flex-wrap:wrap;justify-content:center;gap:0 4px;margin-bottom:22px}.bpick button{background:none;border:0;color:var(--dim);font:600 14px Inter,sans-serif;min-height:44px;padding:0 12px;cursor:pointer;position:relative;transition:color .2s}.bpick button:hover{color:var(--text)}.bpick [aria-pressed=true]{color:var(--gold2)}.bpick button::after{content:"";position:absolute;left:12px;right:12px;bottom:6px;height:2px;background:var(--gold);transform:scaleX(0);transition:transform .35s var(--ease)}.bpick [aria-pressed=true]::after{transform:none}
.hero-cta{display:flex;flex-wrap:wrap;gap:12px;justify-content:center;margin-top:26px}.hero-cta .chip{margin:0;background:none;border-color:#3A3A42;letter-spacing:.01em;text-transform:none;font-size:15px}
/* ticker, numbers */
.tick-live{background:none;color:var(--muted);letter-spacing:.04em;border-right:1px solid var(--line)}.tick-live .dot{background:var(--redc)}.ticker .tick-m{animation:none;border:0;padding:0}.tick-head-alt .tick-chip,.tick-chip{background:none;border:0;color:var(--gold2);padding:0}
.num{padding:36px 8px;gap:2px}.num-v{font-size:56px}
/* main event */
.vs::before{display:none}.vs-t{animation:none}.corner{padding:44px}.corner-av{width:104px;height:104px;font-size:36px}.corner-stats{font-size:14px}.corner-stats strong{font-size:34px}.versus{border-radius:14px}
.countdown>div{border:0;background:var(--panel2)}.countdown span{font-size:12px}
/* champions */
.champ-grid{grid-template-columns:repeat(4,1fr);gap:14px;margin-top:34px}
.champ{padding:0;gap:0;border-radius:12px;background:var(--panel);overflow:hidden;min-height:280px;border-color:var(--line2)}
.champ-div{order:2;padding:0 20px;color:var(--gold2);font-size:14px}.champ-who{display:contents}.champ-who .av{order:1;width:100%;height:150px;border:0;border-radius:0;box-shadow:none;font-size:74px;color:#4b3f25;background:radial-gradient(80% 120% at 50% 0%,#2a2212,#111114);margin-bottom:16px;transition:color .4s}.champ:hover .av{color:var(--gold)}
.champ-name{order:3;padding:2px 20px 0;font-size:32px}.champ-foot{order:4;margin:auto 20px 0;padding:12px 0 16px;font-size:14px}
.champ::after{content:"";position:absolute;left:0;right:0;top:0;height:3px;background:linear-gradient(90deg,#7d5d20,#f3dda6,#9a7428);transform:scaleX(0);transform-origin:left;transition:transform .5s var(--ease)}.champ:hover::after{transform:none}
/* rows */
.res{padding:17px 6px}.res .belt,.belt[title]{display:inline-block;padding:3px 9px;border:0;border-radius:5px;background:var(--gold);color:#14100a;font-size:12px;letter-spacing:.02em}.belt[title]:hover{transform:none;color:#14100a}
.res-m{font-size:14px;color:var(--text)}.res .loser{color:#85858f}.def{font-size:13px}.res-w{min-width:170px}
.row:hover{background:linear-gradient(90deg,rgba(201,162,74,.07),transparent 75%)}
.rank-row,.p4p-row{padding-top:12px;padding-bottom:12px}.rank-row .av{width:48px;height:48px;font-size:17px}.rank-n{color:var(--muted)}.rank-row:first-child .rank-n{color:var(--gold2)}.mv{font-size:14px}.rank-row .tab{font-size:15px;padding:0;min-height:0;letter-spacing:0;color:var(--muted)}
.rank-wrap{padding-top:40px}.feature{border-radius:14px;padding:34px 30px}.feature::after{animation:none;display:none}.feature .av-xl{width:150px;height:150px;font-size:52px}
.tabs{margin-top:16px;gap:0 24px;border:0}.tab{font-size:15px;letter-spacing:0;font-weight:600}.rank-row .tab{display:inline}
.fcard{border-radius:12px;padding:14px 16px}.fcard .av-md{width:60px;height:60px;font-size:22px}.badge{border-radius:5px;font-size:12px}.filters{flex-direction:row;flex-wrap:wrap;align-items:center;gap:12px}.search{flex:1 1 260px;border-radius:10px}.fchips{flex-basis:100%}.fchip{border-radius:8px;font-size:14px;letter-spacing:0}.fsec{padding-top:40px}
.rfilters{align-items:center}.av-xl,.av-hero{animation:none}
/* fighter */
.fhero-in{padding-top:54px;padding-bottom:44px}.fhero-name{font-size:clamp(68px,10vw,140px)}.av-hero{width:120px;height:120px;font-size:42px}.fbadge{border:0;background:none;padding:0;font-size:16px}.ftile{padding:30px 6px}.ftile-v{font-size:52px}.mbar-track{height:10px}
.fbelt{display:block;position:relative;width:100%;height:clamp(190px,27vw,350px);opacity:0;transition:opacity 1s}.fbelt.ready{opacity:1}.fbeltw{border-bottom:1px solid var(--line);background:radial-gradient(60% 90% at 50% 50%,rgba(201,162,74,.09),transparent 70%)}
/* motion: small, quick, once */
@keyframes reveal{from{opacity:0;transform:translateY(18px)}to{opacity:1;transform:none}}@keyframes fromLeft{from{opacity:0;transform:translateX(-36px)}to{opacity:1;transform:none}}@keyframes fromRight{from{opacity:0;transform:translateX(36px)}to{opacity:1;transform:none}}@keyframes riseScale{from{opacity:0;transform:translateY(22px)}to{opacity:1;transform:none}}@keyframes vsIn{from{opacity:0;transform:scale(1.3)}to{opacity:1;transform:none}}
@keyframes nameOut{to{opacity:0;transform:translateY(-30px)}}
.sov{position:fixed;inset:0;z-index:60;background:rgba(5,5,7,.8);backdrop-filter:blur(6px);padding:10vh 16px}.sov[hidden]{display:none}.sbx{max-width:620px;margin:auto;background:#121216;border:1px solid var(--line2);border-radius:14px;overflow:hidden;animation:mIn .25s var(--ease)}.sbx input{width:100%;min-height:62px;padding:0 20px;background:none;border:0;border-bottom:1px solid var(--line2);color:var(--text);font:500 18px Inter,sans-serif;outline:0}.sbx a{display:flex;justify-content:space-between;gap:14px;padding:13px 20px;color:var(--text);font-weight:600}.sbx a span{color:var(--muted);font-weight:400}.sbx a:hover,.sbx a:focus{background:rgba(201,162,74,.1)}.sbx div{max-height:52vh;overflow:auto}
@media(max-width:1080px){.nlink::after{display:none}.nlink,.ndrop summary{font-size:16px}.champ-grid{grid-template-columns:repeat(2,1fr)}.sbtn span{display:none}}
@media(max-width:700px){.block{padding:58px 0}#event{padding-top:58px}.nav-in{gap:8px}.brand>span:last-child{display:none}.hero{min-height:min(740px,calc(100svh - 20px))}.beltc{top:84px;height:250px;min-height:0;width:150%;left:-25%;right:auto}.hero-in{padding-bottom:30px}.bpick{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;width:calc(100% + 40px);margin:0 -20px 14px;padding:0 16px;justify-content:flex-start}.bpick button{white-space:nowrap}.hero-big{font-size:21vw}.hero-sub{letter-spacing:.2em;margin-right:0}.hero-cta{margin-top:20px}.hero-cta .btn{width:100%;justify-content:center}
.champ-grid{gap:10px}.champ{min-height:232px}.champ-who .av{height:104px;font-size:52px;margin-bottom:12px}.champ-name{font-size:25px;padding:2px 14px 0}.champ-div{padding:0 14px}.champ-foot{margin:auto 14px 0;flex-direction:column;padding:10px 0 12px}.rank-row .av,.p4p-row .av{display:grid}.rank-row .av{width:42px;height:42px}.rank-row .mv{width:30px}.corner{padding:26px 22px}.corner-av{width:76px;height:76px;font-size:26px}.res-w{min-width:0}.phero-in{padding-top:40px}.num{padding:24px 4px}.num-v{font-size:48px}.fbelt{width:140%;margin-left:-20%;height:220px}.fhero-in{gap:20px}.av-hero{width:92px;height:92px;font-size:32px}}
.fgrid{margin-top:18px}.ptabs{border-radius:10px}.ptabs a{letter-spacing:.01em;font-size:14px;border-radius:8px}
.nav-in>.login,.nav-in>.nav-burger{margin-left:0}
@media(max-width:700px){.hero{min-height:min(690px,calc(100svh - 20px))}.beltc{height:265px;top:88px}}
body:not(.has-slip) .slip{display:none}.has-slip .slip{animation:mIn .35s var(--ease)}
@media(max-width:700px){.hero-cta .chip{font-size:13px;white-space:nowrap;gap:6px;padding:0 10px}}

/* ===== materials: leather, brushed gold, brushed steel (every page but rankings) ===== */
:root{--oct:polygon(29.3% 0,70.7% 0,100% 29.3%,100% 70.7%,70.7% 100%,29.3% 100%,0 70.7%,0 29.3%);
--goldm:linear-gradient(103deg,#a87c30 0,#d2a954 16%,#f8e7b6 33%,#dcb765 47%,#b68937 63%,#e6c780 82%,#a2772b 100%);--steelm:linear-gradient(103deg,#3a3c43 0,#50525a 16%,#7d8089 33%,#565860 47%,#3c3e45 63%,#5d6068 82%,#34363c 100%);
--lift:inset 0 1px 0 rgba(255,255,255,.11),inset 0 -1px 0 rgba(0,0,0,.7),0 2px 2px rgba(0,0,0,.5),0 18px 34px -14px rgba(0,0,0,.95);--sunk:inset 0 2px 7px rgba(0,0,0,.85),0 1px 0 rgba(255,255,255,.07)}
.mat{background:#0a0a0c}
.mat main{background:radial-gradient(900px 620px at 50% 0,rgba(255,232,190,.055),transparent),repeating-linear-gradient(0deg,#0b0b0d 0 2px,#0a0a0c 2px 4px)}
.slab,.mat .event,.mat .sbfight,.mat .fcard,.mat .champ,.mat .tile,.mat .stile{background:var(--lea),linear-gradient(180deg,#232327,#151518 70%,#111113);background-size:170px,auto;border:1px solid #050506;box-shadow:var(--lift)}
.stitch{position:relative}.stitch::after{content:"";position:absolute;inset:10px;border:1.5px dashed rgba(201,162,74,.34);border-radius:9px;pointer-events:none}
.plate{display:inline-block;background:var(--bru),var(--steelm);background-size:420px 130px,auto;color:#f4f4f5;text-shadow:0 -1px 0 rgba(0,0,0,.8);border-radius:5px;box-shadow:inset 0 1px 0 rgba(255,255,255,.35),inset 0 -1px 0 rgba(0,0,0,.5),0 3px 7px rgba(0,0,0,.6)}
.plate.g{background:var(--bru),var(--goldm);background-size:420px 130px,auto;color:#1c1305;text-shadow:0 1px 0 rgba(255,241,205,.6)}
/* portraits sit in an eight-sided metal frame, like the belt's side plates */
.mat .av:not(.pod-av){border:0;border-radius:0;box-shadow:none;clip-path:var(--oct);background:var(--bru),var(--steelm);position:relative;z-index:0;isolation:isolate;color:#c9cad0;text-shadow:0 2px 2px #000,0 -1px 0 rgba(255,255,255,.25)}
.mat .av:not(.pod-av)::before{content:"";position:absolute;inset:5%;clip-path:var(--oct);z-index:-1;background:var(--lea),radial-gradient(75% 70% at 50% 18%,#48484f,#1a1a1d 70%,#0e0e10);background-size:120px,auto}
.mat .av.gd{background:var(--bru),var(--goldm)!important;color:#e7c67c}
.mat .av img{position:absolute;inset:5%;width:90%;height:90%;clip-path:var(--oct)}
.mat .btn-gold,.mat .btn-gold-solid{background:var(--bru),var(--goldm);background-size:420px 130px,auto;color:#1c1305;text-shadow:0 1px 0 rgba(255,241,205,.5);border:0;box-shadow:inset 0 1px 0 rgba(255,255,255,.5),0 4px 0 #5e4418,0 12px 20px -6px rgba(0,0,0,.9);border-radius:8px}
.mat .btn-gold:hover{transform:translateY(-1px);filter:brightness(1.07);color:#1c1305}.mat .btn-gold:active{transform:translateY(3px);box-shadow:inset 0 1px 0 rgba(255,255,255,.4),0 1px 0 #5e4418}
.mat .btn-ghost,.mat .hero-cta .chip,.mat .sbtn{background:var(--lea),linear-gradient(180deg,#2b2b30,#19191c);background-size:170px,auto;border:1px solid #060607;box-shadow:inset 0 1px 0 rgba(255,255,255,.13),0 3px 0 #060607,0 9px 16px -6px #000;border-radius:8px;color:var(--text)}.mat .btn-ghost:active{transform:translateY(2px);box-shadow:inset 0 1px 0 rgba(255,255,255,.1)}
.mat .h-xl,.mat .h-l,.mat .h-m,.mat .phero-title,.mat .fhero-name,.mat .hero-big{text-shadow:0 1px 0 #b9b6ae,0 2px 0 #807d76,0 3px 0 #4b4944,0 7px 12px rgba(0,0,0,.85)}
.mat .bt{border:0}.mat .phero{border:0;background:radial-gradient(75% 130% at 22% 0,rgba(255,236,196,.10),transparent 62%)}
/* home */
.mat .hero{background:radial-gradient(55% 48% at 50% 36%,rgba(255,226,165,.17),transparent 72%),linear-gradient(180deg,transparent 60%,#08080A)}
.mat .beltc{filter:drop-shadow(0 26px 24px rgba(0,0,0,.85))}
.mat .ticker{background:#0c0c0e;box-shadow:var(--sunk);border:0}.mat .tick-live{background:#0c0c0e}
.mat .nums{border:0;gap:12px;padding:34px 0 0}.mat .num{align-items:center;padding:22px 8px 18px;border-radius:8px;background:rgba(0,0,0,.45);box-shadow:var(--sunk)}
.mat .block{padding:64px 0}.mat #event{padding-top:78px}.mat .countdown>div{background:var(--bru),var(--steelm);background-size:420px 130px,auto;border-radius:6px;box-shadow:inset 0 1px 0 rgba(255,255,255,.3),0 6px 12px rgba(0,0,0,.6);text-shadow:0 -1px 0 #000}.mat .countdown span{color:#d4d5da}
/* tale of the tape */
.tape{display:grid;grid-template-columns:1fr minmax(330px,420px) 1fr;align-items:center;gap:10px;border-radius:14px;padding:46px 40px;overflow:hidden;background:radial-gradient(38% 90% at 50% 40%,rgba(255,226,165,.11),transparent),var(--lea),linear-gradient(180deg,#26262b,#131316);background-size:auto,170px,auto}
.tp{display:flex;flex-direction:column;align-items:center;text-align:center;gap:16px;color:var(--text);position:relative;z-index:1}.tp:hover{color:var(--text)}.mat .tp .av{width:210px;height:210px;font-size:84px;transition:scale .5s var(--ease)}.tp:hover .av{scale:1.04}.tp .ph{filter:drop-shadow(0 18px 18px rgba(0,0,0,.8))}
.tp .plate{margin-top:-38px;position:relative;z-index:2;padding:5px 16px;font-weight:700;font-size:14px}.tp-n{font-size:clamp(38px,4.4vw,58px);line-height:.88;text-transform:uppercase;text-shadow:0 2px 0 #55524c,0 6px 10px #000}
.tp-m{position:relative;z-index:1}.vsm{display:grid;place-items:center;width:92px;height:92px;margin:0 auto 20px;clip-path:var(--oct);background:var(--bru),var(--goldm);position:relative;isolation:isolate;font:800 38px var(--d);color:#e7c67c;text-shadow:0 2px 2px #000}.vsm::before{content:"";position:absolute;inset:7%;clip-path:var(--oct);background:#141416;z-index:-1}
.tr{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:14px;padding:11px 18px;border-radius:7px;background:rgba(0,0,0,.42);box-shadow:var(--sunk);margin-top:8px}.tr b{font:800 32px/1 var(--d);font-variant-numeric:tabular-nums}.tr b:last-child{text-align:right}.tr span{color:var(--muted);font-size:14px;font-weight:600}.tr b.hi{color:var(--gold2)}
/* fight card */
.mat .card-list .list{border:0;gap:10px}.mat .card-sec{border:0;padding:22px 2px 4px;font-size:15px;color:var(--text)}
.bout{list-style:none;display:grid;grid-template-columns:120px 1fr 44px 1fr 150px;align-items:center;gap:12px;padding:12px 22px;border-radius:10px;transition:translate .3s var(--ease)}.bout:hover{translate:0 -3px}.bout .f{display:flex;align-items:center;gap:14px;color:var(--text);font:700 25px/1 var(--d)}.bout .f:hover{color:var(--gold2)}.bout .f.l{justify-content:flex-end;text-align:right}.mat .bout .av{width:58px;height:58px;font-size:20px}.bout small{display:block;font:600 13px Inter,sans-serif;color:var(--muted);margin-top:5px}.bout .v{color:var(--dim);font:700 17px var(--d);text-align:center}.bout .w{text-align:right;color:var(--muted);font-size:14px}.bout .s{color:var(--muted);font-size:14px;font-weight:600}.bout.main{padding:20px 22px}.bout.main .s{color:var(--gold2)}.mat .bout.main .av{width:78px;height:78px;font-size:27px}.bout.main .f{font-size:32px}
/* fighter cards: portrait, then an engraved nameplate */
.mat .champ-grid,.mat .fgrid{perspective:1300px}.mat .champ,.mat .fcard{display:grid;grid-template-columns:1fr auto;align-items:center;gap:0 8px;padding:22px 16px 16px;border-radius:12px;min-height:0;transition:rotate .25s ease-out,translate .35s var(--ease);will-change:rotate}.mat .champ:hover,.mat .fcard:hover{transform:none;translate:0 -5px;background:var(--lea),linear-gradient(180deg,#2c2c31,#17171a 70%,#131315);background-size:170px,auto}
.mat .champ-who{display:contents}.mat .champ .av,.mat .fcard .av{grid-column:1/-1;justify-self:center;width:138px;height:138px;font-size:54px;margin:0 0 -14px;order:1}.mat .champ:hover .av{color:#f6dca0}
.mat .champ-name,.mat .fcard-name{order:2;grid-column:1/-1;display:block;text-align:center;padding:11px 12px 9px;border-radius:5px;font-size:26px;line-height:1;position:relative;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;background:var(--bru),radial-gradient(circle at 9px 50%,#111 0 2px,transparent 2.6px),radial-gradient(circle at calc(100% - 9px) 50%,#111 0 2px,transparent 2.6px),var(--steelm);background-size:420px 130px,auto,auto,auto;color:#f4f4f5;text-shadow:0 -1px 0 rgba(0,0,0,.85);box-shadow:inset 0 1px 0 rgba(255,255,255,.35),inset 0 -1px 0 rgba(0,0,0,.5),0 5px 10px rgba(0,0,0,.65)}
.mat .champ-name,.mat .fcard.gd .fcard-name{background:var(--bru),radial-gradient(circle at 9px 50%,#4a3510 0 2px,transparent 2.6px),radial-gradient(circle at calc(100% - 9px) 50%,#4a3510 0 2px,transparent 2.6px),var(--goldm);background-size:420px 130px,auto,auto,auto;color:#1c1305!important;text-shadow:0 1px 0 rgba(255,241,205,.6)}
.mat .champ-div{order:3;grid-column:1/-1;text-align:center;padding:13px 0 0;color:var(--text)}.mat .champ-foot{order:4;grid-column:1/-1;margin:10px 0 0;padding:10px 0 0;border-top:1px solid #000;box-shadow:0 -1px 0 rgba(255,255,255,.07) inset}.mat .champ::after{display:none}
.mat .fgrid{grid-template-columns:repeat(auto-fill,minmax(230px,1fr));gap:16px}.mat .fcard-t,.mat .fcard-r{display:contents}.mat .fcard-sub{order:3;padding-top:13px;font-size:13px}.mat .fcard-rec{order:4;padding-top:10px;font-size:24px}.mat .fcard .badge{order:5;grid-column:1/-1;justify-self:center;margin-top:8px}.mat .fcard .av{width:118px;height:118px;font-size:44px}.mat .badge{border:0;padding:0;background:none;color:var(--gold2);font-size:14px;letter-spacing:0!important}.mat .fcard-streak{order:6;grid-column:1/-1;text-align:center}
.mat .search,.mat .rfilters input[type=search],.mat .rfilters select{background:#0b0b0d;border:1px solid #000;box-shadow:var(--sunk);border-radius:8px}.mat .fchip{background:linear-gradient(180deg,#29292e,#1a1a1d);border:1px solid #060607;box-shadow:inset 0 1px 0 rgba(255,255,255,.1),0 2px 0 #060607;color:#cfcfd5}.mat .fchip[aria-pressed=true]{background:var(--bru),var(--goldm);color:#1c1305;box-shadow:inset 0 2px 4px rgba(60,38,0,.5)}
/* results */
.mat .list{border:0}.mat .split-main .list,.mat .split-side .list{border-radius:12px;padding:8px 18px;background:var(--lea),linear-gradient(180deg,#232327,#141417);background-size:170px,auto;border:1px solid #050506;box-shadow:var(--lift)}
.mat .row{border-bottom:1px solid rgba(0,0,0,.75);box-shadow:0 1px 0 rgba(255,255,255,.055)}.mat .list>.row:last-child{border:0;box-shadow:none}
.mat .res{flex-wrap:nowrap;gap:16px;padding:13px 4px}.mat .res>.av{width:56px;height:56px;font-size:20px}.mat .res-who{display:block;flex:1;font-size:25px;line-height:1.05}.mat .res-who .def{margin-right:5px}.lo{display:block;margin-top:5px;font:500 15px Inter,sans-serif}.lo a{color:#a0a0a9!important}.how{min-width:132px;text-align:center;padding:7px 12px;font-size:14px;font-weight:700}.mat .res-w{min-width:140px;font-size:14px}
.mat .res-note{margin:0;border:0;padding:0 4px 14px 76px;box-shadow:0 1px 0 rgba(255,255,255,.055);border-bottom:1px solid rgba(0,0,0,.75);color:var(--gold2)}.mat .res:has(+.res-note){border:0;box-shadow:none;padding-bottom:6px}
.mat .event{border-radius:14px;padding:38px 36px 26px;margin:0 0 34px}.mat .event .sec-h{margin:26px 0 2px;font-size:15px;color:var(--text)}.pg-results .phero-in{padding-bottom:30px}.mat .rfilters .btn{min-height:44px}
.mat .p4p-row:first-child{background:none}.mat .p4p-rank{color:#9a9aa3}
/* title history */
.mat .tl{gap:14px}.mat .tl-line{display:none}.mat .tl-item{padding:24px 22px;border-radius:12px;gap:8px;background:var(--lea),linear-gradient(180deg,#232327,#141417);background-size:170px,auto;border:1px solid #050506;box-shadow:var(--lift)}.mat .tl-dot{width:44px;height:44px;border:0;border-radius:0;clip-path:var(--oct);background:var(--bru),var(--goldm)}
/* fighter */
.mat .fhero{border:0;background:radial-gradient(50% 80% at 20% 30%,rgba(255,226,165,.15),transparent 70%)}.mat .fhero-main{display:grid;grid-template-columns:auto 1fr;gap:12px 40px;align-items:center}.mat .fhero-top{grid-row:1/9;align-self:center;flex-direction:column;gap:0;filter:drop-shadow(0 24px 22px rgba(0,0,0,.85))}.mat .av-hero{width:290px!important;height:290px!important;font-size:112px!important}.mat .fbadge{background:var(--bru),var(--goldm);background-size:420px 130px,auto;color:#1c1305;text-shadow:0 1px 0 rgba(255,241,205,.6);padding:9px 18px;border-radius:5px;margin-top:-34px;position:relative;z-index:2;box-shadow:inset 0 1px 0 rgba(255,255,255,.5),0 6px 12px rgba(0,0,0,.7);font-size:15px}.mat .fhero-main>*{min-width:0}.mat .fhero-main .btns{margin:6px 0 0}
.mat .fhero-rec{border-radius:12px;padding:24px 28px;align-self:center;background:rgba(0,0,0,.45);box-shadow:var(--sunk);align-items:center}.mat .fhero-record{font-size:clamp(64px,7vw,92px)}.mat .fbeltw{border:0;background:none}.mat .fbelt{filter:drop-shadow(0 22px 20px rgba(0,0,0,.85))}
.mat .tiles{border:0;gap:12px;padding-top:26px}.mat .ftile{align-items:center;padding:24px 8px 20px;border-radius:10px;background:var(--lea),linear-gradient(180deg,#26262b,#151518);background-size:170px,auto;box-shadow:var(--lift)}
.mat .mbars{max-width:none}.mat .mbar-track{height:20px;border-radius:10px;background:#09090b;box-shadow:var(--sunk);padding:3px}.mat .bar{border-radius:8px;box-shadow:inset 0 1px 1px rgba(255,255,255,.6),inset 0 -3px 4px rgba(0,0,0,.45)}.mat .bar-gold{background:var(--bru),var(--goldm)}.mat .bar-silver,.mat .bar-dim{background:var(--bru),linear-gradient(180deg,#b9bcc5,#73757e 60%,#4d4f57)}
.mat .pill{border:0;box-shadow:inset 0 1px 0 rgba(255,255,255,.25),0 2px 3px rgba(0,0,0,.6)}.mat .pill-w{background:linear-gradient(180deg,#e2c27a,#a87e30);color:#1c1305}.mat .pill-l{background:linear-gradient(180deg,#44454c,#2b2c31);color:#c9cad0}
/* sportsbook */
.mat .sbfight{border-radius:14px;padding:20px 26px 18px}.mat .sb-spot{font-size:14px;color:var(--muted);text-align:center}.mat .sb-grid{align-items:start;gap:26px}.mat .sb-side{grid-template-columns:auto 1fr;gap:10px 18px}.mat .sb-side.r{grid-template-columns:auto 1fr}.mat .sb-side .av{width:92px;height:92px;font-size:33px}.mat .sb-name{font-size:31px}.mat .sb-who .muted{font-size:15px}.mat .sb-vs{align-self:center;font-size:24px;color:var(--gold2)}
.mat .sb-price{grid-column:1/-1;max-width:none;display:grid;grid-template-columns:118px 1fr;gap:10px;direction:ltr;align-items:stretch}.mat .sb-methods{display:grid;grid-template-columns:repeat(3,1fr);gap:7px}
.mat .obtn{margin:0;border:1px solid #060607;border-radius:7px;background:var(--lea),linear-gradient(180deg,#34343a,#1d1d21);background-size:170px,auto;box-shadow:inset 0 1px 0 rgba(255,255,255,.15),0 3px 0 #060607;transition:translate .12s,filter .2s}.mat .obtn:hover{filter:brightness(1.2)}.mat .obtn:active,.mat .obtn.is-picked{translate:0 2px;box-shadow:inset 0 2px 5px rgba(0,0,0,.6)}.mat .obtn.is-picked{background:var(--bru),var(--goldm);color:#1c1305}.mat .odds{font-size:36px;color:var(--gold2);background:none;border:0;padding:0}.mat .is-picked .odds,.mat .is-picked b{color:#1c1305}.mat .obtn-m{display:flex;justify-content:space-between;align-items:center;min-height:38px;padding:4px 11px;font-size:13px;color:var(--muted);letter-spacing:0}.mat .sb-methods b{font-size:15px;color:var(--text)}.mat .evchip{border:0;background:rgba(0,0,0,.42);box-shadow:var(--sunk);border-radius:8px}.mat .evchip-l{font-size:13px;color:var(--muted)}.mat .sbmarket{padding:50px 0}.mat .sbfights{gap:18px}.mat .ptabs{background:#0b0b0d;border:0;box-shadow:var(--sunk)}.mat .ptabs a[aria-current]{background:var(--bru),var(--goldm);color:#1c1305}.mat .foot{background:#08080a}
@media(max-width:1080px){.mat .champ-grid{grid-template-columns:repeat(2,1fr)}}
@media(max-width:900px){.tape{grid-template-columns:1fr 1fr;padding:28px 12px 18px;gap:22px 8px}.tp-m{grid-column:1/-1;grid-row:2}.vsm{position:absolute;left:50%;top:-196px;width:56px;height:56px;margin-left:-28px;font-size:23px}.mat .tp .av{width:136px;height:136px;font-size:52px}.tp-n{font-size:33px}.tp .plate{font-size:13px;padding:4px 11px}
.bout,.bout.main{grid-template-columns:1fr 26px 1fr;padding:12px 10px;gap:8px 6px}.bout .s{grid-column:1/3;grid-row:1}.bout .w{grid-column:3;grid-row:1}.bout .f,.bout.main .f{flex-direction:column-reverse;justify-content:center!important;text-align:center!important;gap:8px;font-size:21px}.bout .f.r{flex-direction:column}.mat .bout .av,.mat .bout.main .av{width:66px;height:66px;font-size:23px}
.mat .fhero-main{grid-template-columns:1fr;justify-items:center;text-align:center}.mat .fhero-top{grid-row:auto}.mat .av-hero{width:210px!important;height:210px!important;font-size:80px!important}.mat .handle{align-self:center}.mat .lbchips,.mat .fhero-main .btns{justify-content:center}.mat .fhero-rec{flex:1}
.mat .sb-grid{gap:20px}.mat .sb-side,.mat .sb-side.r{grid-template-columns:auto 1fr}.mat .sb-side .av{width:72px;height:72px;font-size:26px}.mat .sb-price{grid-template-columns:96px 1fr}}
@media(max-width:700px){.mat .fgrid,.mat .champ-grid{grid-template-columns:1fr 1fr;gap:10px}.mat .champ,.mat .fcard{padding:16px 10px 12px}.mat .champ .av,.mat .fcard .av{width:96px;height:96px;font-size:36px;margin-bottom:-10px}.mat .champ-name,.mat .fcard-name{font-size:20px;padding:9px 12px 7px}.mat .champ-foot{flex-direction:column;align-items:center;gap:2px}.mat .fcard-sub,.mat .fcard-rec{grid-column:1/-1;text-align:center;padding-top:9px}.mat .fcard-rec{padding-top:3px}
.mat .nums{gap:8px}.mat .res{display:grid;grid-template-columns:auto 1fr auto;gap:4px 12px}.mat .res>.av{grid-row:1/3}.mat .res-who{grid-column:2;grid-row:1/3}.how{grid-column:3;min-width:0;font-size:13px;padding:6px 9px}.mat .res>.belt{grid-column:3;justify-self:end;grid-row:2}.mat .res-w{display:none}.mat .event{padding:24px 14px 14px;margin:0 -6px 22px}.mat .split-main .list,.mat .split-side .list{padding:6px 10px}.mat .sbfight{padding:16px 12px}.mat .sb-methods{grid-template-columns:repeat(2,1fr)}.mat .block{padding:46px 0}.stitch::after{inset:6px}.mat .tape{padding-left:8px;padding-right:8px}}

/* leather only on the big pieces: small parts stay smooth */
.mat .btn-ghost,.mat .hero-cta .chip,.mat .sbtn,.mat .obtn,.mat .bout,.mat .ftile,.mat .split-main .list,.mat .split-side .list{--lea:none}
.mat .muted,.mat .eyebrow,.mat .num-l,.mat .bpick button,.mat .res-w,.mat .bout .w,.mat .bout .s{color:#b4b4bd}.mat .bpick [aria-pressed=true],.mat .bout.main .s{color:var(--gold2)}
.mat .sb-tag{font:600 14px Inter,sans-serif;letter-spacing:0;margin-left:4px}.mat .handle,.mat .lbchips{justify-self:start}.mat .lbchip{background:rgba(0,0,0,.4);border:0;box-shadow:var(--sunk);font-size:13px}
.mat .fcard .badge{grid-column:1;justify-self:start;margin-top:4px}.mat .fcard-rec{grid-row:3/5;grid-column:2;align-self:center;font-size:28px}.mat .fcard-sub{grid-column:1}
.mat .ftabs button{letter-spacing:.02em;font-size:15px}
@media(max-width:900px){.mat .handle,.mat .lbchips{justify-self:center}}
@media(max-width:700px){.mat .block.event{padding:26px 14px 14px;margin:0 -8px 20px}.mat .fcard .badge,.mat .fcard-sub,.mat .fcard-rec{grid-column:1/-1;grid-row:auto;justify-self:center}.mat .fcard-rec{font-size:24px}}
/* blacker panels, faint grain, crisp metal edge */
.mat{--edge:linear-gradient(160deg,#6d6f78,#2c2d33 32%,#232429 68%,#54565e);--edgeg:linear-gradient(160deg,#f3dda2,#94702c 30%,#5f4719 66%,#d9b25c);--face:linear-gradient(180deg,#151518,#0c0c0e)}
.mat .slab,.mat .event,.mat .sbfight,.mat .fcard,.mat .champ,.mat .ftile,.mat .stile,.mat .tl-item,.mat .split-main .list,.mat .split-side .list,.mat .num,.mat .fhero-rec{border:1px solid transparent;background:var(--lea) padding-box,var(--face) padding-box,var(--edge) border-box;background-size:170px,auto,auto;box-shadow:inset 0 1px 0 rgba(255,255,255,.05),0 16px 30px -14px #000}
.mat .tape,.mat .champ,.mat .fcard.gd,.mat .bout.main,.mat .pg-x{background:var(--lea) padding-box,var(--face) padding-box,var(--edgeg) border-box;background-size:170px,auto,auto}
.mat .tape{border-width:1.5px;background:radial-gradient(38% 90% at 50% 40%,rgba(255,226,165,.08),transparent) padding-box,var(--lea) padding-box,var(--face) padding-box,var(--edgeg) border-box;background-size:auto,170px,auto,auto}
.mat .stitch::after{display:none}
.mat .num,.mat .fhero-rec,.mat .ftile{--lea:none}
.mat .fcard:hover{background:var(--lea) padding-box,linear-gradient(180deg,#1b1b1f,#101012) padding-box,linear-gradient(160deg,#c9ccd4,#5b5d66 40%,#8d9099) border-box;background-size:170px,auto,auto}
.mat .champ:hover,.mat .fcard.gd:hover{background:var(--lea) padding-box,linear-gradient(180deg,#1d1a14,#100f0d) padding-box,linear-gradient(160deg,#fff0c4,#c9a24a 40%,#f0d592) border-box;background-size:170px,auto,auto;box-shadow:0 18px 34px -14px #000,0 0 26px -6px rgba(226,194,122,.35)}
.mat .bout:hover{background:var(--face) padding-box,linear-gradient(160deg,#c9ccd4,#5b5d66 40%,#8d9099) border-box}.mat .bout.main:hover{background:var(--face) padding-box,linear-gradient(160deg,#fff0c4,#c9a24a 40%,#f0d592) border-box}
.mat .tr{background:#08080a;box-shadow:none;border:1px solid #26272c}
.mat .obtn{background:linear-gradient(180deg,#1f1f23,#141417);border:1px solid #3a3b42}.mat .obtn:hover{border-color:var(--gold)}.mat .obtn.is-picked{background:var(--bru),var(--goldm);border-color:#f2dba0}
.mat .btn-ghost,.mat .hero-cta .chip,.mat .sbtn,.mat .fchip{background:linear-gradient(180deg,#1c1c20,#121215);border:1px solid #3a3b42}.mat .btn-ghost:hover,.mat .hero-cta .chip:hover,.mat .sbtn:hover,.mat .fchip:hover{border-color:var(--gold)}.mat .fchip[aria-pressed=true]{background:var(--bru),var(--goldm);border-color:#f2dba0}
.mat .evchip,.mat .search,.mat .rfilters input[type=search],.mat .rfilters select{border:1px solid #2c2d33}

/* a champion's frame, the belt's stand-in, and everything that isn't on the pages above */
.hero.nobelt .s-hero{display:block}.hero.nobelt .beltc{display:none}.hero.nobelt{align-items:center}
.mat .fhero-main>*{grid-column:2}.mat .fhero-main>.fhero-top{grid-column:1}
@media(max-width:900px){.mat .fhero-main>*,.mat .fhero-main>.fhero-top{grid-column:1}}
.sbx h3{margin:0;padding:14px 20px 4px;font:600 13px Inter,sans-serif;color:var(--muted)}.sbx a.on{background:rgba(201,162,74,.14)}.sbx p{margin:0;padding:18px 20px;color:var(--muted)}
@media(prefers-reduced-motion:reduce){*:not(#_),*:not(#_)::before,*:not(#_)::after{animation:none!important;transition:none!important}}
"""

GRAIN_WEBP = ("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")
BRUSH_WEBP = ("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")

BELT_JS = r"""/* PFO belt: a height map drawn in 2D, lit as metal in WebGL */
function pfoBelt(cv, opt){
  const W=1800,H=760,calm=opt.calm,gl=cv.getContext('webgl',{alpha:true,premultipliedAlpha:true,antialias:true});
  if(!gl) return null;
  const F="'Barlow Condensed',Bahnschrift,'Arial Narrow',sans-serif",cx=W/2,cy=H/2;
  const mk=()=>{const c=document.createElement('canvas');c.width=W;c.height=H;const x=c.getContext('2d',{willReadFrequently:true});x.fillStyle=x.strokeStyle='#fff';x.textAlign='center';x.textBaseline='middle';return x};
  function plate(x,g){ // centre plate outline, g = grow
    x.beginPath();const a=345+g,b=335+g;
    for(let i=0;i<=360;i++){const t=i/360*Math.PI*2,s=Math.sin(t),c=Math.cos(t);
      const k=1+.045*Math.cos(t*8)+.05*Math.pow(Math.abs(s),14);
      const p=2.5,r=Math.pow(Math.pow(Math.abs(c),p)+Math.pow(Math.abs(s),p),-1/p)*k;x.lineTo(cx+a*r*c*.94,cy+b*r*s*.93)}x.closePath()}
  function side(x,sx,g){const w=112+g,h=168+g,px=cx+sx*560;x.beginPath();
    for(let i=0;i<=200;i++){const t=i/200*Math.PI*2,s=Math.sin(t),c=Math.cos(t),p=3.2,r=Math.pow(Math.pow(Math.abs(c),p)+Math.pow(Math.abs(s),p),-1/p)*(1+.03*Math.cos(t*4));x.lineTo(px+w*r*c,cy+h*r*s)}x.closePath()}
  function arc(x,txt,r,mid,size,sp,flip){x.font='700 '+size+'px '+F;const ws=[...txt].map(c=>x.measureText(c).width+sp),tot=ws.reduce((a,b)=>a+b,0);let a=mid+(flip?1:-1)*tot/2/r;
    [...txt].forEach((c,i)=>{const d=ws[i]/2/r*(flip?-1:1);a+=d;x.save();x.translate(cx+Math.cos(a)*r,cy-6+Math.sin(a)*r);x.rotate(a+(flip?-Math.PI/2:Math.PI/2));x.fillText(c,0,0);x.restore();a+=d})}
  function star(x,px,py,r){x.beginPath();for(let i=0;i<10;i++){const a=-Math.PI/2+i*Math.PI/5,q=i%2?r*.42:r;x.lineTo(px+Math.cos(a)*q,py+Math.sin(a)*q)}x.fill()}
  const px=x=>{const d=x.getImageData(0,0,W,H).data,o=new Float32Array(W*H);for(let i=0;i<o.length;i++)o[i]=d[i*4+3]/255;return o};
  function blur(a,r,n){let s=a,t=new Float32Array(a.length);const k=1/(2*r+1);for(let q=0;q<n;q++){
      for(let y=0;y<H;y++){let m=0,o=y*W;for(let i=-r;i<=r;i++)m+=s[o+Math.min(W-1,Math.max(0,i))];for(let x=0;x<W;x++){t[o+x]=m*k;m+=s[o+Math.min(W-1,x+r+1)]-s[o+Math.max(0,x-r)]}}
      const u=q?s:new Float32Array(a.length);
      for(let x=0;x<W;x++){let m=0;for(let i=-r;i<=r;i++)m+=t[Math.min(H-1,Math.max(0,i))*W+x];for(let y=0;y<H;y++){u[y*W+x]=m*k;m+=t[Math.min(H-1,y+r+1)*W+x]-t[Math.max(0,y-r)*W+x]}}s=u}return s}
  let base;
  function build(){
    const g=mk();plate(g,0);g.fill();side(g,-1,0);g.fill();side(g,1,0);g.fill();const gold=px(g);
    const l=mk();l.beginPath();l.moveTo(0,cy-118);l.bezierCurveTo(cx*.5,cy-128,cx*.6,cy-215,cx,cy-225);l.bezierCurveTo(cx*1.4,cy-215,cx*1.5,cy-128,W,cy-118);l.lineTo(W,cy+118);l.bezierCurveTo(cx*1.5,cy+128,cx*1.4,cy+215,cx,cy+225);l.bezierCurveTo(cx*.6,cy+215,cx*.5,cy+128,0,cy+118);l.fill();const strap=px(l);
    const r=mk();r.lineWidth=13;plate(r,-15);r.stroke();r.lineWidth=5;plate(r,-38);r.stroke();
    for(const s of [-1,1]){r.lineWidth=9;side(r,s,-12);r.stroke();r.lineWidth=3;side(r,s,-26);r.stroke()}
    r.lineWidth=12;r.beginPath();r.arc(cx,cy-6,196,0,7);r.stroke();r.lineWidth=5;r.beginPath();r.arc(cx,cy-6,262,Math.PI*.82,Math.PI*2.18);r.stroke();
    for(let i=0;i<64;i++){const a=i/64*Math.PI*2;r.beginPath();r.arc(cx+Math.cos(a)*180,cy-6+Math.sin(a)*180,4.6,0,7);r.fill()}
    r.font='800 222px '+F;r.letterSpacing='2px';r.fillText('PFO',cx,cy+2);r.letterSpacing='0px';
    const ik=mk();arc(ik,'PRESTIGE FIGHTING ORGANISATION',230,-Math.PI/2,39,5);star(r,cx,cy-118,20);star(r,cx-44,cy-108,11);star(r,cx+44,cy-108,11);
    for(const s of [-1,1]){const p=cx+s*560;r.lineWidth=6;r.beginPath();for(let i=0;i<8;i++){const a=Math.PI/8+i*Math.PI/4;r.lineTo(p+Math.cos(a)*68,cy+Math.sin(a)*68)}r.closePath();r.stroke();r.font='800 54px '+F;r.fillText('PFO',p,cy+2);star(r,p,cy-112,15);star(r,p,cy+112,15)}
    const f=mk();f.lineWidth=1.6;for(let i=0;i<150;i++){const a=i/150*Math.PI*2;f.beginPath();f.moveTo(cx+Math.cos(a)*266,cy-6+Math.sin(a)*266);f.lineTo(cx+Math.cos(a)*420,cy-6+Math.sin(a)*420);f.stroke()}
    for(const s of [-1,1])for(let i=0;i<60;i++){const a=i/60*Math.PI*2,p=cx+s*560;f.beginPath();f.moveTo(p+Math.cos(a)*78,cy+Math.sin(a)*78);f.lineTo(p+Math.cos(a)*190,cy+Math.sin(a)*190);f.stroke()}
    f.globalCompositeOperation='destination-in';const cl=mk();plate(cl,-46);cl.fill();side(cl,-1,-32);cl.fill();side(cl,1,-32);cl.fill();f.drawImage(cl.canvas,0,0);f.globalCompositeOperation='source-over';
    const e=mk();e.beginPath();e.arc(cx,cy-6,188,0,7);e.fill();for(const s of [-1,1]){e.beginPath();for(let i=0;i<8;i++){const a=Math.PI/8+i*Math.PI/4;e.lineTo(cx+s*560+Math.cos(a)*65,cy+Math.sin(a)*65)}e.fill()}
    const stitch=mk();stitch.setLineDash([13,9]);stitch.lineWidth=4;for(const m of [-1,1]){stitch.beginPath();stitch.moveTo(0,cy+m*100);stitch.bezierCurveTo(cx*.5,cy+m*110,cx*.6,cy+m*196,cx,cy+m*206);stitch.bezierCurveTo(cx*1.4,cy+m*196,cx*1.5,cy+m*110,W,cy+m*100);stitch.stroke()}
    base={gold,strap,ridge:px(r),fine:blur(px(f),1,2),en:px(e),ik:px(ik),st:blur(px(stitch),1,1),gb:blur(gold,7,2),sb:blur(strap,6,2),sh:blur(gold,16,2)};
  }
  const tex=gl.createTexture(),tex2=gl.createTexture();
  function name(nm,dv){
    if(!base)build();
    const b=mk(),t=mk(),k=mk();b.beginPath();const y=cy+232;b.roundRect(cx-256,y-56,512,112,16);b.fill();
    t.lineWidth=4;t.beginPath();t.roundRect(cx-245,y-45,490,90,10);t.stroke();let s=66;k.font='800 '+s+'px '+F;nm=nm.toUpperCase();while(k.measureText(nm).width> 452&&s>20){s-=2;k.font='800 '+s+'px '+F}k.fillText(nm,cx,y-11);k.font='700 25px '+F;k.letterSpacing='3px';k.fillText(dv.toUpperCase()+' CHAMPION',cx,y+30);
    const B=px(b),T=px(t),K=px(k),I=new Float32Array(W*H),Bb=blur(B,4,2),Rr=new Float32Array(W*H);
    for(let i=0;i<Rr.length;i++){Rr[i]=B[i]>.02?T[i]:base.ridge[i];I[i]=B[i]>.02?K[i]:base.ik[i]}const Ib=blur(I,1,2);const R=blur(Rr,2,2);
    const h=new Float32Array(W*H),o=new Uint8Array(W*H*4),o2=new Uint8Array(W*H*4);
    for(let i=0;i<h.length;i++){const gd=Math.max(base.gold[i],B[i]);h[i]=base.gb[i]*16+Bb[i]*9+R[i]*(8.5)+base.fine[i]*1.3*(1-B[i])-(base.en[i]*3*(1-base.ridge[i]))+base.sb[i]*9+base.st[i]*(1-gd)*2.6-Ib[i]*.9}
    for(let yy=1;yy<H-1;yy++)for(let x=1;x<W-1;x++){const i=yy*W+x,j=i*4,gd=Math.max(base.gold[i],B[i]);
      let nx=(h[i-1]-h[i+1])*.5,ny=(h[i-W]-h[i+W])*.5;const q=1/Math.sqrt(nx*nx+ny*ny+1);
      o[j]=(nx*q*.5+.5)*255;o[j+1]=(ny*q*.5+.5)*255;o[j+2]=gd*255;o[j+3]=255;
      o2[j]=Math.max(gd,base.strap[i])*255;o2[j+1]=Math.max(base.en[i]*(1-Math.min(1,R[i]*1.5))*(1-B[i]),I[i]*.96)*255;o2[j+2]=(gd>.5?B[i]:base.sh[i])*255;o2[j+3]=base.st[i]*(1-gd)*255}
    [[tex,o],[tex2,o2]].forEach(([t,d],k)=>{gl.activeTexture(gl.TEXTURE0+k);gl.bindTexture(gl.TEXTURE_2D,t);gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,W,H,0,gl.RGBA,gl.UNSIGNED_BYTE,d);for(const p of [gl.TEXTURE_WRAP_S,gl.TEXTURE_WRAP_T])gl.texParameteri(gl.TEXTURE_2D,p,gl.CLAMP_TO_EDGE);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR)});
  }
  const sh=(t,s)=>{const o=gl.createShader(t);gl.shaderSource(o,s);gl.compileShader(o);if(!gl.getShaderParameter(o,gl.COMPILE_STATUS))console.error(gl.getShaderInfoLog(o));return o},pr=gl.createProgram();
  gl.attachShader(pr,sh(gl.VERTEX_SHADER,'attribute vec2 p;varying vec2 u;void main(){u=vec2(p.x*.5+.5,.5-p.y*.5);gl_Position=vec4(p,0.,1.);}'));
  gl.attachShader(pr,sh(gl.FRAGMENT_SHADER,`precision highp float;varying vec2 u;uniform sampler2D a,b;uniform vec2 m,z;uniform float sw;
float hs(vec2 p){return fract(sin(dot(p,vec2(41.3,289.1)))*43758.5);}float ns(vec2 p){vec2 i=floor(p),f=fract(p);f=f*f*(3.-2.*f);return mix(mix(hs(i),hs(i+vec2(1,0)),f.x),mix(hs(i+vec2(0,1)),hs(i+1.),f.x),f.y);}
float box(vec2 r,vec2 c,vec2 s,float e){vec2 d=abs(r-c)-s;return (1.-smoothstep(-e,e,d.x))*(1.-smoothstep(-e,e,d.y));}
float env(vec3 r){vec2 q=r.xy-m*.55;float v=.13+.36*smoothstep(.9,-.9,q.y)+.10*q.x;v+=1.05*box(q,vec2(-.42,-.50),vec2(.30,.16),.16);v+=.55*box(q,vec2(.62,-.15),vec2(.10,.5),.14);v+=.30*box(q,vec2(-.1,.55),vec2(.7,.24),.16);v-=.07*box(q,vec2(.12,.12),vec2(.35,.14),.2);return v;}
void main(){vec2 uv=vec2(.5)+(u-.5)*z;vec4 t=texture2D(a,uv),k=texture2D(b,uv);vec2 P=uv*vec2(1800.,760.);
vec3 n=normalize(vec3((t.rg*2.-1.),.001));n.z=sqrt(max(0.,1.-min(1.,dot(t.rg*2.-1.,t.rg*2.-1.))));
float cv=(uv.x-.5)*.55;n=normalize(n+vec3(cv,(uv.y-.5)*.28,0.)+.012*vec3(ns(P*vec2(.9,.06))-.5,ns(P*.5)-.5,0.));
vec3 r=reflect(vec3(0.,0.,-1.),n);float e=env(r);float s=exp(-pow((uv.x+uv.y*.35-sw)*9.,2.));e+=s*.75*(.35+.65*n.z);
e=mix(e,.46+e*.35,k.b*step(.5,t.b));vec3 g=mix(vec3(.055,.030,.010),vec3(.55,.37,.13),smoothstep(.02,.34,e));g=mix(g,vec3(.93,.74,.38),smoothstep(.28,.72,e));g=mix(g,vec3(1.,.95,.80),smoothstep(.68,1.3,e));
g*=.72+.28*n.z;vec3 en=vec3(.018,.017,.019)+.10*pow(max(0.,e-.25),2.);g=mix(g,en,k.g);
float gr=ns(P*.16)*.5+ns(P*.34)*.35+ns(P*.8)*.15;float ll=.030+.035*gr+.12*max(0.,e-.2)*(.35+gr*.7)+s*.03;vec3 le=vec3(ll)*vec3(1.,.97,.93);le=mix(le,vec3(.40,.30,.15)*(.35+e),k.a*.85);le*=1.-.62*k.b;
vec3 c=mix(le,g,t.b);float al=k.r*smoothstep(0.,.13,uv.x)*smoothstep(1.,.87,uv.x);if(uv.x<0.||uv.x>1.||uv.y<0.||uv.y>1.)al=0.;gl_FragColor=vec4(pow(c,vec3(.88))*al,al);}`));
  gl.linkProgram(pr);gl.useProgram(pr);const bf=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,bf);gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,3,-1,-1,3]),gl.STATIC_DRAW);const at=gl.getAttribLocation(pr,'p');gl.enableVertexAttribArray(at);gl.vertexAttribPointer(at,2,gl.FLOAT,false,0,0);
  const U=n=>gl.getUniformLocation(pr,n),um=U('m'),us=U('sw'),uz=U('z');gl.uniform1i(U('a'),0);gl.uniform1i(U('b'),1);
  let mx=-.05,my=0,tx=-.05,ty=0,sw=calm?-2:-.5,on=true,raf=0,next=null,shown;
  function draw(){const d=Math.min(2,devicePixelRatio||1),w=Math.round(cv.clientWidth*d),h=Math.round(cv.clientHeight*d);if(!w||!h)return;if(cv.width!=w||cv.height!=h){cv.width=w;cv.height=h}gl.viewport(0,0,w,h);const ra=(w/h)/(W/H);gl.uniform2f(uz,ra,1);gl.uniform2f(um,mx,my);gl.uniform1f(us,sw);gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT);gl.drawArrays(gl.TRIANGLES,0,3)}
  let last=0;function tick(t){raf=0;const dt=Math.min(50,t-last||16);last=t;mx+=(tx-mx)*.06;my+=(ty-my)*.06;let busy=Math.abs(tx-mx)+Math.abs(ty-my)>.002;if(sw<1.9){sw+=dt*.0011;busy=true;if(next&&sw>.62){name(...next);next=null}}draw();if(busy&&on)raf=requestAnimationFrame(tick)}
  const go=()=>{if(!raf&&on){last=performance.now();raf=requestAnimationFrame(tick)}};
  new ResizeObserver(draw).observe(cv);new IntersectionObserver(e=>{on=e[0].isIntersecting;if(on)go()}).observe(cv);
  if(!calm){addEventListener('pointermove',e=>{if(e.pointerType!='mouse')return;tx=(e.clientX/innerWidth-.5)*1.1;ty=(e.clientY/innerHeight-.5)*.8;go()},{passive:true});addEventListener('scroll',()=>{ty=scrollY/innerHeight*.9;go()},{passive:true})}
  const ready=document.fonts&&document.fonts.load?Promise.race([Promise.all([document.fonts.load('800 50px "Barlow Condensed"'),document.fonts.load('700 50px "Barlow Condensed"')]),new Promise(r=>setTimeout(r,1500))]):Promise.resolve();
  ready.catch(()=>{}).then(()=>{name(opt.name,opt.div);shown=opt.name;cv.classList.add('ready');draw();calm||go()});
  return {set(n,d){if(n==shown)return;shown=n;if(calm){name(n,d);draw()}else{next=[n,d];sw=-.35;go()}}};
}
"""

LOOK_JS = r"""
(function () {
  var calm = matchMedia('(prefers-reduced-motion: reduce)').matches;
  // ---- the belt ----
  var c = document.getElementById('belt');
  if (c) {
    var picks = [].slice.call(document.querySelectorAll('.bpick button')), now = picks.filter(function (x) { return x.getAttribute('aria-pressed') === 'true'; })[0] || picks[0];
    if (now) now.parentNode.scrollLeft = now.offsetLeft - now.parentNode.offsetWidth / 2 + now.offsetWidth / 2;
    var noBelt = function () { var h = c.closest('.hero'); if (h) h.classList.add('nobelt'); else if (c.parentNode) c.parentNode.remove(); };
    var tag = document.createElement('script');
    tag.src = '/assets/belt.js?v=' + (document.querySelector('script[src*="site.js"]') || { src: '' }).src.split('v=')[1];
    tag.onerror = noBelt;
    tag.onload = function () {
      var belt = null;
      try { belt = pfoBelt(c, { name: c.dataset.n || now.dataset.n, div: c.dataset.d || now.dataset.d, calm: calm }); } catch (e) { console.error(e); }
      if (!belt) return noBelt();
      picks.forEach(function (p) {
        p.addEventListener('click', function () {
          picks.forEach(function (x) { x.setAttribute('aria-pressed', x === p); });
          belt.set(p.dataset.n, p.dataset.d);
        });
      });
      if (now) belt.set(document.querySelector('.bpick [aria-pressed=true]').dataset.n, document.querySelector('.bpick [aria-pressed=true]').dataset.d);
    };
    document.head.appendChild(tag);
  }
  // ---- cards tilt towards the mouse ----
  if (!calm && matchMedia('(hover:hover)').matches) {
    var last = null;
    document.addEventListener('pointermove', function (e) {
      var k = e.target.closest && e.target.closest('.mat .champ,.mat .fcard');
      if (last && last !== k) last.style.rotate = '';
      last = k;
      if (!k) return;
      var r = k.getBoundingClientRect(), x = (e.clientX - r.left) / r.width - .5, y = (e.clientY - r.top) / r.height - .5, m = Math.hypot(x, y);
      k.style.rotate = m < .03 ? '' : (-y / m) + ' ' + (x / m) + ' 0 ' + (m * 20) + 'deg';
    }, { passive: true });
  }
  // ---- search ----
  var button = document.querySelector('[data-search]');
  if (!button) return;
  var data = null, box = document.createElement('div'), sel = 0, back = null;
  box.className = 'sov'; box.hidden = true;
  box.innerHTML = '<div class="sbx" role="dialog" aria-modal="true" aria-label="Search PFO"><input type="search" aria-label="Search PFO" placeholder="Fighters, events, fights, pages" autocomplete="off" spellcheck="false"><div></div></div>';
  document.body.appendChild(box);
  var input = box.querySelector('input'), list = box.querySelector('.sbx div');
  var safe = function (t) { return String(t).replace(/[&<>"']/g, function (x) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[x]; }); };
  var plain = function (t) { return String(t).toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, ''); };
  function links() { return [].slice.call(list.querySelectorAll('a')); }
  function mark(i) {
    var all = links(); if (!all.length) return;
    sel = (i + all.length) % all.length;
    all.forEach(function (a, n) { a.classList.toggle('on', n === sel); });
    all[sel].scrollIntoView({ block: 'nearest' });
  }
  function draw() {
    if (!data) { list.innerHTML = '<p>Loading…</p>'; return; }
    var words = plain(input.value).split(/\s+/).filter(Boolean), out = '';
    data.forEach(function (group) {
      if (!words.length && group.key !== 'page') return;
      if (group.key === 'fight' && words.join('').length < 3) return;
      var hits = group.items.filter(function (x) { x.k = x.k || plain(x[0] + ' ' + x[1]); return words.every(function (w) { return x.k.indexOf(w) > -1; }); });
      if (words.length) hits.sort(function (a, b) { return (plain(b[0]).indexOf(words[0]) === 0) - (plain(a[0]).indexOf(words[0]) === 0); });
      if (hits.length) out += '<h3>' + safe(group.title) + '</h3>' + hits.slice(0, words.length ? 5 : 8).map(function (x) {
        return '<a href="' + safe(x[2]) + '">' + safe(x[0]) + '<span>' + safe(x[1]) + '</span></a>'; }).join('');
    });
    list.innerHTML = out || '<p>Nothing found. Try a fighter, an event or a division.</p>';
    mark(0);
  }
  function open() {
    back = document.activeElement; box.hidden = false; input.value = ''; draw(); input.focus();
    if (!data) fetch('/api/search').then(function (r) { return r.json(); }).then(function (d) { data = d.groups; draw(); })
      .catch(function () { list.innerHTML = '<p>Search couldn\'t load. Close it and try again.</p>'; });
  }
  function close() { if (box.hidden) return; box.hidden = true; if (back && back.focus) back.focus(); }
  button.addEventListener('click', open);
  input.addEventListener('input', draw);
  box.addEventListener('click', function (e) { if (e.target === box) close(); });
  box.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowDown') { e.preventDefault(); mark(sel + 1); }
    if (e.key === 'ArrowUp') { e.preventDefault(); mark(sel - 1); }
    if (e.key === 'Enter' && e.target === input) { var a = links()[sel]; if (a) location.href = a.href; }
    if (e.key === 'Tab') { e.preventDefault(); mark(sel + (e.shiftKey ? -1 : 1)); }
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') close();
    if (e.key === '/' && box.hidden && !e.ctrlKey && !e.metaKey && !/INPUT|SELECT|TEXTAREA/.test(e.target.tagName) && !e.target.isContentEditable) { e.preventDefault(); open(); }
  });
})();
"""

SITE_JS += LOOK_JS
SITE_CSS += LOOK_CSS


def render_search(ctx):
    """Everything the search box can find, as JSON. Built at most once a minute like the pages."""
    cache, fighters = {}, []
    for uid in all_fighter_ids(ctx):
        stats = stats_for(ctx, uid, cache)
        if not stats:
            continue
        name = fighter_name(ctx, uid)
        if name == "Former fighter":
            continue
        division = main_division(ctx, uid)
        rank = rank_label(rank_in(ctx, uid, division))
        fighters.append([name, " · ".join(x for x in (rank, division, ctx.stats_record(stats)) if x), fighter_url(uid)])
    fighters.sort(key=lambda row: row[0].casefold())
    events = [[name, "Event", event_url(name)] for name in ctx.recent_events(ctx.gid)]
    coming = next_event(ctx)
    if coming:
        events.insert(0, [coming["name"], "Next event", "/#event"])
    fights = []
    for fight in ctx.q("SELECT * FROM fights WHERE guild_id = ? ORDER BY id DESC LIMIT 1500", (ctx.gid,)):
        a, b = (clean_name(ctx, fight[side]) for side in ("winner_name", "loser_name"))
        word = "vs" if fight["method"] in ("DRAW", "NC") else "beat"
        fights.append([f"{a} {word} {b}", " · ".join(x for x in (method_plain(ctx, fight), fight["event"]) if x),
                       event_url(fight["event"]) if fight["event"] else fighter_url(fight["winner_id"]) or "/results"])
    teams = []
    try:
        for team in ctx.q("SELECT * FROM teams WHERE guild_id = ? AND disbanded_at IS NULL", (ctx.gid,)):
            teams.append([team["name"], "Team", f"/team/{team['id']}"])
    except Exception:
        pass
    pages = []
    for item in NAV:
        if isinstance(item[1], list):
            pages += [[text, sub, href] for _, href, text, sub in item[1]]
        elif item[0] != "home":
            pages.append([item[2], "Page", item[1]])
    divisions = [[weight, "Rankings", "/rankings?" + urlencode({"d": weight})] for weight in [*ctx.DIVISION_NAMES, ctx.P4P_WEIGHT]]
    groups = [("fighter", "Fighters", fighters), ("event", "Events", events), ("fight", "Fights", fights),
              ("division", "Divisions", divisions), ("team", "Teams", teams), ("page", "Pages", pages)]
    return json.dumps({"groups": [{"key": key, "title": title, "items": items} for key, title, items in groups if items]}, separators=(",", ":"))


# ============================================================
# LINK PREVIEW PICTURES  /og/<kind>/<ref>.png
#
# The picture Discord (and everyone else) shows under a PFO link:
# fighters, events (the winners once it's over), rankings, results,
# teams, sportsbook and the next card. Drawn when first asked for and
# again only when what it says has changed.
# ============================================================

OG_W, OG_H = 1200, 630
_og_cache = {}            # (kind, ref): (fingerprint, png)
_og_slots = None


def fight_on_now(ctx):
    """(event, a, b) for the fight that's on now, when a Live Card has started and isn't over. None otherwise."""
    notice = live_notice(ctx)
    if not notice or notice["kind"] != "live_card":
        return None
    raw = str(row_get(notice, "event_date", "") or "")
    gone = card_cancelled(ctx, notice)
    layout = [(a, b) for a, b, _ in ctx.notice_layout(notice) if frozenset((a, b)) not in gone]
    logged, _ = ctx.notice_fights(ctx.gid, notice)
    done = {frozenset((f["winner_id"], f["loser_id"])) for f in logged}
    if not done and not (raw.isdigit() and int(raw) <= time.time()):
        return None
    if raw.isdigit() and time.time() - int(raw) > 12 * 3600:
        return None                # never finished off: don't stay "live" for days
    left = [pair for pair in layout if frozenset(pair) not in done]
    return (row_get(notice, "event") or "Live Card", *left[-1]) if left else None


def win_streak(stats):
    text = (stats or {}).get("streak") or ""
    return int(text[1:]) if text[:1] == "W" and text[1:].isdigit() else 0


def fighter_line(ctx, user_id, stats):
    """'24-3, on an 11-fight win streak. Last fight: beat Marcus Vale by KO / TKO.'"""
    line = ctx.stats_record(stats)
    streak = win_streak(stats)
    if streak >= 2:
        line += f", on {'an' if streak in (8, 11, 18) else 'a'} {streak}-fight win streak"
    line += "."
    if stats["fights"]:
        fight = stats["fights"][-1]
        won = fight["winner_id"] == user_id
        other = clean_name(ctx, fight["loser_name"] if won else fight["winner_name"])
        if fight["method"] == "DRAW":
            line += f" Last fight: drew with {other}."
        elif fight["method"] == "NC":
            line += f" Last fight: no contest with {other}."
        else:
            how = {"KO/TKO": "KO / TKO", "SUB": "submission", "DEC": "decision"}.get(fight["method"], "")
            line += f" Last fight: {'beat' if won else 'lost to'} {other}{f' by {how}' if how else ''}."
    return line


def card_line(ctx, event):
    """'9 fights. Main event: Rafael Costa vs Kai Mercer for the Lightweight title.'"""
    bouts = event["bouts"]
    if not bouts:
        return ""
    a, b, weight = bouts[0] if event.get("main_first") else bouts[-1]
    title = rank_in(ctx, a, weight) == 0 or rank_in(ctx, b, weight) == 0
    return (f"{len(bouts)} fight{'s' if len(bouts) != 1 else ''}. Main event: {fighter_name(ctx, a)} vs {fighter_name(ctx, b)}"
            + (f" for the {weight} title." if title else "."))


def short_name(name):
    """'Joshua Van' -> 'Van'; 'Michael Chandler / Burn' -> 'Chandler / Burn'; 'Royval' -> 'Royval'."""
    parts = [part.split()[-1] for part in (name or "").split("/") if part.strip()]
    return " / ".join(parts) or (name or "")


def og_data(ctx, kind, ref):
    """What the picture says, or None if there's nothing to show."""
    if kind == "fighter":
        uid = int(ref) if str(ref).isdigit() else 0
        stats = stats_for(ctx, uid)
        if not stats or (not stats["fights"] and not ctx.get_user_rankings(ctx.gid, uid)):
            return None
        division = main_division(ctx, uid)
        rank = rank_in(ctx, uid, division) if division else None
        under = f"{division} champion" if rank == 0 else f"#{rank} {division}" if rank else division or ""
        streak = win_streak(stats)
        return {"kind": kind, "name": fighter_name(ctx, uid), "under": under, "record": ctx.stats_record(stats),
                "extra": f"{streak} wins in a row" if streak >= 3 else "", "ids": [uid], "gold": rank == 0}

    def coming(event):
        bouts = list(event["bouts"]) if event.get("main_first") else list(reversed(event["bouts"]))
        when = uk_time(event["when"]) if event.get("when") else None
        champs = champion_ids(ctx)
        return {"kind": "card", "title": event["name"], "side": f"{when:%A} {when.day} {when:%B}" if when else "",
                "a": fighter_name(ctx, bouts[0][0]), "b": fighter_name(ctx, bouts[0][1]), "ids": list(bouts[0][:2]),
                "golds": [bouts[0][0] in champs, bouts[0][1] in champs], "word": "vs", "count": len(bouts),
                "rest": [f"{short_name(fighter_name(ctx, a))} vs {short_name(fighter_name(ctx, b))}" for a, b, _ in bouts[1:]]}

    def finished(name):
        fights = ctx.event_fights(ctx.gid, name)
        if not fights:
            return None
        layout, title, _ = ctx.load_recap_layout(ctx.gid, name, fights)
        grouped = ctx.ordered_sections(layout)
        by_id = {f["id"]: f for f in fights}
        order = [by_id[i] for section in ctx.RECAP_SECTIONS for i in grouped.get(section, [])] or list(reversed(fights))
        main = order[0]

        def line(f, last=True):
            names = [clean_name(ctx, f["winner_name"]), clean_name(ctx, f["loser_name"])]
            names = [short_name(n) for n in names] if last else names
            return f"{names[0]} {'drew with' if f['method'] == 'DRAW' else 'vs' if f['method'] == 'NC' else 'beat'} {names[1]}"
        champs = champion_ids(ctx)
        return {"kind": "card", "title": title or name, "side": "Results", "a": clean_name(ctx, main["winner_name"]), "b": clean_name(ctx, main["loser_name"]),
                "ids": [main["winner_id"], main["loser_id"]], "golds": [main["winner_id"] in champs, main["loser_id"] in champs],
                "word": "drew with" if main["method"] == "DRAW" else "vs" if main["method"] == "NC" else "beat", "count": len(order),
                "won": main["method"] not in ("DRAW", "NC"), "rest": [line(f) for f in order[1:]]}

    if kind == "event":
        name = find_event(ctx, ref)
        if name:
            return finished(name)
        event = next_event(ctx)
        return coming(event) if event and event["bouts"] and ctx.event_key(event["name"]) == ctx.event_key(ref) else None
    if kind == "next":
        event = next_event(ctx)
        return coming(event) if event and event["bouts"] else None
    if kind != "page":
        return None
    if ref == "rankings":
        rows = ctx.get_division_rankings(ctx.gid, ctx.P4P_WEIGHT)[:5]
        return {"kind": "list", "title": "Rankings", "under": "Pound for pound", "ids": [rows[0]["discord_user_id"]] if rows else [], "gold": True,
                "rows": [[f"#{r['rank']}", fighter_name(ctx, r["discord_user_id"])] for r in rows]} if rows else None
    if ref == "results":
        events = ctx.recent_events(ctx.gid)
        return finished(events[0]) if events else None
    if ref == "teams":
        teams = sorted(((ctx.team_record(ctx.gid, t["id"]), t) for t in ctx.all_teams(ctx.gid)), key=lambda x: (x[0]["losses"] - x[0]["wins"], -x[0]["wins"]))[:5]
        return {"kind": "list", "title": "Teams", "under": "Best team records", "ids": [], "gold": True,
                "rows": [[f"{rec['wins']}-{rec['losses']}-{rec['draws']}", team["name"]] for rec, team in teams]} if teams else None
    if ref == "sportsbook":
        for market in ctx.q("SELECT * FROM bet_markets WHERE guild_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1", (ctx.gid,)):
            rows = []
            for bout in list(reversed(ctx.market_bouts(market["id"])))[:3]:
                if not bout["result"]:
                    odds = ctx.live_odds(bout)
                    rows += [[f"{odds['a']:.2f}", bout["name_a"]], [f"{odds['b']:.2f}", bout["name_b"]]]
            if rows:
                return {"kind": "list", "title": "Sportsbook", "under": market["event"], "ids": [], "gold": True, "rows": rows[:6]}
    return None


def og_path(ctx, kind, ref):
    """This page's picture with a version on the end, so Discord fetches a new one when it changes. None = use the logo."""
    try:
        data = og_data(ctx, kind, ref)
    except Exception:
        traceback.print_exc()
        return None
    if not data:
        return None
    return f"/og/{kind}/{quote(str(ref), safe='')}.png?v={og_print(data)}"


def og_print(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:10]


def draw_og(g, data, faces):
    """PNG bytes. `faces`: profile picture bytes (or None) for data['ids']."""
    import io
    from PIL import Image, ImageDraw, ImageFilter
    font = g["rank_font"]
    gold, text, muted = (226, 194, 122), (244, 244, 245), (161, 161, 170)

    image = Image.new("RGB", (OG_W, OG_H), (10, 10, 12))
    glow = Image.new("L", (OG_W, OG_H), 0)
    ImageDraw.Draw(glow).ellipse((620, -140, 1420, 660), fill=70)
    image.paste((201, 162, 74), (0, 0), glow.filter(ImageFilter.GaussianBlur(150)).point(lambda v: int(v * .55)))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, OG_W, 7), fill=(201, 162, 74))

    def fit(words, width, size, smallest=30):
        while size > smallest and draw.textlength(words, font=font("display", size)) > width:
            size -= 3
        chosen = font("display", size)
        if draw.textlength(words, font=chosen) > width:
            while len(words) > 2 and draw.textlength(words + "…", font=chosen) > width:
                words = words[:-1]
            words = words.rstrip() + "…"
        return words, chosen

    def write(x, y, words, width, size, fill=text, right=False):
        words, chosen = fit(str(words).upper(), width, size)
        draw.text((x, y), words, font=chosen, fill=fill, anchor="rs" if right else "ls")
        return draw.textlength(words, font=chosen)

    def octagon(x, y, size, name, face, is_gold):
        k, big = 3, size * 3
        cut = .293

        def shape(pad):
            a, b, c = pad, big - pad, (big - 2 * pad) * cut
            return [(a + c, a), (b - c, a), (b, a + c), (b, b - c), (b - c, b), (a + c, b), (a, b - c), (a, a + c)]
        rim = Image.new("RGB", (big, big))
        pen = ImageDraw.Draw(rim)
        ends = ((120, 86, 32), (248, 231, 182), (150, 110, 44)) if is_gold else ((58, 60, 67), (150, 153, 163), (52, 54, 60))
        for i in range(big):
            t = i / big
            c1, c2, u = (ends[0], ends[1], t / .4) if t < .4 else (ends[1], ends[2], (t - .4) / .6)
            pen.line((i, 0, i, big), fill=tuple(int(p + (q - p) * u) for p, q in zip(c1, c2)))
        outer, inner = Image.new("L", (big, big), 0), Image.new("L", (big, big), 0)
        ImageDraw.Draw(outer).polygon(shape(0), fill=255)
        ImageDraw.Draw(inner).polygon(shape(int(big * .045)), fill=255)
        photo = None
        if face:
            try:
                photo = Image.open(io.BytesIO(face)).convert("RGB").resize((big, big), Image.LANCZOS)
            except Exception:
                photo = None
        if photo is None:
            photo = Image.new("RGB", (big, big), (24, 24, 28))
            letters = initials(name)
            ImageDraw.Draw(photo).text((big / 2, big / 2), letters, font=font("display", int(big * .42)), fill=gold if is_gold else (205, 205, 212), anchor="mm")
        rim.paste(photo, (0, 0), inner)
        image.paste(rim.resize((size, size), Image.LANCZOS), (x, y), outer.resize((size, size), Image.LANCZOS))

    if data["kind"] == "fighter":
        octagon(752, 126, 378, data["name"], faces[0] if faces else None, data["gold"])
        write(64, 92, "PFO", 200, 54, gold)
        first, last = split_name(data["name"])
        lines = [x for x in (first, last) if x]
        size = min(fit(x.upper(), 640, 152)[1].size for x in lines)
        y = 236 if len(lines) > 1 else 300
        for words in lines:
            write(62, y, words, 640, size)
            y += int(size * .88)
        y = max(y - int(size * .88) + 74, 400)
        if data["under"]:
            write(64, y, data["under"], 640, 58, gold)
        width = write(64, 574, data["record"], 400, 104)
        if data["extra"]:
            write(64 + width + 30, 572, data["extra"], 640 - width - 30, 44, muted)

    elif data["kind"] == "card":
        side = write(OG_W - 60, 92, data["side"], 460, 50, text, right=True) if data["side"] else 0
        write(64, 92, data["title"], OG_W - 160 - side, 54, gold)
        ids = list(zip(data["ids"], data["golds"], faces or [None, None]))
        octagon(64, 132, 138, data["a"], ids[0][2], ids[0][1])
        octagon(64, 302, 138, data["b"], ids[1][2], ids[1][1])
        beaten = (133, 133, 143) if data.get("won") else text
        write(232, 242, data["a"], 900, 120)
        write(232, 296, data["word"], 400, 46, gold)
        write(232, 412, data["b"], 900, 120, beaten)
        draw.line((64, 470, OG_W - 60, 470), fill=(58, 58, 66), width=2)
        rest = data["rest"]
        shown = rest if len(rest) <= 4 else rest[:3] + [f"and {len(rest) - 3} more"]
        for i, words in enumerate(shown):
            write(64 + (i % 2) * 550, 526 + (i // 2) * 58, words, 510, 44, (205, 205, 212))

    else:
        write(64, 150, data["title"], 1070, 128)
        write(66, 212, data["under"], 1000, 50, gold)
        y = 300
        step = 56 if len(data["rows"]) > 5 else 62 if len(data["rows"]) > 4 else 72
        label = max([draw.textlength(row[0], font=font("display", 54)) for row in data["rows"]] or [0])
        for left, right in data["rows"]:
            write(66, y, left, 300, 54, gold)
            write(66 + label + 34, y, right, 620, 54)
            y += step
        if data["ids"]:
            octagon(806, 222, 320, data["rows"][0][1], faces[0] if faces else None, True)

    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


async def og_picture(g, guild, kind, ref):
    """PNG bytes, or None if there's no such picture."""
    global _og_slots
    data = await asyncio.to_thread(og_data, Ctx(g, guild), kind, ref)
    if not data:
        return None
    key, mark = (kind, str(ref)), og_print(data)
    hit = _og_cache.get(key)
    if hit and hit[0] == mark:
        return hit[1]
    if _og_slots is None:
        _og_slots = asyncio.Semaphore(2)
    async with _og_slots:
        hit = _og_cache.get(key)
        if hit and hit[0] == mark:
            return hit[1]
        faces = []
        for uid in data["ids"]:
            face, member = None, guild.get_member(uid) if uid else None
            try:
                if member is not None and getattr(member, "display_avatar", None):
                    face = await member.display_avatar.replace(size=512, static_format="png").read()
            except Exception:
                face = None
            faces.append(face)
        png = await asyncio.to_thread(draw_og, g, data, faces)
        if len(_og_cache) > 120:
            _og_cache.clear()
        _og_cache[key] = (mark, png)
        return png


# ============================================================
# HOW PFO WORKS  /how-pfo-works
# ============================================================

def render_how(ctx):
    rates = getattr(ctx, "PAY_DEFAULTS", {"show": 150, "win": 250, "finish": 100})
    days = ctx.MIN_MEMBER_DAYS
    suspended = "a week" if ctx.SUSPENSION_DAYS == 7 else f"{ctx.SUSPENSION_DAYS} days"
    steps = [
        ("Verify in the Discord", "This gives you the Fighter role."),
        ("Pick your UFC 6 fighter", "This is who you'll use in PFO. It also sets your weight class."),
        ("Sign up for a card", "Press Sign Up on the Discord post or here on the website when sign-ups open."),
        ("Check your DMs", "If you're picked, the bot sends you your opponent and your place on the card."),
        ("Check in and fight", "For Live Cards, press Check in in that DM before the card starts."),
    ]
    step_html = "".join(f'<li class="howstep slab rv"><span class="d plate g">{i}</span><div><h3 class="d">{esc(title)}</h3><p>{esc(text)}</p></div></li>'
                        for i, (title, text) in enumerate(steps, start=1))
    boxes = [
        ("Rankings", "Staff log every result and your record updates by itself. Each weight class has a champion and a top 15. "
                     "Beat someone ranked above you and you can take their spot.", "/rankings", "See the rankings"),
        ("Belts", "Win a title fight and the belt is yours until someone takes it from you.", "/titles", "See every champion"),
        ("Fight pay", f"{rates['show']} coins for turning up, {rates['win']} more for a win and {rates['finish']} more for a finish. A contract can change yours.", "/me", "See My PFO"),
        ("Coins", f"Everyone starts with {ctx.START_BALANCE:,}. You earn more by fighting, with a free spin every day and with weekly tasks. "
                  "Coins are only points and can't be cashed out.", "/shop", "See the shop"),
        ("Betting", f"Bet up to {ctx.MAX_BET} coins at a time on a card, or go head to head with another member. You can't bet on your own fight.", "/sportsbook", "See the odds"),
        ("Fantasy", f"Pick {ctx.FANTASY_TEAM_SIZE} fighters with a budget of {ctx.FANTASY_BUDGET}. They score when they do well, and your captain scores double.", "/fantasy", "Make a team"),
    ]
    box_html = "".join(f'<article class="howbox slab {stagger(i, 3)}"><h3 class="d">{esc(title)}</h3><p>{esc(text)}</p><a href="{href}">{esc(link)} →</a></article>'
                       for i, (title, text, href, link) in enumerate(boxes))
    body = page_hero("NEW HERE? START WITH THIS", "HOW PFO WORKS", "PFO",
                     '<p class="muted l-up howlead">PFO is a UFC 6 league run on Discord. Everything you need to go from joining to fighting for a belt.</p>') + f"""
<div class="wrap">
  <section class="block" aria-labelledby="how1"><h2 id="how1" class="d h-m rv">GETTING A FIGHT</h2><ol class="howsteps">{step_html}</ol></section>
  <section class="block bt" aria-labelledby="how2"><div class="howwarn slab rv"><h2 id="how2" class="d h-s">TURN UP FOR YOUR FIGHTS</h2>
    <p>Miss a booked fight and you get a warning. <b>{ctx.MAX_WARNINGS} warnings and you're suspended for {suspended}.</b> If you can't make it, tell staff as early as you can.</p></div></section>
  <section class="block bt" aria-labelledby="how3"><h2 id="how3" class="d h-m rv">ONCE YOU'RE IN</h2><div class="howgrid">{box_html}</div>
    <p class="note">New members: betting, the shop and some other things unlock after your first {days} days in the server.</p></section>
  <section class="block bt" aria-labelledby="how4"><h2 id="how4" class="d h-m rv">NEED HELP?</h2>
    <p class="muted howlead">Use <code>/help</code> in the Discord to see every command you can use, or ask any of the staff team.</p>
    <div class="btns"><a class="btn btn-gold" href="/staff">Meet the staff</a>{discord_button()}</div></section>
</div>"""
    return page(ctx, "How PFO works", "how", body, "How PFO works: getting a fight, rankings and belts, coins, betting and fantasy.")


# ============================================================
# SUGGESTION BOX: the form on the home page, and /suggestions (Helper+)
# ============================================================

IDEA_BOX = """
<section class="block bt ideabox" id="suggest" aria-labelledby="idea-h">
  <div><h2 id="idea-h" class="d h-m rv">GOT AN IDEA FOR PFO?</h2><p class="muted">Send it to the staff team. Other members won't see it.</p></div>
  <form class="slab ideaform" id="ideaform">
    <label for="ideatext">Your suggestion</label>
    <textarea id="ideatext" rows="4" maxlength="1000" required></textarea>
    <button class="btn btn-gold" type="submit">Send suggestion</button>
    <p class="muted" id="ideanote" role="status"></p>
  </form>
</section>"""


def render_ideas(ctx, viewer, query):
    names = ctx.IDEA_STATUSES
    shown = query.get("show") if query.get("show") in names else None
    counts = {row["status"]: row["n"] for row in ctx.q("SELECT status, COUNT(*) AS n FROM member_ideas WHERE guild_id = ? GROUP BY status", (ctx.gid,))}
    rows = ctx.q("SELECT * FROM member_ideas WHERE guild_id = ?" + (" AND status = ?" if shown else "") + " ORDER BY (status = 'new') DESC, id DESC LIMIT 300",
                 (ctx.gid, shown) if shown else (ctx.gid,))
    tabs = f'<a href="/suggestions"{"" if shown else " aria-current=page"}>All {sum(counts.values())}</a>' + "".join(
        f'<a href="/suggestions?show={key}"{" aria-current=page" if shown == key else ""}>{esc(label)} {counts.get(key, 0)}</a>' for key, label in names.items())
    items = ""
    for row in rows:
        options = "".join(f'<option value="{key}"{" selected" if key == row["status"] else ""}>{esc(label)}</option>' for key, label in names.items())
        items += (f'<article class="idea slab" data-idea="{row["id"]}"><p class="idea-t">{esc(row["text"])}</p><div class="idea-f">'
                  f'<span class="muted">{name_link(ctx, row["user_id"], player_name(ctx, row["user_id"]))} · {when_html(row["created_at"])} · '
                  f'{"Discord" if row["source"] == "discord" else "Website"}</span><span class="idea-b"><label class="vh" for="idea{row["id"]}">Status</label>'
                  f'<select id="idea{row["id"]}" data-idea-status>{options}</select><button type="button" class="btn btn-ghost btn-sm" data-idea-delete>Delete</button></span></div></article>')
    body = page_hero("STAFF · HELPER+", "SUGGESTIONS", "IDEAS", '<p class="muted l-up">Sent from the home page or with /suggest. Only staff can see these, and the person isn\'t told what you set.</p>') + \
        f'<div class="wrap"><section class="block"><nav class="ptabs ideatabs" aria-label="Show">{tabs}</nav><div class="ideas">{items or "<p class=muted>Nothing here yet.</p>"}</div></section></div>'
    return page(ctx, "Suggestions", "staff", body, "PFO staff: suggestions.")


# ============================================================
# CHAT ACTIVITY  /chat-activity (Head Moderator+)
# Counts only. What people said is never stored.
# ============================================================

def chat_activity(ctx, days=28):
    today = uk_time(time.time()).date()
    dates = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    first, before = dates[0].isoformat(), (dates[0] - timedelta(days=days)).isoformat()
    q, gid = ctx.q, ctx.gid
    started = q("SELECT MIN(day) AS d FROM chat_counts WHERE guild_id = ?", (gid,))[0]["d"]
    per_day = {r["day"]: (r["n"], r["people"]) for r in q("SELECT day, SUM(n) AS n, COUNT(DISTINCT user_id) AS people FROM chat_counts WHERE guild_id = ? AND day >= ? GROUP BY day", (gid, first))}
    hours = {r["hour"]: r["n"] for r in q("SELECT hour, SUM(n) AS n FROM chat_counts WHERE guild_id = ? AND day >= ? GROUP BY hour", (gid, first))}
    channels = [(r["channel_id"], r["n"]) for r in q("SELECT channel_id, SUM(n) AS n FROM chat_counts WHERE guild_id = ? AND day >= ? GROUP BY channel_id ORDER BY n DESC LIMIT 10", (gid, first))]
    people = [(r["user_id"], r["n"]) for r in q("SELECT user_id, SUM(n) AS n FROM chat_counts WHERE guild_id = ? AND day >= ? GROUP BY user_id ORDER BY n DESC", (gid, first))]
    was = q("SELECT COALESCE(SUM(n), 0) AS n, COUNT(DISTINCT user_id) AS people FROM chat_counts WHERE guild_id = ? AND day >= ? AND day < ?", (gid, before, first))[0]
    # New voices: their first counted message is in these days (not on the day counting began, when everyone is new).
    new = q("SELECT COUNT(*) AS n FROM (SELECT user_id, MIN(day) AS d FROM chat_counts WHERE guild_id = ? GROUP BY user_id HAVING d >= ? AND d > ?)", (gid, first, started or ""))[0]["n"]
    week_ago = (today - timedelta(days=7)).isoformat()
    quiet = [(r["user_id"], r["n"], r["last"]) for r in q("SELECT user_id, SUM(n) AS n, MAX(day) AS last FROM chat_counts WHERE guild_id = ? GROUP BY user_id "
                                                         "HAVING n >= 20 AND last < ? ORDER BY last DESC, n DESC LIMIT 20", (gid, week_ago)) if ctx.guild.get_member(r["user_id"])]
    events = {}
    for notice in q("SELECT * FROM card_notices WHERE guild_id = ? AND kind = 'live_card' ORDER BY id DESC LIMIT 30", (gid,)):
        raw = str(row_get(notice, "event_date", "") or "")
        if raw.isdigit():
            events[uk_time(int(raw)).date().isoformat()] = row_get(notice, "event") or "Live Card"
    return {"dates": dates, "days": per_day, "hours": hours, "channels": channels, "people": people, "was": was, "new": new, "quiet": quiet,
            "events": events, "started": started}


def render_chat_activity(ctx, viewer, query):
    data = chat_activity(ctx)
    total = sum(n for _, n in data["people"])

    def short(day):
        return f"{day.day} {day:%b}"

    def ago(now, before):
        if not before:
            return ""
        change = round((now - before) / before * 100)
        return f"{'Up' if change > 0 else 'Down'} {abs(change)}% on the 4 weeks before" if change else "Same as the 4 weeks before"

    top5 = round(sum(n for _, n in data["people"][:5]) / total * 100) if total else 0
    tiles = "".join(f'<div class="slab chtile"><span class="muted">{label}</span><b class="d">{value}</b><small class="muted">{note}</small></div>' for label, value, note in (
        ("Messages", f"{total:,}", ago(total, data["was"]["n"])),
        ("People who talked", f"{len(data['people']):,}", ago(len(data["people"]), data["was"]["people"])),
        ("First-time talkers", f"{data['new']:,}", "Said something for the first time"),
        ("From the busiest 5 people", f"{top5}%", "Lower means more people are joining in"),
    ))

    most = max([n for n, _ in data["days"].values()] or [0]) or 1
    bars, table = "", ""
    for i, day in enumerate(data["dates"]):
        n, people = data["days"].get(day.isoformat(), (0, 0))
        event = data["events"].get(day.isoformat())
        tip = f"{day:%a} {short(day)}: {n:,} message{'s' if n != 1 else ''} from {people} {'person' if people == 1 else 'people'}" + (f". {event}" if event else "")
        bars += (f'<span class="chb{" ev" if event else ""}" tabindex="0" data-tip="{esc(tip)}" aria-label="{esc(tip)}"><i style="height:{round(n / most * 100, 1)}%"></i>'
                 f'<em>{short(day) if (len(data["dates"]) - 1 - i) % 7 == 0 else ""}</em></span>')
        table = (f'<tr><td>{day:%a} {short(day)}</td><td class="r tab">{n:,}</td><td class="r tab">{people}</td><td>{esc(event or "")}</td></tr>') + table
    busiest = max(data["hours"].values() or [0]) or 1
    hour_bars = "".join(
        f'<span class="chb" tabindex="0" data-tip="{h:02d}:00 to {(h + 1) % 24:02d}:00: {data["hours"].get(h, 0):,} messages" aria-label="{h:02d}:00, {data["hours"].get(h, 0):,} messages">'
        f'<i style="height:{round(data["hours"].get(h, 0) / busiest * 100, 1)}%"></i><em>{f"{h:02d}" if h % 3 == 0 else ""}</em></span>' for h in range(24))

    def channel_name(cid):
        channel = ctx.guild.get_channel(cid)
        return f"#{channel.name}" if channel else "A deleted channel"
    top = data["channels"][0][1] if data["channels"] else 1
    channel_rows = "".join(f'<li><span>{esc(channel_name(cid))}</span><span class="chline"><i style="width:{round(n / top * 100, 1)}%"></i></span><b class="tab">{n:,}</b></li>' for cid, n in data["channels"])
    quiet = "".join(f'<tr><td>{name_link(ctx, uid, player_name(ctx, uid))}</td><td class="r tab">{n:,}</td><td>{esc(short(datetime.fromisoformat(last).date()))}</td></tr>' for uid, n, last in data["quiet"])
    legend = '<p class="chlegend"><span><i class="ev"></i>Live Card that day</span><span><i></i>Other days</span></p>' if any(d.isoformat() in data["events"] for d in data["dates"]) else ""
    since = ""
    if data["started"] and data["started"] > data["dates"][0].isoformat():
        since = f' Counting started on {short(datetime.fromisoformat(data["started"]).date())}, so the numbers are still filling up.'
    body = page_hero("STAFF · HEAD MODERATOR+", "CHAT ACTIVITY", "CHAT", f'<p class="muted l-up">The last 4 weeks. It only counts messages and never stores what people said.{esc(since)}</p>') + f"""
<div class="wrap chat-act">
  <section class="block"><div class="chtiles">{tiles}</div></section>
  <section class="block bt"><h2 class="d h-s">MESSAGES EACH DAY</h2>{legend}<div class="slab chart" role="group" aria-label="Messages each day">{bars}</div></section>
  <section class="block bt"><h2 class="d h-s">BUSIEST HOURS</h2><p class="muted">UK time, all 4 weeks added up.</p><div class="slab chart ch24" role="group" aria-label="Messages by hour">{hour_bars}</div></section>
  <div class="chtwo"><section class="block bt"><h2 class="d h-s">BUSIEST CHANNELS</h2>{f'<ol class="chchan">{channel_rows}</ol>' if channel_rows else '<p class="muted">Nothing counted yet.</p>'}</section>
  <section class="block bt"><h2 class="d h-s">GONE QUIET</h2><p class="muted">Used to talk, but nothing in the last 7 days.</p>
    {f'<div class="tscroll"><table class="ftable"><thead><tr><th scope="col">NAME</th><th scope="col" class="r">MESSAGES</th><th scope="col">LAST TALKED</th></tr></thead><tbody>{quiet}</tbody></table></div>' if quiet else '<p class="muted">Nobody right now.</p>'}</section></div>
  <section class="block bt"><details class="chdays"><summary>Every day as a table</summary><div class="tscroll"><table class="ftable"><thead><tr><th scope="col">DAY</th><th scope="col" class="r">MESSAGES</th><th scope="col" class="r">PEOPLE</th><th scope="col">EVENT</th></tr></thead><tbody>{table}</tbody></table></div></details></section>
</div>"""
    return page(ctx, "Chat activity", "staff", body, "PFO staff: chat activity.")


# ============================================================
# HEAD-TO-HEAD BETS on the sportsbook page
# ============================================================

def h2h_section(ctx, market):
    """Under each card's odds: open head-to-heads anyone can take, then the matched ones or the results."""
    if "h2h_rows" not in ctx.g:
        return ""
    try:
        bouts = {bout["position"]: bout for bout in ctx.market_bouts(market["id"])}
        is_open = ctx.market_is_open(market)
        rows = [row for row in ctx.h2h_rows(market["id"], "open", "matched", "done", "expired") if row["position"] in bouts]
    except Exception:
        traceback.print_exc()
        return ""
    if not is_open and not rows:
        return ""
    out = ""
    for row in rows:
        mine, theirs = ctx.h2h_sides(row, bouts[row["position"]])
        maker = esc(player_name(ctx, row["maker_id"]))
        if row["status"] == "open" and is_open:
            only = f'<small class="muted">Only for {esc(player_name(ctx, row["target_id"]))}</small>' if row["target_id"] else ""
            out += (f'<li class="duel"><span><b>{maker}</b> put {row["maker_stake"]:,} on <b>{esc(mine)}</b>{only}</span>'
                    f'<button type="button" class="btn btn-gold btn-sm" data-duel-take="{row["id"]}" data-maker="{row["maker_id"]}" data-only="{row["target_id"] or ""}" '
                    f'data-sure="Sure? You put in {row["taker_stake"]:,}">Back {esc(theirs)}: put in {row["taker_stake"]:,} to win {row["maker_stake"]:,}</button></li>')
        elif row["status"] == "matched":
            out += (f'<li class="duel"><span><b>{maker}</b> ({esc(mine)}) vs <b>{esc(player_name(ctx, row["taker_id"]))}</b> ({esc(theirs)})</span>'
                    f'<span class="muted">{row["maker_stake"] + row["taker_stake"]:,} in the pot</span></li>')
        elif not is_open:
            line = ctx.h2h_result_line(ctx.guild, row, bouts[row["position"]])
            if line:
                main, _, small = line.partition("\n-# ")
                out += f'<li class="duel"><span>{esc(main.replace("**", ""))}<small class="muted">{esc(small)}</small></span></li>'
    form = ""
    if is_open:
        picks = ""
        for bout in bouts.values():
            if not bout["result"]:
                odds = ctx.live_odds(bout)
                picks += "".join(f'<option value="{bout["position"]}:{side}" data-own="{odds[side]}" data-other="{odds[other]}">{esc(bout["name_" + side])} to beat {esc(bout["name_" + other])} ({odds[side]:.2f})</option>'
                                 for side, other in (("a", "b"), ("b", "a")))
        if picks:
            form = f"""<details class="duelnew"><summary class="btn btn-ghost btn-sm">Start a head-to-head</summary>
  <form class="duelform" data-duel-new="{market["id"]}"><label>Who wins?<select name="pick">{picks}</select></label>
  <label>Your stake<input name="stake" type="number" min="{ctx.MIN_BET}" max="{ctx.H2H_MAX_STAKE}" value="100" inputmode="numeric" required></label>
  <label>They put in<select name="kind"><option value="same">The same as me</option><option value="fair">An amount matched to the odds</option></select></label>
  <label>Who can take it?<input name="who" type="search" autocomplete="off" placeholder="Anyone, or type a name"><span class="dlg-results" data-duel-found></span></label>
  <p class="muted" data-duel-sum></p><button class="btn btn-gold btn-sm" type="submit">Post it</button></form></details>"""
    title = "HEAD-TO-HEAD BETS" if is_open or any(r["status"] == "matched" for r in rows) else "HEAD-TO-HEAD RESULTS"
    note = ("" if not is_open else '<p class="muted">Your coins against another member\'s. Whoever gets it right takes both stakes.</p>')
    return (f'<section class="duels slab" aria-label="Head-to-head bets"><div class="duels-h"><div><h3 class="d h-s">{title}</h3>{note}</div></div>'
            f'<ul class="duel-l">{out or "<li class=muted>None yet.</li>"}</ul>{form}</section>')


EXTRAS_CSS = r"""
/* the same border and depth on every other panel */
.mat .pbox,.mat .fan-box,.mat .awcard,.mat .shopitem,.mat .soc-compose,.mat .post,.mat .loginbox,.mat .lvbout,.mat .cb-side,.mat .cb-fight,.mat .cb-sizes,.mat .tmcard,.mat .reign,.mat .hof-card,.mat .lvtape,.mat .mybet,.mat .hp-card,.mat .staffcard{background:var(--lea),linear-gradient(180deg,#1f1f23,#141417 70%,#111113);background-size:170px,auto;border-color:#2b2b31;box-shadow:var(--lift)}
.mat .pbox,.mat .fan-box,.mat .awcard,.mat .shopitem,.mat .post,.mat .soc-compose{border-radius:14px}
.mat .shopitem.r-legendary{border-color:#7a6230}
.pbox-h{letter-spacing:.04em}.ptabs button{font:600 14px Inter,sans-serif;color:var(--muted);background:none;border:0;min-height:40px;padding:0 16px;border-radius:8px;cursor:pointer}.ptabs button[aria-selected=true]{background:var(--bru),var(--goldm);background-size:420px 130px,auto;color:#1c1305}
.mybets{margin-top:18px}.mat .recard{background:var(--lea),linear-gradient(180deg,#1f1f23,#141417 70%,#111113);background-size:170px,auto;border-color:#2b2b31;box-shadow:var(--lift);border-radius:14px}.recard-top>.av{display:grid;place-items:center}.slab{border-radius:14px;border:1px solid #2b2b31}.slab form,.slab.ideaform{min-width:0}
.cmp-big{color:#4a4a52}
/* how pfo works */
.howlead{max-width:62ch;font-size:17px;margin:6px 0 0}.howsteps{list-style:none;margin:26px 0 0;padding:0;display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(300px,1fr))}.howstep{display:flex;gap:16px;padding:20px}.howstep .plate{flex:none;width:44px;height:44px;display:grid;place-items:center;font-size:26px;border-radius:9px}.howstep h3,.howbox h3{margin:0;font-size:26px;line-height:1.05}.howstep p,.howbox p,.howwarn p{margin:6px 0 0;color:var(--muted);font-size:16px;line-height:1.55}.howwarn{padding:24px}.slab.howwarn{border-color:#7a6230}.howwarn b{color:var(--text)}.howgrid{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));margin-top:24px}.howbox{padding:22px;display:flex;flex-direction:column}.howbox a{margin-top:auto;padding-top:14px;color:var(--gold2);font-weight:600;font-size:15px}
/* suggestions */
.ideabox{display:grid;grid-template-columns:1fr 1.2fr;gap:28px 48px;align-items:start}.ideaform{padding:20px;display:flex;flex-direction:column;gap:10px;align-items:flex-start}.ideaform label{font-weight:600;font-size:15px}.ideaform textarea{width:100%;box-sizing:border-box;border:1px solid #2b2b31;border-radius:9px;background:#0b0b0d;color:var(--text);font:16px/1.5 Inter,sans-serif;padding:12px;resize:vertical}.ideaform p{margin:0}.ideaform p:empty{display:none}
.ideatabs{flex-wrap:wrap;width:auto;margin:0 0 20px}.ideas{display:grid;gap:12px}.idea{padding:18px 20px}.idea-t{margin:0 0 14px;font-size:16px;line-height:1.55;white-space:pre-wrap;overflow-wrap:anywhere}.idea-f{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;justify-content:space-between;font-size:14px}.idea-b{display:flex;gap:8px}.idea-b select,.duelform select,.duelform input{min-height:42px;border:1px solid #2b2b31;border-radius:9px;background:#0b0b0d;color:var(--text);font:15px Inter,sans-serif;padding:0 10px}
/* chat activity */
.chtiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}.chtile{padding:18px 20px;display:flex;flex-direction:column;gap:2px;font-size:15px}.chtile b{font-size:50px;line-height:1.05}.chat-act .block{padding:44px 0}.chart{display:flex;align-items:flex-end;gap:2px;height:240px;padding:26px 16px 34px;margin-top:16px}.chb{position:relative;flex:1;height:100%;display:flex;align-items:flex-end;min-width:0;outline:0}.chb i{display:block;width:100%;max-width:26px;margin:auto auto 0;background:#8b8e98;border-radius:4px 4px 0 0;min-height:1px}.chb.ev i,.chlegend .ev{background:#d2a954}.chb:hover i,.chb:focus-visible i{filter:brightness(1.3)}.chb em{position:absolute;top:100%;left:50%;transform:translateX(-50%);font:12px Inter,sans-serif;color:var(--muted);white-space:nowrap;margin-top:8px}.chb:hover::after,.chb:focus-visible::after{content:attr(data-tip);position:absolute;z-index:5;bottom:100%;left:50%;transform:translateX(-50%);width:max-content;max-width:210px;background:#000;border:1px solid #3a3a42;border-radius:8px;padding:8px 10px;font-size:13px;line-height:1.4;color:var(--text);pointer-events:none}.chb:nth-last-child(-n+5)::after{left:auto!important;right:0;transform:none!important}.chb:nth-child(-n+4)::after{left:0!important;transform:none!important}
.chlegend{display:flex;gap:20px;font-size:14px;color:var(--muted);margin:10px 0 0}.chlegend i{display:inline-block;width:11px;height:11px;border-radius:3px;background:#8b8e98;margin-right:8px}.chtwo{display:grid;grid-template-columns:1fr 1fr;gap:0 48px}.chchan{list-style:none;margin:18px 0 0;padding:0;display:grid;gap:12px}.chchan li{display:grid;grid-template-columns:minmax(0,150px) 1fr auto;gap:12px;align-items:center;font-size:15px}.chchan li>span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.chline{height:10px;background:#0b0b0d;border-radius:5px}.chline i{display:block;height:100%;background:#8b8e98;border-radius:5px}.chdays summary{cursor:pointer;min-height:44px;display:flex;align-items:center;font-weight:600}.tscroll{overflow-x:auto}
/* head-to-head bets */
.duels{margin:0 0 56px;padding:22px}.duels h3{margin:0}.duels-h p{margin:4px 0 0;font-size:15px}.duel-l{list-style:none;margin:16px 0;padding:0}.duel{display:flex;flex-wrap:wrap;gap:10px 18px;align-items:center;justify-content:space-between;padding:12px 0;border-top:1px solid #26262b;font-size:16px}.duel small{display:block;font-size:14px}.duel .btn{white-space:normal;text-align:left;height:auto;padding-top:9px;padding-bottom:9px}.duelnew summary{display:inline-flex;list-style:none;cursor:pointer}.duelnew summary::-webkit-details-marker{display:none}.duelform{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:14px;margin-top:18px;align-items:start}.duelform label{display:flex;flex-direction:column;gap:6px;font-size:14px;color:var(--muted);min-width:0}.duelform select,.duelform input{width:100%;box-sizing:border-box}.duelform p,.duelform>button{grid-column:1/-1;justify-self:start;margin:0}
@media(max-width:800px){.ideabox,.chtwo{grid-template-columns:1fr}.chart{height:200px;padding-left:8px;padding-right:8px;gap:1px}}
"""


EXTRAS_JS = r"""
(function () {
  var P = window.PFO; if (!P) return;
  function num(n) { return Number(n || 0).toLocaleString('en-GB'); }
  function login() { if (P.me && P.me.logged_in) return true; if (P.me && P.me.login) location.href = '/login?next=' + encodeURIComponent(location.pathname); else P.toast('Log in with Discord first.', 'bad'); return false; }
  // suggestion box
  var form = document.getElementById('ideaform');
  if (form) form.addEventListener('submit', function (e) {
    e.preventDefault();
    var box = document.getElementById('ideatext'), note = document.getElementById('ideanote'), b = form.querySelector('button');
    try { sessionStorage.setItem('pfoIdea', box.value); } catch (x) {}
    if (!login()) return;
    b.disabled = true;
    P.post('/api/suggest', { text: box.value }).then(function (d) {
      b.disabled = false; note.textContent = d.ok ? 'Suggestion sent. ' + d.message : d.message;
      if (d.ok) { box.value = ''; try { sessionStorage.removeItem('pfoIdea'); } catch (x) {} }
    });
  });
  if (form) try { document.getElementById('ideatext').value = sessionStorage.getItem('pfoIdea') || ''; } catch (x) {}
  // staff: suggestions
  document.querySelectorAll('[data-idea]').forEach(function (row) {
    var id = row.getAttribute('data-idea'), del = row.querySelector('[data-idea-delete]');
    row.querySelector('[data-idea-status]').addEventListener('change', function () { P.post('/api/suggestions', { id: id, status: this.value }).then(function (d) { P.toast(d.message, d.ok ? 'ok' : 'bad'); }); });
    del.addEventListener('click', function () {
      if (!del.dataset.sure) { del.dataset.sure = 1; del.textContent = 'Sure? Delete'; setTimeout(function () { del.dataset.sure = ''; del.textContent = 'Delete'; }, 4000); return; }
      P.post('/api/suggestions', { id: id, remove: true }).then(function (d) { P.toast(d.message, d.ok ? 'ok' : 'bad'); if (d.ok) row.remove(); });
    });
  });
  // head-to-head bets
  P.onMe(function (me) {
    document.querySelectorAll('[data-duel-take]').forEach(function (b) {
      var id = String(me.id || me.user_id || ''), only = b.getAttribute('data-only');
      if (me.logged_in && (b.getAttribute('data-maker') === id || (only && only !== id))) b.hidden = true;
    });
  });
  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('[data-duel-take]'), c = e.target.closest && e.target.closest('[data-duel-cancel]');
    if (b) {
      if (!login()) return;
      if (!b.dataset.ask) { b.dataset.ask = b.textContent; b.textContent = b.getAttribute('data-sure'); setTimeout(function () { if (b.dataset.ask) { b.textContent = b.dataset.ask; b.dataset.ask = ''; } }, 5000); return; }
      b.disabled = true;
      P.post('/api/h2h', { action: 'take', id: b.getAttribute('data-duel-take') }).then(function (d) {
        P.toast(d.message, d.ok ? 'ok' : 'bad'); b.disabled = false;
        if (d.ok) { b.replaceWith(document.createTextNode("You're in")); if (P.loadMyBets) P.loadMyBets(); }
      });
    }
    if (c) { c.disabled = true; P.post('/api/h2h', { action: 'cancel', id: c.getAttribute('data-duel-cancel') }).then(function (d) { P.toast(d.message, d.ok ? 'ok' : 'bad'); c.disabled = false; if (d.ok && P.loadMyBets) P.loadMyBets(); }); }
  });
  document.querySelectorAll('[data-duel-new]').forEach(function (f) {
    var sum = f.querySelector('[data-duel-sum]'), found = f.querySelector('[data-duel-found]'), who = f.who, target = null, timer;
    function show() {
      var o = f.pick.selectedOptions[0], s = Math.round(+f.stake.value || 0); if (!o || !s) { sum.textContent = ''; return; }
      var other = f.kind.value === 'fair' ? Math.max(1, Math.round(s * o.dataset.own / o.dataset.other)) : s;
      sum.textContent = 'You put in ' + num(s) + ', they put in ' + num(other) + '. The winner takes ' + num(s + other) + '.';
    }
    f.addEventListener('input', show); f.addEventListener('change', show); show();
    who.addEventListener('input', function () {
      target = null; clearTimeout(timer); found.innerHTML = ''; var q = who.value.trim(); if (q.length < 2) return;
      timer = setTimeout(function () { fetch('/api/members?q=' + encodeURIComponent(q), { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (d) {
        found.innerHTML = (d.results || []).slice(0, 6).map(function (m) { return '<button type="button" data-id="' + P.esc(m.id) + '">' + P.esc(m.name) + '</button>'; }).join('') || '<span class="muted">Nobody found.</span>';
      }); }, 220);
    });
    found.addEventListener('click', function (e) { var b = e.target.closest('button'); if (!b) return; target = b.getAttribute('data-id'); who.value = b.textContent; found.innerHTML = ''; });
    f.addEventListener('submit', function (e) {
      e.preventDefault(); if (!login()) return;
      if (who.value.trim() && !target) { P.toast('Pick the person from the list, or leave it empty for anyone.', 'bad'); return; }
      var b = f.querySelector('[type=submit]'), part = f.pick.value.split(':'); b.disabled = true;
      P.post('/api/h2h', { action: 'start', market: f.getAttribute('data-duel-new'), pos: part[0], pick: part[1], stake: f.stake.value, fair: f.kind.value === 'fair', target: target }).then(function (d) {
        b.disabled = false; P.toast(d.message, d.ok ? 'ok' : 'bad'); if (d.ok) setTimeout(function () { location.reload(); }, 1400);
      });
    });
  });
})();
"""


SITE_JS += EXTRAS_JS
SITE_CSS += EXTRAS_CSS


# ============================================================
# SESSIONS, TABLES AND VISITS
# ============================================================



# ============================================================
# Web server
# ============================================================

# ============================================================
# ACCOUNTS, SESSIONS AND SECURITY
#
# Log in with Discord (only asks for the username and picture).
# A random session token is kept in an HttpOnly, Secure cookie and
# only its hash is stored. Every action that changes something needs
# the session's CSRF token, and is rate limited. Staff pages check the
# member's Discord roles on every request.
#
# Railway Variables needed for logging in:
#   SITE_URL               https://prestigefightingorg.com
#   DISCORD_CLIENT_ID      from the Discord Developer Portal (OAuth2)
#   DISCORD_CLIENT_SECRET  from the same page
# ============================================================

SESSION_COOKIE = "pfo_s"
STATE_COOKIE = "pfo_state"
SESSION_DAYS = 30


def setup_web_tables(g):
    db = g["get_db"]()
    db.execute("""
        CREATE TABLE IF NOT EXISTS web_sessions (
            token_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            csrf TEXT NOT NULL,
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            last_seen INTEGER NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS web_accounts (
            user_id INTEGER PRIMARY KEY,
            first_login INTEGER NOT NULL,
            last_login INTEGER NOT NULL,
            logins INTEGER NOT NULL DEFAULT 1,
            username TEXT
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS site_views (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            day TEXT NOT NULL,
            at INTEGER NOT NULL,
            visitor TEXT NOT NULL,
            path TEXT NOT NULL,
            device TEXT,
            browser TEXT,
            system TEXT,
            source TEXT,
            country TEXT,
            logged_in INTEGER NOT NULL DEFAULT 0,
            installed INTEGER NOT NULL DEFAULT 0
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS site_views_day ON site_views(day)")
    # Staff fighter notes: private, Moderator+ only, website only
    db.execute("""
        CREATE TABLE IF NOT EXISTS staff_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            author_id INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT 'general',
            text TEXT NOT NULL,
            pinned INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            edited_at INTEGER
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS staff_notes_user ON staff_notes(guild_id, user_id)")
    # Commentary desk: shared notes per fight on a card
    db.execute("""
        CREATE TABLE IF NOT EXISTS commentary_notes (
            guild_id INTEGER NOT NULL,
            card_id INTEGER NOT NULL,
            pair TEXT NOT NULL,
            text TEXT NOT NULL,
            updated_by INTEGER,
            updated_at INTEGER,
            PRIMARY KEY(guild_id, card_id, pair)
        )
    """)
    # Stream overlay: what the OBS overlay shows (one row per server)
    db.execute("""
        CREATE TABLE IF NOT EXISTS overlay_state (
            guild_id INTEGER PRIMARY KEY,
            card_id INTEGER,
            pair TEXT,
            show TEXT NOT NULL DEFAULT 'lt-a',
            swap INTEGER NOT NULL DEFAULT 0,
            auto INTEGER NOT NULL DEFAULT 1,
            updated_by INTEGER,
            updated_at INTEGER
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS commentary_titles (
            guild_id INTEGER NOT NULL,
            card_id INTEGER NOT NULL,
            pair TEXT NOT NULL,
            set_by INTEGER,
            set_at INTEGER,
            PRIMARY KEY(guild_id, card_id, pair)
        )
    """)
    db.commit()
    db.close()


NOTE_KINDS = {"general": "General", "behaviour": "Behaviour", "matchmaking": "Matchmaking", "watch": "Keep an eye on", "positive": "Positive"}


def _hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def create_session(g, user_id):
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    now = int(time.time())
    g["discipline_query"](
        "INSERT INTO web_sessions (token_hash, user_id, csrf, created_at, expires_at, last_seen) VALUES (?, ?, ?, ?, ?, ?)",
        (_hash(token), user_id, csrf, now, now + SESSION_DAYS * 86400, now), write=True
    )
    g["discipline_query"]("DELETE FROM web_sessions WHERE expires_at < ?", (now,), write=True)
    return token


def read_session(g, request):
    token = request.cookies.get(SESSION_COOKIE)
    if not token or len(token) > 100:
        return None
    rows = g["discipline_query"]("SELECT * FROM web_sessions WHERE token_hash = ?", (_hash(token),))
    if not rows:
        return None
    row = rows[0]
    now = int(time.time())
    if row["expires_at"] < now:
        return None
    if now - row["last_seen"] > 600:
        g["discipline_query"]("UPDATE web_sessions SET last_seen = ? WHERE token_hash = ?", (now, row["token_hash"]), write=True)
    return {"user_id": row["user_id"], "csrf": row["csrf"], "token_hash": row["token_hash"]}


def member_levels(g, guild, member):
    """What this member can see on the site."""
    if member is None:
        return {"fighter": False, "staff": False, "mod": False, "senior": False, "commentary": False}
    owner = getattr(guild, "owner_id", None) == member.id
    has = g["has_any_role"]
    senior = owner or has(member, g["SENIOR_ROLE_NAMES"])
    mod = senior or has(member, g["MODERATOR_ROLE_NAMES"])
    staff = mod or has(member, g["STAFF_ROLE_NAMES"])
    fighter = has(member, g["FIGHTER_ROLE_NAMES"])
    commentary = staff or has(member, [COMMENTARY_ROLE])     # the commentary desk
    return {"fighter": fighter, "staff": staff, "mod": mod, "senior": senior, "commentary": commentary}


class Viewer:
    """The logged-in member for one request (or nobody)."""

    def __init__(self, g, guild, session):
        self.session = session
        self.user_id = session["user_id"] if session else None
        self.member = guild.get_member(self.user_id) if (guild and self.user_id) else None
        self.levels = member_levels(g, guild, self.member)
        self.csrf = session["csrf"] if session else None

    @property
    def ok(self):
        return self.member is not None


_rate = {}


def rate_ok(key, limit, window):
    """True if this key has done fewer than `limit` actions in `window` seconds."""
    now = time.time()
    hits = [t for t in _rate.get(key, []) if now - t < window]
    if len(hits) >= limit:
        _rate[key] = hits
        return False
    hits.append(now)
    _rate[key] = hits
    if len(_rate) > 5000:
        for k in list(_rate)[:2500]:
            _rate.pop(k, None)
    return True


def client_ip(request):
    return (request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.remote or "?")


def secure_cookie_flag():
    return SITE_URL.startswith("https://")


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' https: data: blob:; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; script-src 'self' 'unsafe-inline' https://player.twitch.tv; connect-src 'self'; "
        "frame-src https://player.twitch.tv https://www.twitch.tv https://clips.twitch.tv; frame-ancestors 'none'; base-uri 'self'; form-action 'self' https://discord.com"
    ),
}


# ------------------------------------------------------------
# Visitor counting (no cookies, no IPs stored)
# ------------------------------------------------------------

_salt = {"day": None, "value": None}
BOT_WORDS = ("bot", "crawl", "spider", "slurp", "preview", "facebookexternalhit", "discordbot", "monitor", "curl", "python", "headless")


def _daily_salt():
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _salt["day"] != today:
        _salt["day"], _salt["value"] = today, secrets.token_hex(16)
    return _salt["value"]


def describe_agent(agent):
    a = agent.lower()
    device = "Tablet" if ("ipad" in a or ("android" in a and "mobile" not in a)) else "Phone" if ("mobile" in a or "iphone" in a) else "Desktop"
    system = ("iPhone" if "iphone" in a else "iPad" if "ipad" in a else "Android" if "android" in a else "Windows" if "windows" in a
              else "Mac" if "mac os" in a else "Linux" if "linux" in a else "Other")
    browser = ("Edge" if "edg/" in a else "Opera" if "opr/" in a else "Samsung" if "samsungbrowser" in a else "Chrome" if "chrome/" in a
               else "Firefox" if "firefox/" in a else "Safari" if "safari/" in a else "Other")
    return device, browser, system


def traffic_source(referer, host):
    if not referer:
        return "Direct / typed"
    try:
        from urllib.parse import urlparse
        ref = urlparse(referer).netloc.lower()
    except Exception:
        return "Other"
    if not ref or ref == host:
        return None          # moving around the site, not a new arrival
    for key, label in (("discord", "Discord"), ("twitch", "Twitch"), ("google", "Google"), ("bing", "Bing"), ("t.co", "Twitter / X"),
                       ("twitter", "Twitter / X"), ("x.com", "Twitter / X"), ("tiktok", "TikTok"), ("youtube", "YouTube"),
                       ("instagram", "Instagram"), ("reddit", "Reddit")):
        if key in ref:
            return label
    return "Other sites"


def record_task_visit(bot, g, request):
    """Weekly tasks: a logged-in visit counts as a website day, and opening the installed app counts once."""
    try:
        session = read_session(g, request)
        if not session or "log_task_event" not in g:
            return
        gd = pick_guild(bot, g)
        if gd is None:
            return
        uid = session["user_id"]
        g["log_task_event"](gd.id, uid, "web_day", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        if request.query.get("source") == "app" or "standalone" in request.headers.get("Sec-CH-UA-Mode", ""):
            g["log_task_event"](gd.id, uid, "app", "")
    except Exception as error:
        print(f"Task visit failed: {error}")


def record_view(g, request, logged_in):
    agent = request.headers.get("User-Agent", "")
    if not agent or any(word in agent.lower() for word in BOT_WORDS):
        return
    device, browser, system = describe_agent(agent)
    visitor = _hash(client_ip(request) + "|" + agent + "|" + _daily_salt())[:24]
    source = traffic_source(request.headers.get("Referer"), request.host)
    installed = 1 if request.query.get("source") == "app" or request.headers.get("Sec-Fetch-Dest") == "document" and "standalone" in request.headers.get("Sec-CH-UA-Mode", "") else 0
    try:
        g["discipline_query"](
            "INSERT INTO site_views (day, at, visitor, path, device, browser, system, source, country, logged_in, installed) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (datetime.now(timezone.utc).strftime("%Y-%m-%d"), int(time.time()), visitor, request.path[:120], device, browser,
             system, source, (request.headers.get("CF-IPCountry") or "")[:2] or None, 1 if logged_in else 0, installed), write=True
        )
    except Exception as error:
        print(f"Could not record a visit: {error}")


_cache = {}


_locks = {}
_build_slots = None


def _store(key, result):
    _cache[key] = (time.time(), result)
    if len(_cache) > 400:
        for old in sorted(_cache, key=lambda k: _cache[k][0])[:200]:
            _cache.pop(old, None)
            _locks.pop(old, None)


async def build(bot, g, key, maker):
    """
    Returns a page. Busy moments are handled like this:
      - a page built in the last minute is reused for everyone;
      - if lots of people ask for the same page at once, it's built ONCE
        and they all get that copy;
      - while a page is being refreshed, visitors get the previous copy
        straight away instead of waiting;
      - pages are built away from the bot's own work, so the Discord bot
        never freezes, however many people visit.
    """

    global _build_slots
    if _build_slots is None:
        _build_slots = asyncio.Semaphore(MAX_BUILDS_AT_ONCE)

    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]

    lock = _locks.setdefault(key, asyncio.Lock())

    if hit and lock.locked():
        return hit[1]

    async with lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]

        guild = pick_guild(bot, g)
        if guild is None:
            return None

        async with _build_slots:
            result = await asyncio.to_thread(maker, Ctx(g, guild))

        _store(key, result)
        return result


# ============================================================
# LOGIN ROUTES AND ACTION GUARD
# ============================================================

class ActionError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


def redirect(url):
    return web.Response(status=302, headers={"Location": url, "Cache-Control": "no-store"})


def jres(data, status=200):
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


def viewer_for(bot, g, request):
    return Viewer(g, pick_guild(bot, g), read_session(g, request))


async def guard(bot, g, request, need="member", bucket="action", limit=30, window=60):
    """Checks an action request. Returns (viewer, body). Raises ActionError."""

    if request.method != "POST":
        raise ActionError("Use POST.", 405)
    viewer = viewer_for(bot, g, request)
    if not viewer.session:
        raise ActionError("Log in with Discord first.", 401)
    sent = request.headers.get("X-CSRF", "")
    if not viewer.csrf or not hmac.compare_digest(sent, viewer.csrf):
        raise ActionError("Your session expired. Refresh the page and try again.", 403)
    if not viewer.ok:
        raise ActionError("You need to be in the PFO Discord to do this.", 403)
    if need != "member" and not viewer.levels.get(need):
        raise ActionError("You don't have permission to do that.", 403)
    if not rate_ok(f"{bucket}:{viewer.user_id}", limit, window) or not rate_ok(f"ip:{client_ip(request)}", 120, 60):
        raise ActionError("Slow down a little and try again in a minute.", 429)
    try:
        body = await request.json() if request.can_read_body else {}
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    return viewer, body


def action_route(bot, g, need="member", bucket="action", limit=30, window=60):
    """Decorator: wraps a handler(viewer, body, request) -> dict into a guarded JSON endpoint."""

    def wrap(fn):
        async def handler(request):
            try:
                viewer, body = await guard(bot, g, request, need, bucket, limit, window)
                result = await fn(viewer, body, request)
                return jres(result if isinstance(result, dict) else {"ok": True, "message": str(result)})
            except ActionError as error:
                return jres({"ok": False, "message": error.message}, error.status)
            except Exception as error:
                traceback.print_exc()
                note = g.get("note_error")
                if note:
                    note(f"Website action: {request.path}", error)
                return jres({"ok": False, "message": "Something went wrong. Staff have been told."}, 500)
        return handler
    return wrap


def add_account_routes(app, bot, g):

    async def login(request):
        if not LOGIN_ON:
            return web.Response(text="Logging in isn't set up yet.", status=503)
        if not rate_ok(f"login:{client_ip(request)}", 20, 600):
            return web.Response(text="Too many login attempts. Try again in a few minutes.", status=429)
        nxt = request.query.get("next", "/me")
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/me"
        state = secrets.token_urlsafe(16)
        from urllib.parse import urlencode as _ue
        url = "https://discord.com/oauth2/authorize?" + _ue({
            "client_id": DISCORD_CLIENT_ID, "redirect_uri": f"{SITE_URL}/auth/callback",
            "response_type": "code", "scope": "identify", "state": state, "prompt": "none",
        })
        response = redirect(url)
        response.set_cookie(STATE_COOKIE, f"{state}|{nxt}", max_age=600, httponly=True, secure=secure_cookie_flag(), samesite="Lax", path="/")
        return response

    async def callback(request):
        if not LOGIN_ON:
            return web.Response(text="Logging in isn't set up yet.", status=503)
        saved = request.cookies.get(STATE_COOKIE, "")
        state, _, nxt = saved.partition("|")
        if not state or not hmac.compare_digest(state, request.query.get("state", "")):
            return redirect("/login-problem?why=state")
        code = request.query.get("code")
        if not code:
            return redirect("/")
        import aiohttp
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.post("https://discord.com/api/oauth2/token", data={
                    "client_id": DISCORD_CLIENT_ID, "client_secret": DISCORD_CLIENT_SECRET, "grant_type": "authorization_code",
                    "code": code, "redirect_uri": f"{SITE_URL}/auth/callback",
                }, headers={"Content-Type": "application/x-www-form-urlencoded"}) as r:
                    token = await r.json()
                access = token.get("access_token")
                if not access:
                    return redirect("/login-problem?why=discord")
                async with http.get("https://discord.com/api/users/@me", headers={"Authorization": f"Bearer {access}"}) as r:
                    user = await r.json()
        except Exception as error:
            note = g.get("note_error")
            if note:
                note("Website login", error)
            return redirect("/login-problem?why=discord")

        try:
            user_id = int(user["id"])
        except Exception:
            return redirect("/login-problem?why=discord")
        guild = pick_guild(bot, g)
        if not guild or not guild.get_member(user_id):
            return redirect("/login-problem?why=member")

        now = int(time.time())
        g["discipline_query"](
            "INSERT INTO web_accounts (user_id, first_login, last_login, logins, username) VALUES (?, ?, ?, 1, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET last_login = excluded.last_login, logins = logins + 1, username = excluded.username",
            (user_id, now, now, str(user.get("username", ""))[:40]), write=True
        )
        session = create_session(g, user_id)
        response = redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/me")
        response.set_cookie(SESSION_COOKIE, session, max_age=SESSION_DAYS * 86400, httponly=True, secure=secure_cookie_flag(),
                            samesite="Lax", path="/")
        response.del_cookie(STATE_COOKIE, path="/")
        return response

    async def login_problem(request):
        why = request.query.get("why", "")
        text = {
            "member": "You need to be in the PFO Discord to log in. Join the server, then try again.",
            "state": "That login link expired. Please try again.",
        }.get(why, "Discord didn't let us log you in. Please try again in a minute.")
        guild = pick_guild(bot, g)
        if guild is None:
            return web.Response(text=text)
        body = page_hero("LOGGING IN", "COULDN'T LOG IN", "?", f'<p class="muted l-up">{esc(text)}</p><div class="btns l-up"><a class="btn btn-gold" href="/login">TRY AGAIN</a>{discord_button()}</div>')
        return web.Response(text=page(Ctx(g, guild), "Log in", "", body), content_type="text/html")

    async def logout(request):
        viewer = viewer_for(bot, g, request)
        everywhere = request.query.get("all") == "1"
        if request.method == "POST" and viewer.session and hmac.compare_digest(request.headers.get("X-CSRF", ""), viewer.csrf or ""):
            if everywhere:
                g["discipline_query"]("DELETE FROM web_sessions WHERE user_id = ?", (viewer.user_id,), write=True)
            else:
                g["discipline_query"]("DELETE FROM web_sessions WHERE token_hash = ?", (viewer.session["token_hash"],), write=True)
        response = jres({"ok": True})
        response.del_cookie(SESSION_COOKIE, path="/")
        return response

    async def me(request):
        viewer = viewer_for(bot, g, request)
        if not viewer.ok:
            return jres({"logged_in": False, "login": LOGIN_ON})
        member = viewer.member
        return jres({
            "logged_in": True, "login": LOGIN_ON, "id": str(viewer.user_id), "csrf": viewer.csrf,
            "name": clean_name(Ctx(g, pick_guild(bot, g)), member.display_name),
            "avatar": str(getattr(getattr(member, "display_avatar", None), "url", "") or ""),
            "levels": viewer.levels,
            "coins": g["get_wallet"](member.guild.id if getattr(member, "guild", None) else pick_guild(bot, g).id, viewer.user_id)["balance"],
        })

    app.router.add_get("/login", login)
    app.router.add_get("/auth/callback", callback)
    app.router.add_get("/login-problem", login_problem)
    app.router.add_post("/logout", logout)
    app.router.add_get("/api/me", me)


# ============================================================
# LOGGED-IN ACTIONS (JSON)
# Every action is checked by guard(): logged in, CSRF token, role,
# rate limit. The bot's own functions do the work, so the rules are
# exactly the same as in Discord.
# ============================================================

class _Shim:
    """Looks enough like a Discord interaction for the bot's shop code."""
    def __init__(self, guild, member):
        self.guild = guild
        self.user = member
        self.channel = None


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def media_dir(g):
    folder = os.path.join(os.path.dirname(os.path.abspath(g["DATABASE_FILE"])), "uploads")
    os.makedirs(folder, exist_ok=True)
    return folder


def save_upload(g, data: bytes):
    """Checks and stores an image. Returns the file name or raises ActionError."""
    if len(data) > 5 * 1024 * 1024:
        raise ActionError("Images can be up to 5 MB.")
    kind = ("jpg" if data[:3] == b"\xff\xd8\xff" else "png" if data[:8] == b"\x89PNG\r\n\x1a\n"
            else "gif" if data[:4] == b"GIF8" else "webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None)
    if not kind:
        raise ActionError("Only JPG, PNG, GIF or WEBP images.")
    try:
        from PIL import Image
        import io as _io
        image = Image.open(_io.BytesIO(data))
        if kind != "gif":
            image.thumbnail((1600, 1600))
            out = _io.BytesIO()
            if image.mode in ("RGBA", "LA", "P"):
                image = image.convert("RGBA")
                image.save(out, "PNG", optimize=True)
                kind = "png"
            else:
                image.convert("RGB").save(out, "JPEG", quality=85, optimize=True)   # re-saved: removes hidden data like location
                kind = "jpg"
            data = out.getvalue()
    except ImportError:
        pass
    except Exception:
        raise ActionError("That image couldn't be read.")
    name = secrets.token_hex(12) + "." + kind
    folder = media_dir(g)
    with open(os.path.join(folder, name), "wb") as file:
        file.write(data)
    try:
        cutoff = time.time() - 120 * 86400
        for old in os.listdir(folder):
            path = os.path.join(folder, old)
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
    except Exception:
        pass
    return name


def add_action_routes(app, bot, g):

    def guild():
        return pick_guild(bot, g)

    def ctx():
        return Ctx(g, guild())

    # ---------------- sign-ups ----------------
    @action_route(bot, g, bucket="signup", limit=10, window=60)
    async def signup(viewer, body, request):
        if not viewer.levels["fighter"]:
            raise ActionError("You need the Fighter role to sign up. Verify in the Discord first, then pick your fighter.", 403)
        session = g["get_session"](_int(body.get("session_id"), 0))
        gd = guild()
        if not session or session["guild_id"] != gd.id or session["active"] != 1:
            raise ActionError("Those sign-ups are closed.")
        if body.get("action") == "withdraw":
            if not g["is_signed_up"](session["id"], viewer.user_id):
                raise ActionError("You're not on that list.")
            g["remove_signup"](session["id"], viewer.user_id)
            message = "You've been taken off the list."
        else:
            suspension = g["get_active_suspension"](gd.id, viewer.user_id)
            if suspension:
                raise ActionError("You're suspended, so you can't sign up right now.")
            if not g["add_signup"](session["id"], viewer.user_id, viewer.member.display_name):
                raise ActionError("You're already signed up.")
            message = "You're signed up! Signing up doesn't guarantee a fight. Staff pick the card."
        try:
            await g["refresh_signup_message"](gd, g["get_session"](session["id"]), session["signup_type"])
        except Exception:
            pass
        return {"ok": True, "message": message, "count": g["get_signup_count"](session["id"]),
                "signed": g["is_signed_up"](session["id"], viewer.user_id)}

    # ---------------- follow ----------------
    @action_route(bot, g, bucket="follow", limit=30, window=60)
    async def follow(viewer, body, request):
        fighter_id = _int(body.get("fighter_id"))
        if not fighter_id or fighter_id == viewer.user_id:
            raise ActionError("Pick a fighter.")
        result = g["toggle_follow"](guild().id, viewer.user_id, fighter_id)
        if result is None:
            raise ActionError("You can follow up to 50 fighters.")
        if result and "log_task_event" in g:
            g["log_task_event"](guild().id, viewer.user_id, "web_follow", fighter_id)
        return {"ok": True, "following": result, "message": "Following" if result else "Unfollowed"}

    async def following(request):
        viewer = viewer_for(bot, g, request)
        if not viewer.ok:
            return jres({"ids": []})
        return jres({"ids": [str(i) for i in g["followed_ids"](guild().id, viewer.user_id)]})

    # ---------------- betting ----------------
    async def odds(request):
        market_id = _int(request.query.get("market"))
        market = g["get_market"](market_id) if market_id else None
        if not market or market["guild_id"] != guild().id:
            return jres({"ok": False}, 404)
        out = {}
        for bout in g["market_bouts"](market_id):
            if bout["result"]:
                continue
            live = g["live_odds"](bout)
            methods = {}
            for pick in ("a", "b"):
                for method in ("KO/TKO", "SUB", "DEC", *(g.get("ROUND_PICKS") or {})):
                    try:
                        methods[f"{pick}{method}"] = g["pick_odds"](bout, pick, method)
                    except Exception:
                        pass
            pools = g["fight_pools"](market_id, bout["position"])
            out[str(bout["position"])] = {"a": live["a"], "b": live["b"], "open_a": live["open_a"], "open_b": live["open_b"],
                                          "pool": live["pool"], "pool_a": pools["a"], "methods": methods}
        return jres({"ok": True, "open": bool(g["market_is_open"](market)), "odds": out, "at": int(time.time())})

    @action_route(bot, g, bucket="bet", limit=20, window=60)
    async def bet(viewer, body, request):
        legs = {}
        for leg in (body.get("legs") or [])[:25]:
            position = _int(leg.get("pos"))
            pick = leg.get("pick")
            method = leg.get("method") or None
            if position is None or pick not in ("a", "b"):
                continue
            if method not in g["METHOD_NAMES"] and method not in (g.get("ROUND_PICKS") or {}):
                method = None
            legs[position] = (pick, method)
        stake = _int(body.get("stake"), 0)
        ok, message, bet_id = g["place_bet"](guild(), viewer.user_id, _int(body.get("market_id"), 0), legs, stake)
        if not ok:
            raise ActionError(message.replace("❌ ", "").replace("🔒 ", ""))
        if "log_task_event" in g:
            g["log_task_event"](guild().id, viewer.user_id, "web_bet", bet_id)
        return {"ok": True, "message": message.replace("✅ ", ""), "balance": g["get_wallet"](guild().id, viewer.user_id)["balance"]}

    async def my_bets(request):
        viewer = viewer_for(bot, g, request)
        if not viewer.ok:
            return jres({"ok": False, "bets": []}, 401)
        gd = guild()
        rows = g["discipline_query"]("SELECT bets.*, bet_markets.event FROM bets JOIN bet_markets ON bet_markets.id = bets.market_id "
                                     "WHERE bets.guild_id = ? AND bets.user_id = ? ORDER BY bets.id DESC LIMIT 12", (gd.id, viewer.user_id))
        out = []
        for bet_row in rows:
            legs = g["discipline_query"]("""
                SELECT bet_legs.*, bet_fights.name_a, bet_fights.name_b FROM bet_legs
                JOIN bet_fights ON bet_fights.market_id = ? AND bet_fights.position = bet_legs.position
                WHERE bet_legs.bet_id = ? ORDER BY bet_legs.position""", (bet_row["market_id"], bet_row["id"]))
            offer = None
            if bet_row["status"] == "open" and len(legs) > 1:
                offer, _ = g["cashout_offer"](bet_row["id"])
            can_refund = bet_row["status"] == "open" and len(legs) == 1 and g["refund_check"](bet_row["id"])[0]
            out.append({
                "id": bet_row["id"], "event": bet_row["event"], "stake": bet_row["stake"], "odds": bet_row["odds"],
                "status": bet_row["status"], "payout": bet_row["payout"], "returns": round(bet_row["stake"] * bet_row["odds"]),
                "cashout": offer,
                "refund": g["refund_minutes_left"](bet_row) if can_refund else None,
                "legs": [{"label": g["pick_label"](leg, leg["pick"], leg["method"]), "odds": leg["odds"], "status": leg["status"]} for leg in legs],
            })
        duels = []
        for row in g["discipline_query"]("SELECT * FROM h2h_bets WHERE guild_id = ? AND (maker_id = ? OR taker_id = ?) AND status IN ('open', 'matched', 'done') "
                                         "ORDER BY id DESC LIMIT 10", (gd.id, viewer.user_id, viewer.user_id)):
            bout = g["h2h_bout"](row["market_id"], row["position"])
            if not bout:
                continue
            started = row["maker_id"] == viewer.user_id
            mine, theirs = g["h2h_sides"](row, bout) if started else g["h2h_sides"](row, bout)[::-1]
            other = (row["taker_id"] or row["target_id"]) if started else row["maker_id"]
            paid = row["maker_paid"] if started else row["taker_paid"]
            duels.append({"id": row["id"], "status": row["status"], "stake": row["maker_stake"] if started else row["taker_stake"], "pot": row["maker_stake"] + row["taker_stake"],
                          "mine": mine, "theirs": theirs, "who": player_name(ctx(), other) if other else "", "cancel": started and row["status"] == "open",
                          "won": None if row["status"] != "done" else "back" if row["maker_paid"] and row["taker_paid"] else bool(paid)})
        return jres({"ok": True, "bets": out, "duels": duels, "balance": g["get_wallet"](gd.id, viewer.user_id)["balance"]})

    @action_route(bot, g, bucket="cashout", limit=10, window=60)
    async def bet_refund(viewer, body, request):
        ok, message = g["refund_bet"](guild().id, viewer.user_id, _int(body.get("bet_id"), 0))
        if not ok:
            raise ActionError(message.replace("❌ ", ""))
        return {"ok": True, "message": message.replace("↩️ ", ""), "balance": g["get_wallet"](guild().id, viewer.user_id)["balance"]}

    @action_route(bot, g, bucket="cashout", limit=10, window=60)
    async def cashout(viewer, body, request):
        ok, message = g["cash_out"](guild().id, viewer.user_id, _int(body.get("bet_id"), 0), _int(body.get("expected")))
        if not ok:
            raise ActionError(message.replace("❌ ", ""))
        return {"ok": True, "message": message.replace("💸 ", ""), "balance": g["get_wallet"](guild().id, viewer.user_id)["balance"]}

    # ---------------- head-to-head bets and suggestions ----------------
    @action_route(bot, g, bucket="h2h", limit=20, window=60)
    async def h2h(viewer, body, request):
        gd, what = guild(), body.get("action")
        if what == "start":
            target = _int(body.get("target"), 0) or None
            ok, message = g["start_h2h"](gd, viewer.user_id, _int(body.get("market"), 0), _int(body.get("pos"), 0), body.get("pick"),
                                         _int(body.get("stake"), 0), bool(body.get("fair")), target)
        elif what == "take":
            ok, message = g["take_h2h"](gd, viewer.user_id, _int(body.get("id"), 0))
        elif what == "cancel":
            ok, message = g["cancel_h2h"](gd.id, viewer.user_id, _int(body.get("id"), 0))
        else:
            raise ActionError("Unknown action.")
        message = re.sub(r"^[^\w]+", "", message)
        if not ok:
            raise ActionError(message)
        _cache.pop("sportsbook", None)
        return {"ok": True, "message": message, "balance": g["get_wallet"](gd.id, viewer.user_id)["balance"]}

    @action_route(bot, g, bucket="suggest", limit=5, window=600)
    async def suggest(viewer, body, request):
        ok, message = g["add_idea"](guild().id, viewer.user_id, str(body.get("text") or ""), "website")
        if not ok:
            raise ActionError(message)
        return {"ok": True, "message": message}

    @action_route(bot, g, need="staff", bucket="ideas", limit=60, window=60)
    async def ideas_change(viewer, body, request):
        idea = _int(body.get("id"), 0)
        if not g["discipline_query"]("SELECT id FROM member_ideas WHERE id = ? AND guild_id = ?", (idea, guild().id)):
            raise ActionError("That one has already been deleted.", 404)
        if body.get("remove"):
            g["discipline_query"]("DELETE FROM member_ideas WHERE id = ?", (idea,), write=True)
            return {"ok": True, "message": "Deleted."}
        if body.get("status") not in g["IDEA_STATUSES"]:
            raise ActionError("Pick a status.")
        g["discipline_query"]("UPDATE member_ideas SET status = ?, changed_by = ?, changed_at = ? WHERE id = ?",
                              (body["status"], viewer.user_id, int(time.time()), idea), write=True)
        return {"ok": True, "message": f"Marked as {g['IDEA_STATUSES'][body['status']].lower()}."}

    # ---------------- fantasy ----------------
    async def fantasy_me(request):
        viewer = viewer_for(bot, g, request)
        if not viewer.ok:
            return jres({"ok": False}, 401)
        gd, c = guild(), ctx()
        team = g["fantasy_team"](gd.id, viewer.user_id)
        players, fighters, per_pick = g["fantasy_scores"](gd.id)
        order = sorted(players.items(), key=lambda item: -item[1])
        rank = next((i for i, (uid, _) in enumerate(order, start=1) if uid == viewer.user_id), None)
        current = g["open_fantasy_round"](gd.id)
        played = g["fantasy_has_played"](gd.id, viewer.user_id)
        pool = []
        for price, name, fid in g["fantasy_price_rows"](gd):
            pool.append({"id": str(fid), "name": clean_name(c, name), "price": price, "points": fighters.get(fid, 0),
                         "division": main_division(c, fid) or ""})
        leagues = []
        for league in g["fantasy_user_leagues"](gd.id, viewer.user_id):
            table = g["fantasy_league_table"](gd.id, league["id"], players)
            leagues.append({"id": league["id"], "name": league["name"], "code": league["code"], "members": league["members"],
                            "table": [{"name": player_name(c, uid), "points": pts, "me": uid == viewer.user_id} for uid, pts in table[:30]]})
        history = []
        for row in g["fantasy_history"](gd.id, viewer.user_id):
            history.append({"event": row["event"], "points": row["points"], "rank": row["rank"], "of": row["of"],
                            "captain": fighter_name(c, row["captain_id"]) if row["captain_id"] else "",
                            "best": fighter_name(c, row["best_id"]) if row["best_id"] else "", "best_points": row["best_points"]})
        return jres({
            "ok": True, "budget": g["FANTASY_BUDGET"], "size": g["FANTASY_TEAM_SIZE"],
            "bank": g["fantasy_bank"](gd.id, viewer.user_id), "points": players.get(viewer.user_id, 0), "rank": rank, "of": len(order),
            "round": {"event": current["event"], "locks_at": current["locks_at"], "locks_text": event_when(current["locks_at"])} if current else None,
            "swaps_left": g["swaps_left"](gd.id, viewer.user_id, current) if current else None,
            "captain_left": g["captain_changes_left"](gd.id, viewer.user_id, current) if current else None,
            "free_changes": (not current and not played),
            "team": [{"pick_id": pick["id"], "id": str(pick["fighter_id"]), "name": fighter_name(c, pick["fighter_id"]),
                      "paid": pick["paid"], "captain": bool(pick["captain"]), "points": per_pick.get((viewer.user_id, pick["fighter_id"]), 0),
                      "division": main_division(c, pick["fighter_id"]) or ""} for pick in team],
            "pool": pool, "leagues": leagues, "history": history,
        })

    @action_route(bot, g, bucket="fantasy", limit=30, window=60)
    async def fantasy_action(viewer, body, request):
        gd = guild()
        what = body.get("action")
        if what == "add":
            member = gd.get_member(_int(body.get("fighter_id"), 0))
            if not member:
                raise ActionError("That fighter isn't in the server.")
            message = g["fantasy_add"](gd, viewer.user_id, member)
        elif what == "remove":
            message = g["fantasy_remove"](gd, viewer.user_id, _int(body.get("pick_id"), 0))
        elif what == "captain":
            message = g["fantasy_change_captain"](gd.id, viewer.user_id, _int(body.get("pick_id"), 0))
        elif what == "league_create":
            ok, message, _ = g["fantasy_league_create"](gd.id, viewer.user_id, str(body.get("name", "")))
        elif what == "league_join":
            ok, message, _ = g["fantasy_league_join"](gd.id, viewer.user_id, str(body.get("code", "")))
        elif what == "league_leave":
            message = g["fantasy_league_leave"](gd.id, viewer.user_id, _int(body.get("league_id"), 0))
        else:
            raise ActionError("Unknown action.")
        bad = message.startswith("❌")
        clean = re.sub(r"^[^\w\d(]+", "", message).replace("**", "")
        if bad:
            raise ActionError(clean)
        if what in ("add", "remove", "captain") and "log_task_event" in g:
            g["log_task_event"](gd.id, viewer.user_id, "web_fantasy", f"{what}:{int(time.time())}")
        return {"ok": True, "message": clean}

    # ---------------- shop ----------------
    @action_route(bot, g, bucket="shop", limit=12, window=60)
    async def shop_buy(viewer, body, request):
        gd = guild()
        item = str(body.get("item", ""))
        if item not in g["SHOP_ITEMS"]:
            raise ActionError("That item doesn't exist.")
        target = gd.get_member(_int(body.get("target_id"), 0)) if body.get("target_id") else None
        if item == "mystery_box" and g["boxes_today"](gd.id, viewer.user_id) >= g["BOX_PER_DAY"]:
            raise ActionError(f"You can open {g['BOX_PER_DAY']} mystery boxes a day.")
        message = await g["buy_item"](_Shim(gd, viewer.member), item, target=target, choice=body.get("choice") or None,
                                      text=(str(body.get("text") or "")[:300] or None), amount=_int(body.get("amount")))
        if message.startswith("❌"):
            raise ActionError(re.sub(r"<@!?(\d+)>", "them", message[2:].replace("**", "")))
        clean = re.sub(r"<@!?(\d+)>", lambda m: "@" + player_name(ctx(), int(m.group(1))), message).replace("**", "")
        clean = clean.replace(g["COIN"], "").replace("  ", " ")
        out = {"ok": True, "message": clean, "balance": g["get_wallet"](gd.id, viewer.user_id)["balance"]}
        if "log_task_event" in g:
            g["log_task_event"](gd.id, viewer.user_id, "web_shop", f"{item}:{int(time.time())}")
        if item in g.get("PACK_ITEMS", {}):
            out["pack_id"] = g["_last_pack"].pop((gd.id, viewer.user_id), None)
        return out

    async def members_search(request):
        viewer = viewer_for(bot, g, request)
        if not viewer.ok:
            return jres({"results": []}, 401)
        q = (request.query.get("q") or "").strip().lower()[:30]
        only_fighters = request.query.get("fighters") == "1"
        gd, c = guild(), ctx()
        results = []
        if len(q) >= 2:
            for member in getattr(gd, "members", []):
                if member.bot:
                    continue
                if only_fighters and not g["has_any_role"](member, g["FIGHTER_ROLE_NAMES"]):
                    continue
                name = clean_name(c, member.display_name)
                if q in name.lower() or q in (member.name or "").lower():
                    results.append({"id": str(member.id), "name": name})
                if len(results) >= 10:
                    break
        return jres({"results": results})

    # ---------------- social ----------------
    async def social_feed(request):
        viewer = viewer_for(bot, g, request)
        gd, c = guild(), ctx()
        sort = request.query.get("sort", "new")
        before = _int(request.query.get("before"))
        where = "guild_id = ? AND deleted = 0 AND hidden = 0"
        params = [gd.id]
        if before:
            where += " AND id < ?"
            params.append(before)
        if sort == "following" and viewer.ok:
            ids = g["followed_ids"](gd.id, viewer.user_id)
            if not ids:
                return jres({"posts": [], "empty": "Follow fighters to see their posts here."})
            where += f" AND user_id IN ({','.join('?' * len(ids))})"
            params += ids
        order = "id DESC"
        if sort == "top":
            where += " AND created_at > ?"
            params.append(int(time.time()) - 86400)
            order = "(SELECT COALESCE(SUM(value), 0) FROM social_votes v WHERE v.post_id = social_posts.id) DESC, id DESC"
        rows = g["discipline_query"](f"SELECT * FROM social_posts WHERE {where} ORDER BY {order} LIMIT 20", tuple(params))
        if sort == "fighters":
            rows = [r for r in rows if (m := gd.get_member(r["user_id"])) and g["has_any_role"](m, g["FIGHTER_ROLE_NAMES"])]
        posts = []
        for row in rows:
            member = gd.get_member(row["user_id"])
            likes, dislikes, comments = g["social_counts"](row["id"])
            mine = 0
            if viewer.ok:
                vote = g["discipline_query"]("SELECT value FROM social_votes WHERE post_id = ? AND user_id = ?", (row["id"], viewer.user_id))
                mine = vote[0]["value"] if vote else 0
            levels = member_levels(g, gd, member)
            rank = None
            if member:
                division = main_division(c, member.id)
                r = rank_in(c, member.id, division) if division else None
                rank = f"{division} {rank_label(r)}" if r is not None else None
            com = g["discipline_query"]("SELECT * FROM social_comments WHERE post_id = ? AND deleted = 0 ORDER BY id LIMIT 30", (row["id"],))
            posts.append({
                "id": row["id"], "user_id": str(row["user_id"]), "name": player_name(c, row["user_id"]),
                "avatar": str(getattr(getattr(member, "display_avatar", None), "url", "") or "") if member else "",
                "badge": "STAFF" if levels["staff"] else "FIGHTER" if levels["fighter"] else "", "rank": rank,
                "text": row["text"], "image": f"/media/{row['image']}" if row["image"] else None, "event": row["event"],
                "at": row["created_at"], "likes": likes, "dislikes": dislikes, "mine": mine,
                "own": viewer.ok and row["user_id"] == viewer.user_id,
                "comments": [{"id": cm["id"], "name": player_name(c, cm["user_id"]), "text": cm["text"],
                              "fighter": bool((mm := gd.get_member(cm["user_id"])) and g["has_any_role"](mm, g["FIGHTER_ROLE_NAMES"]))} for cm in com],
                "comment_count": comments,
            })
        return jres({"posts": posts, "staff": viewer.levels.get("staff", False)})

    async def social_post(request):
        try:
            if request.method != "POST":
                raise ActionError("Use POST.", 405)
            viewer = viewer_for(bot, g, request)
            if not viewer.session:
                raise ActionError("Log in with Discord to post.", 401)
            if not hmac.compare_digest(request.headers.get("X-CSRF", ""), viewer.csrf or ""):
                raise ActionError("Your session expired. Refresh the page and try again.", 403)
            if not viewer.ok:
                raise ActionError("You need to be in the PFO Discord to post.", 403)
            if not rate_ok(f"social:{viewer.user_id}", 6, 3600):
                raise ActionError("You can post 5 times an hour. Try again a bit later.", 429)
            form = await request.post()
            text = str(form.get("text") or "")
            event = str(form.get("event") or "")[:80] or None
            image = None
            upload = form.get("image")
            if upload is not None and getattr(upload, "file", None):
                image = save_upload(g, upload.file.read(5 * 1024 * 1024 + 1))
            gd = guild()
            ok, message, post_id = g["social_create"](gd, viewer.user_id, text, image, event)
            if ok and "log_task_event" in g:
                g["log_task_event"](gd.id, viewer.user_id, "web_social", post_id)
            if not ok:
                raise ActionError(message)
            await g["post_social_to_discord"](gd, post_id)
            return jres({"ok": True, "id": post_id, "message": "Posted, and shared in #social-media."})
        except ActionError as error:
            return jres({"ok": False, "message": error.message}, error.status)

    @action_route(bot, g, bucket="vote", limit=60, window=60)
    async def social_vote(viewer, body, request):
        value = 1 if _int(body.get("value")) == 1 else -1
        post_id = _int(body.get("post_id"), 0)
        if not g["discipline_query"]("SELECT 1 FROM social_posts WHERE id = ? AND deleted = 0", (post_id,)):
            raise ActionError("That post was removed.")
        now = g["social_vote"](post_id, viewer.user_id, value)
        likes, dislikes, _ = g["social_counts"](post_id)
        return {"ok": True, "mine": now, "likes": likes, "dislikes": dislikes}

    @action_route(bot, g, bucket="comment", limit=10, window=60)
    async def social_comment(viewer, body, request):
        ok, message = g["social_comment"](guild(), _int(body.get("post_id"), 0), viewer.user_id, str(body.get("text", "")))
        if not ok:
            raise ActionError(message)
        return {"ok": True, "message": message, "name": viewer.member.display_name}

    @action_route(bot, g, bucket="report", limit=10, window=600)
    async def social_report(viewer, body, request):
        g["social_report"](_int(body.get("post_id"), 0), viewer.user_id)
        return {"ok": True, "message": "Thanks. Staff will take a look."}

    @action_route(bot, g, bucket="remove", limit=30, window=60)
    async def social_remove(viewer, body, request):
        post_id = _int(body.get("post_id"), 0)
        comment_id = _int(body.get("comment_id"))
        rows = g["discipline_query"]("SELECT * FROM social_posts WHERE id = ?", (post_id,))
        if not rows:
            raise ActionError("Post not found.")
        own = rows[0]["user_id"] == viewer.user_id
        if comment_id:
            com = g["discipline_query"]("SELECT * FROM social_comments WHERE id = ?", (comment_id,))
            own = bool(com) and com[0]["user_id"] == viewer.user_id
        if not (own or viewer.levels["staff"]):
            raise ActionError("Only staff or the person who posted it can remove it.")
        await g["social_remove"](guild(), post_id, comment_id)
        return {"ok": True, "message": "Removed."}

    async def media(request):
        name = request.match_info.get("name", "")
        if not re.fullmatch(r"[0-9a-f]{24}\.(jpg|png|gif|webp)", name):
            raise web.HTTPNotFound()
        path = os.path.join(media_dir(g), name)
        if not os.path.exists(path):
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "public, max-age=604800", "X-Content-Type-Options": "nosniff"})

    for path, handler in (("/api/signup", signup), ("/api/follow", follow), ("/api/bet", bet), ("/api/h2h", h2h), ("/api/suggest", suggest), ("/api/suggestions", ideas_change), ("/api/bets/cashout", cashout), ("/api/bets/refund", bet_refund),
                          ("/api/fantasy", fantasy_action), ("/api/shop/buy", shop_buy), ("/api/social/post", social_post),
                          ("/api/social/vote", social_vote), ("/api/social/comment", social_comment),
                          ("/api/social/report", social_report), ("/api/social/remove", social_remove)):
        app.router.add_post(path, handler)
    for path, handler in (("/api/following", following), ("/api/odds", odds), ("/api/bets/me", my_bets),
                          ("/api/fantasy/me", fantasy_me), ("/api/members", members_search), ("/api/social/feed", social_feed),
                          ("/media/{name}", media)):
        app.router.add_get(path, handler)


# ============================================================
# PAGES ADDED WITH LOGINS
#   Public (cached, the same for everyone): shop, social, records,
#   awards, the week, get the app.
#   Personal (built for each visitor, never cached): My PFO, staff
#   dashboard, site stats.
# ============================================================

def twitch_bar(ctx):
    """The red LIVE bar on every page while PFO is streaming."""
    try:
        rows = ctx.q("SELECT * FROM twitch_state WHERE id = 1")
    except Exception:
        return ""
    if not rows or not rows[0]["live"] or not TWITCH_URL:
        return ""
    row = rows[0]
    viewers = f' · {row["viewers"]:,} watching' if row["viewers"] else ""
    return (f'<a class="livebar" href="/live#watch"><span class="dot dot-red" aria-hidden="true"></span>'
            f'<b>PFO IS LIVE</b><span class="livebar-t">{esc(row["title"] or "Watch on Twitch")}{viewers}</span>'
            f'<span class="livebar-go">WATCH →</span></a>')


def twitch_channel():
    match = re.search(r"twitch\.tv/([A-Za-z0-9_]+)", TWITCH_URL or "")
    return match.group(1) if match else None


def twitch_player(ctx):
    try:
        rows = ctx.q("SELECT * FROM twitch_state WHERE id = 1")
    except Exception:
        return ""
    channel = twitch_channel()
    if not rows or not rows[0]["live"] or not channel:
        return ""
    host = re.sub(r"^https?://", "", SITE_URL or "prestigefightingorg.com").split("/")[0].split(":")[0]
    return f"""
  <section class="block watch" id="watch" aria-label="Watch live">
    <div class="head-t rv"><span class="eyebrow"><span class="dot dot-red" aria-hidden="true"></span> ON TWITCH NOW</span><h2 class="d h-m">WATCH LIVE</h2></div>
    <div class="watch-frame"><iframe src="https://player.twitch.tv/?channel={esc(channel)}&parent={esc(host)}&muted=true"
      title="PFO on Twitch" allowfullscreen loading="lazy"></iframe></div>
    <p class="note"><a href="{esc(TWITCH_URL)}" rel="noopener" target="_blank">Open on Twitch →</a></p>
  </section>"""


def login_box(text, path):
    if not LOGIN_ON:
        return f'<p class="muted">{esc(text)} Logging in isn\'t switched on yet.</p>'
    return (f'<div class="loginbox rv"><p>{esc(text)}</p>'
            f'<a class="btn btn-gold" href="/login?next={quote(path, safe="")}">LOG IN WITH DISCORD</a>'
            f'<p class="note">Only asks Discord for your username and picture.</p></div>')


def pts(n):
    return f"{n:,}"


def coin_reason(reason):
    """A friendly label for a coin ledger line."""
    r = reason or ""
    table = [
        ("daily", "Daily spin"), ("cards:upgrade", "Card upgrade"), ("cards:sell", "Sold cards"), ("task:", "Weekly task"), ("bet:", "Bet paid out"), ("stake:", "Bet placed"),
        ("h2h:", "Head-to-head bet"), ("chatlevel:", "Chat level reward"),
        ("shoprefund:", "Shop refund"), ("shop:", "Shop"), ("loot:", "Loot drop"), ("fight:", "Fight pay"),
        ("ach:", "Achievement"), ("fantasy", "Fantasy prize"), ("gift", "Gift"), ("bounty", "Bounty"),
        ("jackpot", "Jackpot"), ("staff:", "From staff"), ("admin:", "From staff"), ("box", "Mystery box"),
    ]
    for start, label in table:
        if r.startswith(start) or (start.endswith(":") is False and start in r):
            return label
    return r.split(":")[0].replace("_", " ").capitalize() or "Coins"


def find_next_fight(ctx, user_id):
    """(opponent_id, event name, when unix or None, spot) for a card they're on that isn't finished."""
    try:
        for notice in ctx.q("SELECT * FROM card_notices WHERE guild_id = ? ORDER BY id DESC LIMIT 4", (ctx.gid,)):
            created = datetime.fromisoformat(str(notice["created_at"]).replace("Z", "+00:00")).timestamp()
            if time.time() - created > 10 * 86400:
                continue
            logged, _ = ctx.notice_fights(ctx.gid, notice)
            done = {frozenset((f["winner_id"], f["loser_id"])) for f in logged}
            for a, b, spot in ctx.active_layout(notice):
                if user_id in (a, b) and frozenset((a, b)) not in done:
                    raw = str(row_get(notice, "event_date" if notice["kind"] == "live_card" else "deadline", ""))
                    name = row_get(notice, "event") or ("Live Card" if notice["kind"] == "live_card" else "Fight Night")
                    return (b if a == user_id else a), name, (int(raw) if raw.isdigit() else None), spot
    except Exception:
        traceback.print_exc()
    return None


def signup_cards(ctx, viewer):
    out = ""
    for signup_type in ("live_card", "fight_night"):
        session = ctx.get_active_session(ctx.gid, signup_type)
        if not session:
            continue
        try:
            title = ctx.signup_title(signup_type, session["id"])
        except Exception:
            title = ctx.SIGNUP_INFO[signup_type]["title"]
        signed = ctx.is_signed_up(session["id"], viewer.user_id)
        count = ctx.get_signup_count(session["id"])
        closes = row_get(session, "closes_at")
        if viewer.levels["fighter"]:
            button = (f'<button class="btn {"btn-ghost" if signed else "btn-gold"} btn-sm" type="button" data-signup="{session["id"]}" '
                      f'data-signed="{1 if signed else 0}">{"WITHDRAW" if signed else "SIGN UP"}</button>')
        else:
            button = '<span class="muted">Get the Fighter role in Discord to sign up.</span>'
        out += (f'<div class="sucard{" sucard-on" if signed else ""}"><span class="eyebrow-grey">{"YOU\'RE SIGNED UP" if signed else "SIGN-UPS OPEN"}</span>'
                f'<span class="d sucard-t">{esc(title)}</span>'
                f'<span class="muted"><span data-count-for="{session["id"]}">{count}</span> signed up'
                f'{" · closes " + when_html(closes) if closes else ""}</span>{button}</div>')
    return out


# ------------------------------------------------------------
# My PFO
# ------------------------------------------------------------

def render_me(ctx, viewer, query):
    uid = viewer.user_id
    gid = ctx.gid
    member = viewer.member
    name = clean_name(ctx, member.display_name)
    wallet = ctx.get_wallet(gid, uid)
    stats = stats_for(ctx, uid)
    fights = stats["fights"] if stats else []
    division = main_division(ctx, uid)
    rank = rank_in(ctx, uid, division) if division else None

    # ---------- hero ----------
    chips = chip("COINS", f'{wallet["balance"]:,}', "gold")
    if stats and fights:
        chips += chip("RECORD", esc(ctx.stats_record(stats)))
    if division:
        chips += chip(division.upper(), esc(rank_label(rank)) if rank is not None else "UNRANKED")
    try:
        if ctx.is_prospect(stats) and not ctx.is_any_champion(gid, uid):
            chips += chip("TAG", "🌱 PROSPECT")
    except Exception:
        pass
    links = ""
    if fights or ctx.get_user_rankings(gid, uid):
        links += f'<a class="btn btn-ghost btn-sm" href="{fighter_url(uid)}">MY FIGHTER PAGE</a>'
    links += '<a class="btn btn-ghost btn-sm" href="/shop">SHOP</a><a class="btn btn-ghost btn-sm" href="/me/cards">MY CARDS</a><a class="btn btn-ghost btn-sm" href="/app">GET THE APP</a>'
    hero = f"""
<section class="mehero">
  <div class="wrap mehero-in">
    {avatar_html(ctx, uid, name, 'av av-hero')}
    <div class="mehero-t">
      <span class="eyebrow">MY PFO</span>
      <h1 class="d h-l">{esc(name.upper())}</h1>
      <div class="evchips l-up">{chips}</div>
      <div class="btns">{links}</div>
    </div>
  </div>
</section>"""

    blocks = []

    # ---------- daily spin ----------
    if "do_spin" in ctx.g:
        try:
            can, _, streak = ctx.spin_status(gid, uid)
            prizes = json.dumps([[p[2], "#%02x%02x%02x" % c] for p, c in zip(ctx.SPIN_PRIZES, ctx.SPIN_COLOURS)])
            odds = " · ".join(f"{p[2]} {p[3]:g}%" for p in ctx.SPIN_PRIZES)
            state = ("Your free spin is ready." if can else f"You've spun today. Next spin {when_html(ctx.next_spin_unix())}.")
            blocks.append(("DAILY SPIN", "spin",
                           f'<div class="spinbox"><div class="spinwheel"><span class="spinptr" aria-hidden="true"></span>'
                           f'<canvas data-spinwheel=\'{esc(prizes)}\' width="560" height="560" aria-label="Daily spin wheel"></canvas></div>'
                           f'<div class="spinside"><p class="muted" data-spinstate>{state}</p>'
                           f'<p class="muted">Spin streak <b class="gold">{streak}</b> · every {ctx.SPIN_STREAK_DAYS}th day in a row, '
                           f'nothing below {ctx.SPIN_STREAK_MIN} coins.</p>'
                           f'<button class="btn btn-gold" type="button" data-spin{"" if can else " disabled"}>{"SPIN" if can else "COME BACK TOMORROW"}</button>'
                           f'<p class="note">{esc(odds)}</p></div></div>'))
        except Exception:
            traceback.print_exc()

    # ---------- next fight + sign-ups ----------
    nxt = find_next_fight(ctx, uid)
    fight_html = ""
    if nxt:
        opp, event, when, spot = nxt
        fight_html = (f'<div class="nextfight"><span class="eyebrow-grey">YOUR NEXT FIGHT · {esc(event.upper())}'
                      f'{" · " + esc(spot_label(spot)) if spot else ""}</span>'
                      f'<div class="nf-row">{avatar_html(ctx, uid, name, "av")}<span class="d">{esc(name)}</span><span class="d nf-vs">VS</span>'
                      f'<span class="d">{name_link(ctx, opp, fighter_name(ctx, opp))}</span>{avatar_html(ctx, opp, fighter_name(ctx, opp), "av")}</div>'
                      + (f'<span class="muted">{when_html(when)} · <span data-countdown-small="{when}"></span></span>' if when else "")
                      + f'<a class="btn btn-ghost btn-sm" href="/compare?a={uid}&b={opp}">TALE OF THE TAPE</a></div>')
    signups = signup_cards(ctx, viewer)
    if fight_html or signups:
        blocks.append(("FIGHTING", "fight", fight_html + (f'<div class="sugrid">{signups}</div>' if signups else "")))

    # ---------- my fighter ----------
    if stats and fights:
        form = ""
        for fight in fights[-5:]:
            if fight["method"] == "NC":
                r, cls = "NC", "pill-nc"
            elif fight["method"] == "DRAW":
                r, cls = "D", "pill-d"
            elif ctx.fight_is_win_for(fight, uid):
                r, cls = "W", "pill-w"
            else:
                r, cls = "L", "pill-l"
            form += f'<span class="pill {cls}">{r}</span>'
        last = "".join(result_row(ctx, f, i) for i, f in enumerate(reversed(fights[-3:])))
        wins_by = stats["wins_by"]
        tiles = "".join(f'<div class="ftile"><span class="d ftile-v">{esc(v)}</span><span class="num-l">{label}</span></div>' for label, v in (
            ("KO / TKO", wins_by.get("KO/TKO", 0)), ("SUBS", wins_by.get("SUB", 0)), ("DECISIONS", wins_by.get("DEC", 0)),
            ("STREAK", stats["streak"] or "–")))
        blocks.append(("MY FIGHTER", "fighter",
                       f'<div class="mefighter"><span class="d fhero-record">{esc(ctx.stats_record(stats))}</span>'
                       f'<span class="form">{form}</span></div><div class="ftiles ftiles-4">{tiles}</div>'
                       f'<h3 class="sec-h">LAST FIGHTS</h3><div class="list">{last}</div>'))

    # ---------- bets ----------
    blocks.append(("MY BETS", "bets", '<div data-mybets><p class="muted">Loading your bets…</p></div>'
                   '<p class="note"><a href="/sportsbook">Go to the sportsbook →</a> Coins are points only and have no money value.</p>'))

    # ---------- bet stats ----------
    if "bet_stats" in ctx.g:
        try:
            bs = ctx.bet_stats(gid, uid)
            if bs["won"] + bs["lost"] + bs["cashed"]:
                place, total = ctx.bet_profit_rank(gid, uid)
                sign = "+" if bs["profit"] >= 0 else ""
                tiles = "".join(f'<div class="ftile"><span class="d ftile-v">{esc(v)}</span><span class="num-l">{label}</span></div>' for label, v in (
                    ("PROFIT", f"{sign}{bs['profit']:,}"), ("HIT RATE", f"{bs['hit']}%"),
                    ("RETURN", f"{'+' if (bs['roi'] or 0) >= 0 else ''}{bs['roi']}%" if bs["roi"] is not None else "–"),
                    ("BEST RUN", bs["best_run"])))

                def rate(won, lost):
                    return f"{won}-{lost} · {round(100 * won / (won + lost))}%" if won + lost else "–"
                rows_html = "".join(f'<li><span class="prank-who">{esc(k)}</span><span class="prank-v tab">{rate(*v)}</span></li>'
                                    for k, v in list(bs["kinds"].items()) + list(bs["picks"].items()))
                high = []
                if bs["biggest"]:
                    b = bs["biggest"]
                    high.append(f'Biggest win <b class="gold">+{b["payout"] - b["stake"]:,}</b> ({b["stake"]:,} @ {b["odds"]:.2f})')
                if bs["best_odds"]:
                    high.append(f'Best odds landed <b class="gold">{bs["best_odds"]["odds"]:.2f}</b>')
                if bs["favourite"]:
                    f = bs["favourite"]
                    high.append(f'Backs most <b>{esc(clean_name(ctx, f["name"]))}</b> ({f["times"]}×, {f["won"]}-{f["lost"]})')
                cashed_text = f", cashed out {bs['cashed']}" if bs["cashed"] else ""
                blocks.append(("BET STATS", "betstats",
                               f'<div class="ftiles ftiles-4">{tiles}</div>'
                               f'<p class="muted" style="margin-top:12px">{" · ".join(high)}</p>'
                               f'<ol class="prank prank-plain">{rows_html}</ol>'
                               f'<p class="note">{f"#{place} of {total} for profit in PFO. " if place else ""}'
                               f'Won {bs["won"]}, lost {bs["lost"]}{cashed_text}. '
                               'Settled bets only, refunds don\'t count. Same as /betstats in Discord.</p>'))
        except Exception:
            traceback.print_exc()

    # ---------- fantasy ----------
    team = ctx.fantasy_team(gid, uid)
    players, _, per_pick = ctx.fantasy_scores(gid)
    order = sorted(players.items(), key=lambda item: -item[1])
    place = next((i for i, (u, _) in enumerate(order, start=1) if u == uid), None)
    picks = "".join(f'<span class="tpick{" cap" if p["captain"] else ""}">{"★ " if p["captain"] else ""}{esc(fighter_name(ctx, p["fighter_id"]))}'
                    f'<b>{per_pick.get((uid, p["fighter_id"]), 0)}</b></span>' for p in team)
    fantasy_html = (f'<div class="mefan"><span class="d fan-big">{players.get(uid, 0)} PTS</span>'
                    f'<span class="muted">{("#" + str(place) + " of " + str(len(order))) if place else "Not ranked yet"}</span></div>'
                    f'<div class="tpicks">{picks or "<span class=muted>No team yet.</span>"}</div>'
                    f'<div class="btns"><a class="btn btn-gold btn-sm" href="/fantasy#myteam">{"MANAGE MY TEAM" if team else "MAKE A TEAM"}</a></div>')
    blocks.append(("MY FANTASY", "fantasy", fantasy_html))

    # ---------- tasks ----------
    try:
        week, end, rows, bonus_ready, bonus_claimed = ctx.task_status(gid, uid)
        items = ""
        claimable = 0
        for key, emoji, text, done, needed, reward, finished, claimed in rows:
            pct = round(100 * done / needed) if needed else 0
            claimable += reward if finished and not claimed else 0
            items += (f'<li class="task{" task-done" if finished else ""}"><span class="task-e" aria-hidden="true">{emoji}</span>'
                      f'<span class="task-t">{esc(text)}<span class="task-bar"><span style="width:{pct}%"></span></span></span>'
                      f'<span class="task-v tab">{"✓ " if claimed else ""}{done}/{needed} · {reward:,}</span></li>')
        streak = ctx.task_streak(gid, uid, week) if getattr(ctx, "task_streak", None) else 0
        if bonus_ready and not bonus_claimed:
            claimable += ctx.WEEKLY_BONUS
            if streak + 1 >= ctx.TASK_STREAK_WEEKS:
                claimable += ctx.TASK_STREAK_BONUS
        starter_html = ""
        for key, emoji, text, done, needed, reward, finished, _ in (ctx.starter_status(gid, uid) if getattr(ctx, "starter_status", None) else []):
            claimable += reward if finished else 0
            starter_html += (f'<li class="task{" task-done" if finished else ""}"><span class="task-e" aria-hidden="true">{emoji}</span>'
                             f'<span class="task-t">{esc(text)}<span class="task-bar"><span style="width:{100 if finished else 0}%"></span></span></span>'
                             f'<span class="task-v tab">{"ready" if finished else "not yet"} · {reward:,}</span></li>')
        button = (f'<button class="btn btn-gold btn-sm" type="button" data-claim-tasks>CLAIM {claimable:,} COINS</button>' if claimable
                  else '<span class="muted">Nothing to claim right now.</span>')
        streak_note = (f" You're on a {streak}-week streak: get this week's bonus for +{ctx.TASK_STREAK_BONUS:,} more." if streak + 1 >= ctx.TASK_STREAK_WEEKS
                       else f" Get the bonus {ctx.TASK_STREAK_WEEKS} weeks running for +{ctx.TASK_STREAK_BONUS:,} each week.")
        blocks.append(("WEEKLY TASKS", "tasks", f'<p class="muted">New tasks {when_html(end)}. Finish {ctx.WEEKLY_BONUS_TASKS} for a '
                                                 f'{ctx.WEEKLY_BONUS:,} coin bonus.{streak_note}</p><ul class="tasks">{items}</ul>'
                                                 + (f'<p class="num-l" style="margin-top:14px">STARTER TASKS (ONCE ONLY)</p><ul class="tasks">{starter_html}</ul>' if starter_html else "")
                                                 + f'<div class="btns">{button}</div>'))
    except Exception:
        traceback.print_exc()

    # ---------- following ----------
    followed = ctx.followed_ids(gid, uid)
    follow_rows = ""
    for fid in followed:
        fstats = stats_for(ctx, fid)
        upcoming = find_next_fight(ctx, fid)
        sub = (f'Next: vs {esc(fighter_name(ctx, upcoming[0]))} · {esc(upcoming[1])}' if upcoming else
               esc(ctx.stats_record(fstats)) if fstats else "")
        follow_rows += (f'<li class="folrow">{avatar_html(ctx, fid, fighter_name(ctx, fid), "av")}'
                        f'<span class="folrow-t"><span class="d">{name_link(ctx, fid, fighter_name(ctx, fid))}</span><span class="muted">{sub}</span></span>'
                        f'<button class="btn btn-ghost btn-sm" type="button" data-follow="{fid}" data-on="1">FOLLOWING</button></li>')
    blocks.append(("FOLLOWING", "following", f'<ul class="follist">{follow_rows}</ul>' if follow_rows else
                   '<p class="muted">Follow fighters with the ★ Follow button on their page. Their next fights show up here and on your home page.</p>'))

    # ---------- achievements ----------
    try:
        achievements = ctx.check_achievements(gid, uid)
        got = sum(1 for _, a in achievements if a["unlocked_at"])
        cards = ""
        for key, a in sorted(achievements, key=lambda item: (not item[1]["unlocked_at"], item[0])):
            pct = round(100 * a["have"] / a["need"]) if a["need"] else 0
            cards += (f'<div class="ach ach-{a["rarity"]}{" ach-on" if a["unlocked_at"] else ""}"><span class="ach-e" aria-hidden="true">{a["emoji"]}</span>'
                      f'<span class="ach-t"><b>{esc(a["name"])}</b><span>{esc(a["how"])}</span>'
                      f'<span class="ach-bar"><span style="width:{pct}%"></span></span></span>'
                      f'<span class="ach-r">{esc(a["rarity"].upper())}<br>{ctx.ACHIEVEMENT_REWARDS[a["rarity"]]:,}</span></div>')
        blocks.append((f"MY ACHIEVEMENTS · {got}/{len(achievements)}", "achievements", f'<div class="achgrid">{cards}</div>'
                       '<p class="note">Only you can see these. Coins are paid once when you unlock one.</p>'))
    except Exception:
        traceback.print_exc()

    # ---------- items ----------
    try:
        owned = ctx.owned_items(gid, uid)
        states = {"unused": "Ready to use", "pending": "Waiting for staff", "approved": "Approved, staff are arranging it", "active": "Active"}
        item_rows = "".join(
            f'<li><span class="prank-who">{ctx.SHOP_ITEMS[r["item"]][1]} {esc(ctx.SHOP_ITEMS[r["item"]][0])}</span>'
            f'<span class="prank-v">{esc(states.get(r["status"], r["status"]))}{(" until " + when_html(r["expires_at"])) if r["expires_at"] else ""}</span></li>'
            for r in owned if r["item"] in ctx.SHOP_ITEMS)
        cos = ctx.get_cosmetics(gid, uid) or {}
        if cos.get("style"):
            cos = dict(cos)
            cos["style"] = ctx.PROFILE_STYLES.get(cos["style"], cos["style"]) + " (Discord and website)"
        extras = "".join(f'<span class="tpick">{esc(label)}: {esc(cos[key])}</span>' for key, label in
                         (("nickname", "Nickname"), ("badge", "Badge"), ("quote", "Quote"), ("style", "Profile theme")) if cos.get(key))
        blocks.append(("MY ITEMS", "items", (f'<ol class="prank prank-plain">{item_rows}</ol>' if item_rows else '<p class="muted">No items right now.</p>')
                       + (f'<div class="tpicks">{extras}</div>' if extras else "") + '<p class="note"><a href="/shop">Visit the shop →</a></p>'))
    except Exception:
        traceback.print_exc()

    # ---------- my themes ----------
    if "owned_themes" in ctx.g:
        try:
            mine = ctx.owned_themes(gid, uid)
            using = ctx.current_theme_raw(gid, uid)
            colours = dict(ctx.PROFILE_THEME_COLOURS)
            tiles = ""
            order = [k for k in ctx.PROFILE_STYLES if k not in ("gold", "glow", "booster")]
            for key in order + [None]:
                owned = key is None or key in mine
                name = ctx.PROFILE_STYLES[key] if key else "No theme"
                if key == "freedom":
                    swatch = "linear-gradient(90deg,#0A2247 40%,#B8202E 40% 55%,#F5F0E4 55% 70%,#B8202E 70% 85%,#F5F0E4 85%)"
                elif key == "newyear":
                    swatch = ("radial-gradient(circle at 24% 40%,#FFE8AA 0 2px,transparent 3px),radial-gradient(circle at 52% 62%,#FF7AC4 0 2px,transparent 3px),"
                              "radial-gradient(circle at 78% 34%,#7EC8FF 0 2px,transparent 3px),linear-gradient(90deg,#1E1654,#4A2A9A 70%,#F2C960)")
                elif key:
                    swatch = "#%06X" % colours.get(key, 0xC9A24A)
                else:
                    swatch = "#C9A24A"
                on = (key or None) == (using or None)
                if not owned:
                    button = ('<a class="btn btn-ghost btn-sm" href="/shop">IN THE SHOP</a>' if key in ctx.PROFILE_THEMES
                              else '<span class="muted small">Staff or winners only</span>')
                else:
                    button = (f'<button class="btn btn-sm {"btn-gold" if on else "btn-ghost"}" type="button" data-usetheme="{esc(key or "none")}"'
                              f'{" disabled" if on else ""}>{"USING" if on else "USE"}</button>')
                tiles += (f'<div class="mytheme{" on" if on else ""}{"" if owned else " locked"}"><span class="mt-sw" style="background:{swatch}"></span>'
                          f'<b class="d">{esc(name.upper())}</b>{button}</div>')
            blocks.append(("MY THEMES", "themes", f'<div class="mythemes">{tiles}</div>'
                           '<p class="note">Your theme changes your /profile in Discord and your fighter page here. Switch any time, free.</p>'))
        except Exception:
            traceback.print_exc()

    # ---------- awards ----------
    try:
        awards = ctx.awards_for_member(gid, uid)
        titles = {"fotn": "Fight of the Night", "potn": "Performance of the Night", "kotn": "Knockout of the Night"}
        if awards:
            rows_html = "".join(f'<li><span class="prank-who"><span class="award award-{a["award"]}">{a["award"].upper()}</span> {esc(titles.get(a["award"], a["award"]))}</span>'
                                f'<span class="prank-v">{esc(a["event"])}</span></li>' for a in awards[:20])
            blocks.append((f"MY AWARDS · {len(awards)}", "awards", f'<ol class="prank prank-plain">{rows_html}</ol>'))
    except Exception:
        traceback.print_exc()

    # ---------- coin history ----------
    ledger = ctx.q("SELECT * FROM coin_ledger WHERE guild_id = ? AND user_id = ? ORDER BY id DESC LIMIT 25", (gid, uid))
    if ledger:
        rows_html = "".join(f'<li><span class="prank-who">{esc(coin_reason(r["reason"]))}<span class="muted">{esc(short_day(r["created_at"]))}</span></span>'
                            f'<span class="prank-v tab {"green" if r["amount"] > 0 else "red"}">{"+" if r["amount"] > 0 else ""}{r["amount"]:,}</span></li>'
                            for r in ledger)
        blocks.append(("COIN HISTORY", "coins", f'<ol class="prank prank-plain">{rows_html}</ol>'
                                                '<p class="note">PFO Coins are points only. They can\'t be bought, sold or swapped for money.</p>'))

    nav = "".join(f'<a href="#me-{key}">{esc(title.split(" · ")[0])}</a>' for title, key, _ in blocks)
    sections = "".join(f'<section class="block bt mesec" id="me-{key}"><div class="head-t rv"><h2 class="d h-m">{esc(title)}</h2></div>{html_}</section>'
                       for title, key, html_ in blocks)
    body = hero + f'<div class="wrap"><nav class="mejump" aria-label="Sections">{nav}</nav>{sections}</div>'
    return page(ctx, "My PFO", "me", body, "Your PFO: fights, bets, fantasy, tasks and more.")


def render_home_panel(ctx, viewer):
    """The personal strip at the top of the home page (loaded by JS)."""
    uid = viewer.user_id
    cards = []
    nxt = find_next_fight(ctx, uid)
    if nxt:
        opp, event, when, _ = nxt
        cards.append(f'<a class="hp-card hp-fight" href="/compare?a={uid}&b={opp}"><span class="eyebrow-grey">YOUR NEXT FIGHT</span>'
                     f'<span class="d hp-big">VS {esc(fighter_name(ctx, opp).upper())}</span>'
                     f'<span class="muted">{esc(event)}{" · " + when_html(when) if when else ""}</span>'
                     + (f'<span class="hp-cd" data-countdown-small="{when}"></span>' if when else "") + '</a>')
    for signup_type in ("live_card", "fight_night"):
        session = ctx.get_active_session(ctx.gid, signup_type)
        if session and viewer.levels["fighter"] and not ctx.is_signed_up(session["id"], uid):
            try:
                title = ctx.signup_title(signup_type, session["id"])
            except Exception:
                title = ctx.SIGNUP_INFO[signup_type]["title"]
            cards.append(f'<div class="hp-card"><span class="eyebrow-grey">SIGN-UPS OPEN</span><span class="d hp-big">{esc(title.upper())}</span>'
                         f'<button class="btn btn-gold btn-sm" type="button" data-signup="{session["id"]}" data-signed="0">SIGN UP</button></div>')
    open_bets = ctx.q("SELECT COUNT(*) AS n, COALESCE(SUM(stake), 0) AS s FROM bets WHERE guild_id = ? AND user_id = ? AND status = 'open'",
                      (ctx.gid, uid))[0]
    if open_bets["n"]:
        cards.append(f'<a class="hp-card" href="/me#me-bets"><span class="eyebrow-grey">OPEN BETS</span>'
                     f'<span class="d hp-big">{open_bets["n"]} BET{"S" if open_bets["n"] != 1 else ""}</span>'
                     f'<span class="muted">{open_bets["s"]:,} coins riding · cash out from My PFO</span></a>')
    players, _, _ = ctx.fantasy_scores(ctx.gid)
    if ctx.fantasy_team(ctx.gid, uid):
        current = ctx.open_fantasy_round(ctx.gid)
        cards.append(f'<a class="hp-card" href="/fantasy#myteam"><span class="eyebrow-grey">MY FANTASY</span>'
                     f'<span class="d hp-big">{players.get(uid, 0)} PTS</span>'
                     f'<span class="muted">{("Swaps open · locks " + when_html(current["locks_at"])) if current else "Team set"}</span></a>')
    for fid in ctx.followed_ids(ctx.gid, uid)[:30]:
        upcoming = find_next_fight(ctx, fid)
        if upcoming:
            cards.append(f'<a class="hp-card" href="{fighter_url(fid)}"><span class="eyebrow-grey">★ FOLLOWING</span>'
                         f'<span class="d hp-big">{esc(fighter_name(ctx, fid).upper())}</span>'
                         f'<span class="muted">vs {esc(fighter_name(ctx, upcoming[0]))} · {esc(upcoming[1])}</span></a>')
        if len(cards) >= 6:
            break
    wallet = ctx.get_wallet(ctx.gid, uid)
    name = clean_name(ctx, viewer.member.display_name)
    return (f'<section class="homepanel" aria-label="Your PFO"><div class="wrap"><div class="hp-head">'
            f'<span class="d hp-hi">WELCOME BACK, {esc(name.upper())}</span><span class="muted">{wallet["balance"]:,} coins · <a href="/me">My PFO →</a></span></div>'
            f'<div class="hp-grid">{"".join(cards) or "<p class=muted>Nothing on for you right now. Follow fighters or make a fantasy team to see more here.</p>"}</div></div></section>')


# ------------------------------------------------------------
# Shop
# ------------------------------------------------------------

SHOP_TARGET = {"fight_request", "ranking_challenge", "callout", "bounty", "gift"}
SHOP_TEXT = {"quote": ("Your quote", 150), "nickname": ("Nickname", 32), "callout": ("Your message", 300),
             "early_swap": ("Who do you want to swap to?", 100), "interview": ("Anything staff should know? (optional)", 200)}
SHOP_AMOUNT = {"bounty", "gift"}
SHOP_ORDER = ["Fighter", "Profile & looks", "Media", "Betting", "Games"]
SHOP_RARITY = {"badge": "rare", "name_colour": "epic", "profile_style": "legendary", "spotlight": "legendary", "nickname": "epic",
               "quote": "rare", "bet_limit": "epic", "parlay_boost": "rare", "bet_insurance": "rare"}


def render_shop(ctx):
    groups = {}
    for key, (name, emoji, _, category, needs_staff, about) in ctx.SHOP_ITEMS.items():
        price, enabled = ctx.item_setting(ctx.gid, key)
        if not enabled:
            continue
        groups.setdefault(category, []).append((key, name, emoji, price, needs_staff, about))
    choices = {"badge": {b: b for b in ctx.BADGES}, "profile_style": dict(getattr(ctx, "PROFILE_THEMES", None) or ctx.PROFILE_STYLES), "name_colour": {c: c for c in ctx.NAME_COLOURS}}
    sections = ""
    for category in SHOP_ORDER + [c for c in groups if c not in SHOP_ORDER]:
        items = groups.get(category)
        if not items:
            continue
        cards = ""
        for i, (key, name, emoji, price, needs_staff, about) in enumerate(items):
            rarity = SHOP_RARITY.get(key)
            config = {"key": key, "name": name, "price": price, "target": key in SHOP_TARGET, "amount": key in SHOP_AMOUNT,
                      "text": SHOP_TEXT.get(key), "choices": choices.get(key), "staff": bool(needs_staff),
                      "min": price if key == "bounty" else 50 if key == "gift" else None, "fee": ctx.GIFT_FEE if key == "gift" else None}
            price_text = "Any amount" if key == "gift" else (f"From {price:,}" if key == "bounty" else f"{price:,}")
            cards += (f'<article class="shopitem {stagger(i, 3)}{" r-" + rarity if rarity else ""}">'
                      f'<span class="shop-e" aria-hidden="true">{emoji}</span>'
                      f'<div class="shop-t"><h3 class="d">{esc(name.upper())}</h3><p>{esc(about)}</p>'
                      f'<div class="shop-tags">{f"<span class=rar>{rarity.upper()}</span>" if rarity else ""}'
                      f'{"<span class=staffchk>STAFF CHECK</span>" if needs_staff else ""}</div></div>'
                      f'<div class="shop-buy"><span class="d shop-p">{price_text}</span>'
                      f'<button class="btn btn-gold btn-sm" type="button" data-buy=\'{esc(json.dumps(config))}\'>BUY</button></div></article>')
        sections += (f'<section class="block bt" aria-label="{esc(category)}"><div class="head-t rv"><h2 class="d h-m">{esc(category.upper())}</h2></div>'
                     f'<div class="shopgrid">{cards}</div></section>')
    hero = page_hero("SPEND YOUR PFO COINS", "SHOP", "SHOP",
                     play_tabs("shop") + '<div class="evchips l-up"><div class="evchip gold"><span class="evchip-l">YOUR COINS</span>'
                     '<span class="d evchip-v" data-my-coins>–</span></div></div>')
    note = ('<p class="note">Items marked STAFF CHECK go to staff first. If they say no, you get your coins back. '
            'Coins are points only and have no money value. You can also use /shop in Discord.</p>')
    body = hero + f'<div class="wrap">{sections}{note}</div>' + SHOP_DIALOG
    return page(ctx, "Shop", "shop", body, "The PFO shop: fighter perks, profile items, betting boosts and games.")


SHOP_DIALOG = """
<dialog class="pfo-dialog" id="buydialog" aria-labelledby="buyname">
  <form method="dialog" class="dlg-in" id="buyform">
    <h2 class="d h-s" id="buyname">BUY</h2>
    <p class="muted" id="buyabout"></p>
    <div class="dlg-field" data-f="target"><label for="buytarget">Who?</label>
      <input id="buytarget" type="search" autocomplete="off" placeholder="Type a name"><div class="dlg-results" id="buyresults"></div></div>
    <div class="dlg-field" data-f="amount"><label for="buyamount">How many coins?</label><input id="buyamount" type="number" inputmode="numeric" min="1" step="1"><span class="muted" id="buyfee"></span></div>
    <div class="dlg-field" data-f="choices"><label for="buychoice">Choose one</label><select id="buychoice"></select></div>
    <div class="dlg-field" data-f="text"><label for="buytext" id="buytextl">Text</label><textarea id="buytext" rows="3"></textarea></div>
    <p class="dlg-total" id="buytotal"></p>
    <div class="btns"><button class="btn btn-gold" type="button" id="buygo">BUY</button><button class="btn btn-ghost" value="cancel">CANCEL</button></div>
  </form>
</dialog>"""


# ------------------------------------------------------------
# Social
# ------------------------------------------------------------

def render_social(ctx):
    trending = ""
    try:
        rows = ctx.q("SELECT event, COUNT(*) AS n FROM social_posts WHERE guild_id = ? AND deleted = 0 AND hidden = 0 AND event IS NOT NULL "
                     "AND created_at > ? GROUP BY event ORDER BY n DESC LIMIT 6", (ctx.gid, int(time.time()) - 14 * 86400))
        trending = "".join(f'<span class="tpick">#{esc(r["event"])}<b>{r["n"]}</b></span>' for r in rows)
    except Exception:
        pass
    events = ctx.recent_events(ctx.gid)[:6]
    options = "".join(f'<option value="{esc(e)}">{esc(e)}</option>' for e in events)
    body = page_hero("POSTS FROM THE PFO COMMUNITY", "SOCIAL", "POST") + f"""
<div class="wrap soc-wrap">
  <section class="block soc-main" aria-label="Feed">
    <div class="soc-compose" id="compose" hidden>
      <textarea id="soctext" maxlength="500" rows="3" placeholder="What's on your mind? Predictions, callouts, reactions…"></textarea>
      <div class="soc-tools">
        <label class="btn btn-ghost btn-sm soc-photo">PHOTO<input type="file" id="socimg" accept="image/png,image/jpeg,image/gif,image/webp" hidden></label>
        <select id="socevent" aria-label="Tag a card"><option value="">Tag a card (optional)</option>{options}</select>
        <span class="muted" id="soccount">0/500</span>
        <button class="btn btn-gold btn-sm" type="button" id="socpost">POST</button>
      </div>
      <div id="socpreview"></div>
      <p class="note">Posts are shared in #social-media on the Discord too. Be decent: reported posts are hidden until staff check them.</p>
    </div>
    <div class="soc-login" id="soclogin" hidden>{login_box("Log in with Discord to post, like and comment.", "/social")}</div>
    <div class="ptabs soc-sort" role="tablist" aria-label="Sort posts">
      <button role="tab" aria-selected="true" data-sort="new">NEW</button><button role="tab" aria-selected="false" data-sort="top">TOP TODAY</button>
      <button role="tab" aria-selected="false" data-sort="fighters">FIGHTERS</button><button role="tab" aria-selected="false" data-sort="following">FOLLOWING</button>
    </div>
    <div id="feed" class="feed" aria-live="polite"><p class="muted">Loading posts…</p></div>
    <button class="btn btn-ghost" type="button" id="feedmore" hidden>LOAD MORE</button>
  </section>
  <aside class="soc-side">
    <div class="pbox"><h3 class="pbox-h">TRENDING CARDS</h3>{f'<div class="tpicks">{trending}</div>' if trending else '<p class="empty">Nothing tagged yet.</p>'}</div>
    <div class="pbox"><h3 class="pbox-h">ON DISCORD</h3><p class="muted">Every post shows up in #social-media with Like, Dislike and Comment buttons. Votes and comments from either place count in both.</p></div>
  </aside>
</div>"""
    return page(ctx, "Social", "social", body, "PFO Social: posts, reactions and callouts from the PFO community.")


# ------------------------------------------------------------
# Records & milestones
# ------------------------------------------------------------

def render_records(ctx):
    fights = ctx.q("SELECT * FROM fights WHERE guild_id = ? ORDER BY COALESCE(fight_date, substr(created_at,1,10)), id", (ctx.gid,))
    per = {}
    for fight in fights:
        for side, other in (("winner", "loser"), ("loser", "winner")):
            uid = fight[f"{side}_id"]
            if not uid:
                continue
            per.setdefault(uid, []).append(fight)

    def best(score, minimum=1):
        top = []
        for uid, items in per.items():
            value = score(uid, items)
            if value is not None and value >= minimum:
                top.append((value, uid))
        top.sort(key=lambda item: (-item[0], fighter_name(ctx, item[1]).lower()))
        return top[:5]

    def wins(uid, items, method=None):
        return sum(1 for f in items if f["winner_id"] == uid and f["method"] not in ("DRAW", "NC") and (method is None or f["method"] == method))

    def longest_streak(uid, items):
        run = top = 0
        for f in items:
            if f["method"] == "NC":
                continue
            if f["winner_id"] == uid and f["method"] != "DRAW":
                run += 1
                top = max(top, run)
            else:
                run = 0
        return top

    outcomes = ctx.all_title_outcomes(ctx.gid)
    defences = {}
    for f in fights:
        if outcomes.get(f["id"]) == "defence":
            defences[f["winner_id"]] = defences.get(f["winner_id"], 0) + 1

    records = [
        ("MOST WINS", best(lambda u, i: wins(u, i)), "wins"),
        ("LONGEST WIN STREAK", best(longest_streak, 2), "in a row"),
        ("MOST KO / TKO WINS", best(lambda u, i: wins(u, i, "KO/TKO")), "KOs"),
        ("MOST SUBMISSIONS", best(lambda u, i: wins(u, i, "SUB")), "subs"),
        ("MOST TITLE DEFENCES", sorted(((n, u) for u, n in defences.items()), key=lambda x: -x[0])[:5], "defences"),
        ("MOST ROUND 1 FINISHES", best(lambda u, i: sum(1 for f in i if f["winner_id"] == u and f["method"] in ("KO/TKO", "SUB") and f["round"] == 1)), "R1"),
        ("MOST FIGHTS", best(lambda u, i: sum(1 for f in i if f["method"] != "NC")), "fights"),
        ("MOST TITLE FIGHT WINS", best(lambda u, i: sum(1 for f in i if f["winner_id"] == u and f["title_fight"] and f["method"] not in ("DRAW", "NC"))), "title wins"),
    ]
    try:
        award_counts = {}
        for row in ctx.q("SELECT fight_awards.award, fight_awards.user_id, fights.winner_id FROM fight_awards JOIN fights ON fights.id = fight_awards.fight_id "
                         "WHERE fight_awards.guild_id = ?", (ctx.gid,)):
            uid = row["user_id"] or row["winner_id"]
            if uid:
                award_counts[uid] = award_counts.get(uid, 0) + 1
        records.append(("MOST AWARDS", sorted(((n, u) for u, n in award_counts.items()), key=lambda x: -x[0])[:5], "awards"))
    except Exception:
        pass

    cards = ""
    for i, (title, top, unit) in enumerate(records):
        if not top:
            continue
        value, holder = top[0]
        rest = "".join(f'<li><span class="prank-who">{name_link(ctx, u, fighter_name(ctx, u))}</span><span class="prank-v tab">{v}</span></li>' for v, u in top[1:])
        cards += (f'<article class="recard {stagger(i, 3)}"><span class="eyebrow-grey">{title}</span>'
                  f'<div class="recard-top">{avatar_html(ctx, holder, fighter_name(ctx, holder), "av av-md")}'
                  f'<span><span class="d recard-n">{name_link(ctx, holder, fighter_name(ctx, holder))}</span>'
                  f'<span class="d recard-v gold">{value} <small>{esc(unit.upper())}</small></span></span></div>'
                  f'{f"<ol class=prank-mini>{rest}</ol>" if rest else ""}</article>')

    # Bets and odds records
    money = ""
    try:
        upset = ctx.q("SELECT upset_alerts.odds, fights.* FROM upset_alerts JOIN fights ON fights.id = upset_alerts.fight_id "
                      "WHERE upset_alerts.guild_id = ? ORDER BY upset_alerts.odds DESC LIMIT 1", (ctx.gid,))
        if upset:
            u = upset[0]
            money += (f'<article class="recard"><span class="eyebrow-grey">BIGGEST UPSET</span><span class="d recard-v red">{u["odds"]:.2f}</span>'
                      f'<span>{name_link(ctx, u["winner_id"], fighter_name(ctx, u["winner_id"], u["winner_name"]))} def. '
                      f'{esc(fighter_name(ctx, u["loser_id"], u["loser_name"]))}</span><span class="muted">{esc(u["event"] or "")}</span></article>')
        bet = ctx.q("SELECT * FROM bets WHERE guild_id = ? AND status = 'won' ORDER BY payout - stake DESC LIMIT 1", (ctx.gid,))
        if bet:
            b = bet[0]
            money += (f'<article class="recard"><span class="eyebrow-grey">BIGGEST BET WIN</span><span class="d recard-v gold">+{b["payout"] - b["stake"]:,}</span>'
                      f'<span>{esc(player_name(ctx, b["user_id"]))}</span><span class="muted">{b["stake"]:,} at {b["odds"]:.2f}</span></article>')
        odds = ctx.q("SELECT * FROM bets WHERE guild_id = ? AND status = 'won' ORDER BY odds DESC LIMIT 1", (ctx.gid,))
        if odds:
            b = odds[0]
            money += (f'<article class="recard"><span class="eyebrow-grey">LONGEST ODDS WON</span><span class="d recard-v gold">{b["odds"]:.2f}</span>'
                      f'<span>{esc(player_name(ctx, b["user_id"]))}</span><span class="muted">{b["stake"]:,} → {b["payout"]:,}</span></article>')
    except Exception:
        traceback.print_exc()

    total = len(fights)
    finishes = sum(1 for f in fights if f["method"] in ("KO/TKO", "SUB"))
    strip = chip("FIGHTS LOGGED", f"{total:,}") + chip("FINISHES", f"{finishes:,}", "gold") + \
        chip("FINISH RATE", f"{round(100 * finishes / total) if total else 0}%") + chip("FIGHTERS", f"{len(per):,}")

    mile_rows = ""
    try:
        for m in ctx.q("SELECT * FROM milestones WHERE guild_id = ? ORDER BY at DESC LIMIT 40", (ctx.gid,)):
            text = re.sub(r"\*\*", "", m["text"])
            text = re.sub(r"<@!?(\d+)>", lambda x: player_name(ctx, int(x.group(1))), text)
            day = datetime.fromtimestamp(m["at"], timezone.utc)
            mile_rows += (f'<li class="mile {stagger(0)}"><span class="mile-e" aria-hidden="true">{esc(m["emoji"])}</span>'
                          f'<span class="mile-t">{esc(text)}</span><span class="muted">{day.day} {day:%b %Y}</span></li>')
    except Exception:
        pass

    body = page_hero("THE BEST EVER IN THE PFO", "RECORDS", "REC", f'<div class="evchips l-up">{strip}</div>') + f"""
<div class="wrap">
  <section class="block" aria-labelledby="rec-h"><div class="head-t rv"><span class="eyebrow">ALL TIME · LOGGED FIGHTS</span><h2 id="rec-h" class="d h-m">PFO RECORDS</h2></div>
    <div class="regrid">{cards or '<p class="empty">No fights logged yet.</p>'}</div></section>
  {f'<section class="block bt"><div class="head-t rv"><h2 class="d h-m">BETTING RECORDS</h2></div><div class="regrid">{money}</div></section>' if money else ''}
  <section class="block bt" aria-labelledby="mile-h"><div class="head-t rv"><span class="eyebrow">AS THEY HAPPEN</span><h2 id="mile-h" class="d h-m">MILESTONES</h2></div>
    {f'<ol class="miles">{mile_rows}</ol>' if mile_rows else '<p class="empty">Milestones show here as they happen: 10th wins, win streaks, title defence records and every 100th fight.</p>'}</section>
</div>"""
    return page(ctx, "Records", "records", body, "PFO all-time records and milestones.")


# ------------------------------------------------------------
# Awards
# ------------------------------------------------------------

AWARD_TITLES = {"fotn": "Fight of the Night", "potn": "Performance of the Night", "kotn": "Knockout of the Night"}


def render_awards(ctx):
    rows = ctx.q("""
        SELECT fight_awards.*, fights.winner_id, fights.loser_id, fights.winner_name, fights.loser_name, fights.method, fights.round,
               fights.division, fights.fight_date, fights.created_at AS fought_at
        FROM fight_awards JOIN fights ON fights.id = fight_awards.fight_id
        WHERE fight_awards.guild_id = ? ORDER BY fight_awards.id DESC""", (ctx.gid,))
    counts = {}
    by_kind = {k: {} for k in AWARD_TITLES}
    for r in rows:
        uids = [r["user_id"]] if r["user_id"] else ([r["winner_id"], r["loser_id"]] if r["award"] == "fotn" else [r["winner_id"]])
        for uid in uids:
            if uid:
                counts[uid] = counts.get(uid, 0) + 1
                if r["award"] in by_kind:
                    by_kind[r["award"]][uid] = by_kind[r["award"]].get(uid, 0) + 1

    def top(table):
        items = sorted(table.items(), key=lambda x: -x[1])[:8]
        return '<ol class="prank">' + "".join(f'<li><span class="prank-n">{i}</span><span class="prank-who">{name_link(ctx, u, fighter_name(ctx, u))}</span>'
                                              f'<span class="prank-v tab">{n}</span></li>' for i, (u, n) in enumerate(items, start=1)) + '</ol>' if items else ""

    boards = "".join(f'<div class="pbox rv2"><h3 class="pbox-h">{t}</h3>{top(table) or "<p class=empty>None yet.</p>"}</div>' for t, table in (
        ("MOST AWARDS", counts), ("MOST FOTN", by_kind["fotn"]), ("MOST POTN", by_kind["potn"]), ("MOST KOTN", by_kind["kotn"])))

    items = ""
    events = []
    for i, r in enumerate(rows):
        if r["event"] not in events:
            events.append(r["event"])
        who = (f'{name_link(ctx, r["winner_id"], fighter_name(ctx, r["winner_id"], r["winner_name"]))} <span class="def">VS</span> '
               f'{name_link(ctx, r["loser_id"], fighter_name(ctx, r["loser_id"], r["loser_name"]))}') if r["award"] == "fotn" else \
            name_link(ctx, r["user_id"] or r["winner_id"], fighter_name(ctx, r["user_id"] or r["winner_id"],
                      r["winner_name"] if not r["user_id"] or r["user_id"] == r["winner_id"] else r["loser_name"]))
        items += (f'<div class="row res awrow" data-kind="{esc(r["award"])}" data-event="{esc(r["event"])}">'
                  f'<span class="award award-{esc(r["award"])}">{esc(r["award"].upper())}</span>'
                  f'<span class="d res-who">{who}</span><span class="res-m {method_class(r["method"])}">{esc(method_short(ctx, r))}</span>'
                  f'<span class="res-w"><a href="{event_url(r["event"])}">{esc(r["event"].upper())}</a></span></div>')
    chips = '<button type="button" class="fchip" data-akind="" aria-pressed="true">ALL</button>' + "".join(
        f'<button type="button" class="fchip" data-akind="{k}" aria-pressed="false">{k.upper()}</button>' for k in AWARD_TITLES)
    event_select = '<select id="aevent" aria-label="Pick a card"><option value="">Every card</option>' + "".join(
        f'<option value="{esc(e)}">{esc(e)}</option>' for e in events) + '</select>'
    body = page_hero("FIGHT, PERFORMANCE AND KNOCKOUT OF THE NIGHT", "AWARDS", "AWARD",
                     f'<div class="filters l-up"><div class="fchips" role="group" aria-label="Award">{chips}</div>{event_select}</div>') + f"""
<div class="wrap">
  <section class="block" aria-label="Awards"><div class="list" id="alist">{items or '<p class="empty">No awards logged yet. Staff add them with /awards.</p>'}</div>
  <p class="empty" id="anone" hidden>No awards match.</p></section>
  <section class="block bt"><div class="head-t rv"><h2 class="d h-m">AWARD BOARDS</h2></div><div class="pgrid">{boards}</div></section>
</div>"""
    return page(ctx, "Awards", "awards", body, "Every PFO Fight, Performance and Knockout of the Night.")


# ------------------------------------------------------------
# Results with filters
# ------------------------------------------------------------

RESULT_FILTERS = ("d", "m", "t", "a", "u", "r1", "q", "p")


def results_filter_form(ctx, f):
    def opt(value, label, current):
        return f'<option value="{esc(value)}"{" selected" if current == value else ""}>{esc(label)}</option>'
    divisions = opt("", "All divisions", f.get("d", "")) + "".join(opt(w, w, f.get("d", "")) for w in ctx.DIVISION_NAMES)
    methods = "".join(opt(v, l, f.get("m", "")) for v, l in (("", "Any method"), ("KO/TKO", "KO / TKO"), ("SUB", "Submission"),
                                                              ("DEC", "Decision"), ("DRAW", "Draw"), ("NC", "No contest")))
    awards = "".join(opt(v, l, f.get("a", "")) for v, l in (("", "Any awards"), ("any", "Won an award"), ("fotn", "FOTN"), ("potn", "POTN"), ("kotn", "KOTN")))
    periods = "".join(opt(v, l, f.get("p", "")) for v, l in (("", "All time"), ("30", "Last 30 days"), ("90", "Last 3 months"), ("365", "Last year")))

    def box(key, label):
        return f'<label class="fbox"><input type="checkbox" name="{key}" value="1"{" checked" if f.get(key) else ""}> {label}</label>'
    return f"""
    <form class="rfilters l-up" method="get" action="/results">
      <input type="search" name="q" value="{esc(f.get('q', ''))}" placeholder="Fighter name" aria-label="Fighter name" maxlength="40">
      <select name="d" aria-label="Division">{divisions}</select>
      <select name="m" aria-label="Method">{methods}</select>
      <select name="a" aria-label="Awards">{awards}</select>
      <select name="p" aria-label="When">{periods}</select>
      {box("t", "Title fights")}{box("u", "Upsets")}{box("r1", "Round 1")}
      <button class="btn btn-gold btn-sm" type="submit">FILTER</button>
      {'<a class="btn btn-ghost btn-sm" href="/results">CLEAR</a>' if any(f.values()) else ''}
    </form>"""


def render_filtered_results(ctx, f, page_no=1):
    where = ["guild_id = ?"]
    params = [ctx.gid]
    if f.get("d") in ctx.DIVISION_NAMES:
        where.append("division = ?")
        params.append(f["d"])
    if f.get("m") in ("KO/TKO", "SUB", "DEC", "DRAW", "NC", "DQ"):
        where.append("method = ?")
        params.append(f["m"])
    if f.get("t"):
        where.append("title_fight = 1")
    if f.get("r1"):
        where.append("round = 1")
    if f.get("u"):
        where.append("id IN (SELECT fight_id FROM upset_alerts WHERE guild_id = ?)")
        params.append(ctx.gid)
    if f.get("a") in AWARD_TITLES:
        where.append("id IN (SELECT fight_id FROM fight_awards WHERE guild_id = ? AND award = ?)")
        params += [ctx.gid, f["a"]]
    elif f.get("a") == "any":
        where.append("id IN (SELECT fight_id FROM fight_awards WHERE guild_id = ?)")
        params.append(ctx.gid)
    if (f.get("p") or "").isdigit():
        since = (datetime.now(timezone.utc) - timedelta(days=int(f["p"]))).strftime("%Y-%m-%d")
        where.append("COALESCE(fight_date, substr(created_at,1,10)) >= ?")
        params.append(since)
    fights = ctx.q(f"SELECT * FROM fights WHERE {' AND '.join(where)} ORDER BY COALESCE(fight_date, substr(created_at,1,10)) DESC, id DESC",
                   tuple(params))
    q = (f.get("q") or "").strip().lower()
    if q:
        fights = [x for x in fights if q in fighter_name(ctx, x["winner_id"], x["winner_name"]).lower()
                  or q in fighter_name(ctx, x["loser_id"], x["loser_name"]).lower()]
    per = 40
    pages = max(1, -(-len(fights) // per))
    page_no = max(1, min(page_no, pages))
    shown = fights[(page_no - 1) * per: page_no * per]
    rows = ""
    last_event = None
    for i, fight in enumerate(shown):
        event = fight["event"] or nice_day(fight_day(fight))
        if event != last_event:
            rows += f'<h3 class="sec-h"><a href="{event_url(fight["event"])}">{esc(event.upper())}</a></h3>' if fight["event"] else f'<h3 class="sec-h">{esc(event.upper())}</h3>'
            last_event = event
        rows += result_row(ctx, fight, i)
    pager = ""
    if pages > 1:
        base = {k: v for k, v in f.items() if v}
        prev_link = f'<a class="btn btn-ghost" href="?{urlencode({**base, "page": page_no - 1})}">← NEWER</a>' if page_no > 1 else "<span></span>"
        next_link = f'<a class="btn btn-ghost" href="?{urlencode({**base, "page": page_no + 1})}">OLDER →</a>' if page_no < pages else "<span></span>"
        pager = f'<nav class="pager" aria-label="Pages">{prev_link}<span class="muted">Page {page_no} of {pages}</span>{next_link}</nav>'
    finishes = sum(1 for x in fights if x["method"] in ("KO/TKO", "SUB"))
    summary = f'<p class="muted rv">{len(fights)} fight{"s" if len(fights) != 1 else ""} · {finishes} finish{"es" if finishes != 1 else ""}</p>'
    body = page_hero("FILTERED RESULTS", "RESULTS", "DEF.", results_filter_form(ctx, f)) + \
        f'<div class="wrap"><section class="block">{summary}<div class="list">{rows or "<p class=empty>No fights match those filters.</p>"}</div></section>{pager}</div>'
    return page(ctx, "Results", "results", body, "PFO results, filtered.")


# ------------------------------------------------------------
# The week (weekly recap) /week?w=YYYY-MM-DD
# ------------------------------------------------------------

def week_bounds(ctx, monday_text=None):
    """(monday date, start unix, end unix) in UK time. Defaults to last week."""
    today = ctx.uk_now().date()
    this_monday = today - timedelta(days=today.weekday())
    monday = this_monday - timedelta(days=7)
    if monday_text:
        try:
            wanted = datetime.strptime(monday_text[:10], "%Y-%m-%d").date()
            monday = wanted - timedelta(days=wanted.weekday())
        except ValueError:
            pass
    start = int(ctx.to_utc(datetime.combine(monday, datetime.min.time())).timestamp())
    end = int(ctx.to_utc(datetime.combine(monday + timedelta(days=7), datetime.min.time())).timestamp())
    return monday, start, end, this_monday


def render_week(ctx, monday_text=None):
    monday, start, end, this_monday = week_bounds(ctx, monday_text)
    start_iso = datetime.fromtimestamp(start, timezone.utc).isoformat()
    end_iso = datetime.fromtimestamp(end, timezone.utc).isoformat()
    sunday = monday + timedelta(days=6)
    label = f"{monday.day} {monday:%b} – {sunday.day} {sunday:%b %Y}"
    current = monday >= this_monday

    fights = ctx.q("SELECT * FROM fights WHERE guild_id = ? AND created_at >= ? AND created_at < ? ORDER BY id", (ctx.gid, start_iso, end_iso))
    finishes = sum(1 for f in fights if f["method"] in ("KO/TKO", "SUB"))
    titles = sum(1 for f in fights if f["title_fight"])
    outcomes = ctx.all_title_outcomes(ctx.gid)

    # Results by event
    by_event = {}
    for f in fights:
        by_event.setdefault(f["event"] or "Other fights", []).append(f)
    results = ""
    for event, items in by_event.items():
        rows = ""
        for i, f in enumerate(items):
            rows += result_row(ctx, f, i)
            if outcomes.get(f["id"]) in ("new", "first"):
                rows += f'<div class="res-note gold">NEW {esc((f["division"] or "").upper())} CHAMPION</div>'
        head = f'<a href="{event_url(event)}">{esc(event.upper())}</a>' if event != "Other fights" else "OTHER FIGHTS"
        results += f'<h3 class="sec-h">{head}</h3><div class="list">{rows}</div>'

    # Title changes and milestones
    milestones = ""
    for m in ctx.q("SELECT * FROM milestones WHERE guild_id = ? AND at >= ? AND at < ? ORDER BY at", (ctx.gid, start, end)):
        text = re.sub(r"<@!?(\d+)>", lambda x: player_name(ctx, int(x.group(1))), m["text"].replace("**", ""))
        milestones += f'<li class="mile"><span class="mile-e" aria-hidden="true">{esc(m["emoji"])}</span><span class="mile-t">{esc(text)}</span></li>'
    for f in fights:
        if outcomes.get(f["id"]) in ("new", "first"):
            milestones += (f'<li class="mile"><span class="mile-e" aria-hidden="true">👑</span><span class="mile-t">'
                           f'{esc(fighter_name(ctx, f["winner_id"], f["winner_name"]))} is the new {esc(f["division"] or "")} champion</span></li>')

    # Awards
    awards = ""
    if fights:
        ids = [f["id"] for f in fights]
        for r in ctx.q(f"SELECT * FROM fight_awards WHERE guild_id = ? AND fight_id IN ({','.join('?' * len(ids))})", (ctx.gid, *ids)):
            fight = next(f for f in fights if f["id"] == r["fight_id"])
            who = (f'{esc(fighter_name(ctx, fight["winner_id"], fight["winner_name"]))} vs {esc(fighter_name(ctx, fight["loser_id"], fight["loser_name"]))}'
                   if r["award"] == "fotn" else esc(player_name(ctx, r["user_id"] or fight["winner_id"])))
            awards += f'<li><span class="prank-who"><span class="award award-{esc(r["award"])}">{esc(r["award"].upper())}</span> {who}</span></li>'

    # Bets of the week
    bets = ""
    for r in ctx.q("SELECT user_id, SUM(amount) AS profit FROM coin_ledger WHERE guild_id = ? AND (reason LIKE 'bet:%' OR reason LIKE 'stake:%') "
                   "AND created_at >= ? AND created_at < ? GROUP BY user_id HAVING SUM(amount) > 0 ORDER BY profit DESC LIMIT 5",
                   (ctx.gid, start_iso, end_iso)):
        bets += f'<li><span class="prank-who">{esc(player_name(ctx, r["user_id"]))}</span><span class="prank-v tab green">+{r["profit"]:,}</span></li>'

    # Fantasy
    fantasy = ""
    try:
        for a in ctx.q("SELECT * FROM fantasy_round_awards WHERE guild_id = ? AND awarded_at >= ? AND awarded_at < ?", (ctx.gid, start_iso, end_iso)):
            event = ctx.q("SELECT event FROM fantasy_rounds WHERE id = ?", (a["round_id"],))
            winners = json.loads(a["winners"] or "[]")
            fantasy += (f'<li><span class="prank-who">{" & ".join(esc(player_name(ctx, w)) for w in winners) or "–"}'
                        f'<span class="muted">{esc((event[0]["event"] if event else "") or "")}</span></span><span class="prank-v tab">{a["points"]} pts</span></li>')
    except Exception:
        pass

    # Next week
    nxt = ""
    try:
        event = next_event(ctx)
        if event:
            nxt = f'<p><span class="d h-s">{esc(event["name"].upper())}</span><br><span class="muted">{when_html(event["when"]) if event.get("when") else ""}</span></p>'
    except Exception:
        pass

    # Archive: every week with fights
    weeks = []
    for r in ctx.q("SELECT DISTINCT substr(created_at, 1, 10) AS d FROM fights WHERE guild_id = ? ORDER BY d DESC LIMIT 400", (ctx.gid,)):
        try:
            day = datetime.strptime(r["d"], "%Y-%m-%d").date()
        except ValueError:
            continue
        mon = day - timedelta(days=day.weekday())
        if mon not in weeks and mon < this_monday:
            weeks.append(mon)
    archive = "".join(f'<a class="fchip" href="/week?w={w.isoformat()}"{" aria-current=page" if w == monday else ""}>{w.day} {w:%b %y}</a>' for w in weeks[:30])

    def box(title, inner, wide=False):
        return f'<div class="pbox rv2{" pbox-wide" if wide else ""}"><h3 class="pbox-h">{title}</h3>{inner}</div>'

    strip = chip("FIGHTS", len(fights)) + chip("FINISHES", finishes, "gold") + (chip("TITLE FIGHTS", titles) if titles else "")
    body = page_hero("THE WEEK IN THE PFO" if not current else "THIS WEEK SO FAR", label.upper(), "WEEK", f'<div class="evchips l-up">{strip}</div>') + f"""
<div class="wrap">
  <section class="block" aria-label="Results"><div class="head-t rv"><h2 class="d h-m">RESULTS</h2></div>{results or '<p class="empty">No fights logged this week.</p>'}</section>
  <section class="block bt"><div class="pgrid">
    {box("MILESTONES & TITLES", f'<ol class="miles">{milestones}</ol>' if milestones else '<p class="empty">None this week.</p>')}
    {box("AWARDS", f'<ol class="prank prank-plain">{awards}</ol>' if awards else '<p class="empty">None this week.</p>')}
    {box("BETS OF THE WEEK", f'<ol class="prank prank-plain">{bets}</ol>' if bets else '<p class="empty">No winning bettors.</p>')}
    {box("FANTASY TOP SCORER", f'<ol class="prank prank-plain">{fantasy}</ol>' if fantasy else '<p class="empty">No fantasy round finished.</p>')}
    {box("NEXT UP", nxt or '<p class="empty">Nothing announced yet.</p>')}
  </div></section>
  <section class="block bt"><div class="head-t rv"><h2 class="d h-m">PAST WEEKS</h2></div><div class="fchips weekchips">{archive or '<p class="empty">No past weeks yet.</p>'}</div></section>
</div>"""
    return page(ctx, f"The week · {label}", "week", body, f"The PFO week, {label}: results, milestones, awards, bets and fantasy.")


# ------------------------------------------------------------
# Get the app (Add to Home Screen)
# ------------------------------------------------------------

def render_app(ctx):
    body = page_hero("PFO ON YOUR HOME SCREEN", "GET THE APP", "APP") + """
<div class="wrap">
  <section class="block"><div class="pgrid">
    <div class="pbox"><h3 class="pbox-h">IPHONE / IPAD</h3><ol class="steps"><li>Open this site in <b>Safari</b>.</li><li>Tap the <b>Share</b> button (the square with an arrow).</li>
      <li>Scroll down and tap <b>Add to Home Screen</b>.</li><li>Tap <b>Add</b>. PFO is now an app on your home screen.</li></ol></div>
    <div class="pbox"><h3 class="pbox-h">ANDROID</h3><ol class="steps"><li>Open this site in <b>Chrome</b>.</li><li>Tap the <b>⋮</b> menu.</li>
      <li>Tap <b>Install app</b> or <b>Add to Home screen</b>.</li><li>Confirm. Done.</li></ol>
      <button class="btn btn-gold btn-sm" type="button" id="installbtn" hidden>INSTALL NOW</button></div>
    <div class="pbox"><h3 class="pbox-h">COMPUTER</h3><ol class="steps"><li>In Chrome or Edge, look for the <b>install</b> icon at the end of the address bar.</li><li>Click it, then <b>Install</b>.</li></ol></div>
  </div><p class="note">It's the same website, it just opens full screen and loads faster. Nothing to download from an app store.</p></section>
</div>"""
    return page(ctx, "Get the app", "app", body, "Add PFO to your home screen.")


# ------------------------------------------------------------
# Staff dashboard /staff
# ------------------------------------------------------------

def discord_text_html(ctx, text):
    """Bot embed text → safe HTML (bold, small lines, mentions)."""
    out = []
    for line in (text or "").split("\n"):
        small = line.startswith("-# ")
        line = line[3:] if small else line
        line = re.sub(r"<@!?(\d+)>", lambda m: "@" + player_name(ctx, int(m.group(1))), line)
        line = re.sub(r"<a?:\w+:\d+>", "", line)
        safe = esc(line)
        safe = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", safe)
        safe = safe.replace("`", "")
        out.append(f'<span class="muted">{safe}</span>' if small else safe)
    return "<br>".join(out)


def render_staff(ctx, viewer, query):
    gid = ctx.gid
    blocks = []

    # Checklists
    lists = ""
    try:
        for notice, steps, finished in ctx.recent_checklists(ctx.guild):
            name = row_get(notice, "event") or ("Live Card" if notice["kind"] == "live_card" else "Fight Night")
            done = sum(1 for ok, _ in steps if ok)
            lis = "".join(f'<li class="{"ok" if ok else ""}"><span aria-hidden="true">{"✅" if ok else "⬜"}</span>{esc(text)}</li>' for ok, text in steps)
            lists += (f'<div class="pbox"><h3 class="pbox-h">{esc(name.upper())} · {done}/{len(steps)}</h3><ul class="checklist">{lis}</ul>'
                      f'{"<p class=green>All done.</p>" if finished else ""}</div>')
    except Exception:
        traceback.print_exc()
    blocks.append(("EVENT CHECKLIST", f'<div class="pgrid">{lists}</div>' if lists else '<p class="muted">No cards in the last 10 days.</p>'))

    # Shop requests
    reqs = ""
    for r in ctx.q("SELECT * FROM shop_items WHERE guild_id = ? AND (status = 'pending' OR (status = 'approved' AND item IN ({}))) ORDER BY id".format(
            ",".join("?" * len(ctx.REFUNDABLE_AFTER_APPROVAL))), (gid, *sorted(ctx.REFUNDABLE_AFTER_APPROVAL))):
        if r["item"] not in ctx.SHOP_ITEMS:
            continue
        lines = discord_text_html(ctx, "\n".join(ctx.request_lines(ctx.guild, r)))
        buttons = ""
        if r["status"] == "pending":
            buttons += f'<button class="btn btn-gold btn-sm" type="button" data-shopreq="{r["id"]}" data-ok="1">APPROVE</button>'
        buttons += f'<button class="btn btn-ghost btn-sm" type="button" data-shopreq="{r["id"]}" data-ok="0">REFUND</button>'
        reqs += (f'<div class="sreq"><div class="sreq-t">{lines}<span class="muted">{"Waiting" if r["status"] == "pending" else "Approved, being arranged"}'
                 f' · {when_html(r["created_at"])}</span></div><div class="btns">{buttons}</div></div>')
    blocks.append(("SHOP REQUESTS", reqs or '<p class="muted">Nothing waiting. Requests show in pfo-bot too, and both stay in sync.</p>'))

    # Loot today
    day_start = int(ctx.to_utc(datetime.combine(ctx.uk_now().date(), datetime.min.time())).timestamp())
    loot = ""
    for d in ctx.q("SELECT * FROM loot_drops WHERE guild_id = ? AND created_at >= ? ORDER BY created_at", (gid, day_start)):
        state = (f'grabbed by {esc(player_name(ctx, d["claimed_by"]))}' if d["claimed_by"] else d["status"])
        loot += f'<li><span class="prank-who">{when_html(d["created_at"])}</span><span class="prank-v">{esc(state)}</span></li>'
    try:
        planned = ctx.q("SELECT * FROM loot_schedule WHERE guild_id = ? AND done = 0 AND at >= ? ORDER BY at", (gid, int(time.time())))
        for p_ in planned:
            loot += f'<li><span class="prank-who">{when_html(p_["at"])}</span><span class="prank-v muted">planned</span></li>'
    except Exception:
        pass
    blocks.append(("LOOT TODAY", f'<ol class="prank prank-plain">{loot}</ol>' if loot else '<p class="muted">No drops yet today.</p>'))

    # Missing sign-ups
    missing = ""
    try:
        for member, missed, last_fight, last_signup in ctx.find_inactive_fighters(ctx.guild, minimum_missed=2)[:15]:
            missing += (f'<li><span class="prank-who">{esc(clean_name(ctx, member.display_name))}</span>'
                        f'<span class="prank-v tab">{missed} missed</span></li>')
    except Exception:
        traceback.print_exc()
    blocks.append(("MISSING SIGN-UPS", f'<ol class="prank prank-plain">{missing}</ol>' if missing else '<p class="muted">Everyone is signing up.</p>'))

    # Ratings
    try:
        table = ctx.compute_ratings(gid)
        top = sorted((e for e in table.values() if e.get("user_id") and ctx.guild.get_member(e["user_id"])), key=lambda e: -e["rating"])[:20]
        rows = "".join(f'<li><span class="prank-n">{i}</span><span class="prank-who">{name_link(ctx, e["user_id"], fighter_name(ctx, e["user_id"]))}'
                       f'<span class="muted">{e["fights"]} fights · peak {round(e["peak"])}</span></span><span class="prank-v tab">{round(e["rating"])}</span></li>'
                       for i, e in enumerate(top, start=1))
        blocks.append(("SKILL RATINGS · STAFF ONLY", f'<ol class="prank">{rows}</ol><p class="note">Elo from logged fights only (earlier /setrecord records are left out). '
                                                     'Use /rating in Discord for win chances between two fighters.</p>'))
    except Exception:
        traceback.print_exc()

    # Staff report (last week)
    try:
        embed = ctx.staff_report_embed(ctx.guild)
        text = (embed.description or "") + "".join(f"\n**{f.name}**\n{f.value}" for f in getattr(embed, "fields", []))
        blocks.append((esc((embed.title or "STAFF REPORT").upper()), f'<div class="sreport">{discord_text_html(ctx, text)}</div>'))
    except Exception:
        traceback.print_exc()

    # Mod+: errors
    if viewer.levels["mod"]:
        try:
            errs = ctx.q("SELECT place, kind, COUNT(*) AS n, MAX(at) AS last FROM error_log WHERE at > ? GROUP BY place, kind ORDER BY last DESC LIMIT 12",
                         (int(time.time()) - 86400,))
            rows = "".join(f'<li><span class="prank-who">{esc(e["place"])}<span class="muted">{esc(e["kind"])}</span></span>'
                           f'<span class="prank-v tab">{e["n"]}× · {when_html(e["last"])}</span></li>' for e in errs)
            blocks.append(("ERRORS · LAST 24 HOURS", f'<ol class="prank prank-plain">{rows}</ol>' if rows else '<p class="green">No errors in the last 24 hours.</p>'))
        except Exception:
            pass

    # Mod+: every staff fighter note, newest first, with search and type filter
    if viewer.levels["mod"]:
        try:
            kind = query.get("nk", "")
            search = (query.get("nq", "") or "").strip()[:60]
            sql = "SELECT * FROM staff_notes WHERE guild_id = ?"
            params = [gid]
            if kind in NOTE_KINDS:
                sql += " AND kind = ?"
                params.append(kind)
            rows = ctx.q(sql + " ORDER BY created_at DESC LIMIT 300", tuple(params))
            if search:
                low = search.lower()
                rows = [r for r in rows if low in r["text"].lower() or low in fighter_name(ctx, r["user_id"]).lower()]
            rows = rows[:80]
            filters = "".join(f'<a class="ntag nt-{k}{" on" if kind == k else ""}" href="/dashboard?nk={k}#notes">{esc(v)}</a>' for k, v in NOTE_KINDS.items())
            filters = f'<a class="ntag nt-all{" on" if not kind else ""}" href="/dashboard#notes">All</a>' + filters
            table = "".join(
                f'<tr><td class="nwho">{name_link(ctx, r["user_id"], fighter_name(ctx, r["user_id"]))}</td>'
                f'<td>{"📌 " if r["pinned"] else ""}{esc(r["text"])}</td>'
                f'<td><span class="ntag on nt-{esc(r["kind"])}">{esc(NOTE_KINDS.get(r["kind"], r["kind"]))}</span></td>'
                f'<td class="muted">{esc(player_name(ctx, r["author_id"]))}</td><td class="muted">{when_html(r["created_at"])}</td></tr>'
                for r in rows)
            inner = (f'<form class="nfilter" method="get" action="/dashboard#notes"><input class="ninput" name="nq" value="{esc(search)}" '
                     f'placeholder="Search notes or fighters…" aria-label="Search notes">'
                     f'{f"<input type=hidden name=nk value={esc(kind)}>" if kind else ""}<button class="btn btn-ghost btn-sm">SEARCH</button></form>'
                     f'<div class="ntags">{filters}</div>'
                     + (f'<div class="ntable"><table><thead><tr><th>FIGHTER</th><th>NOTE</th><th>TYPE</th><th>BY</th><th>WHEN</th></tr></thead>'
                        f'<tbody>{table}</tbody></table></div>' if table else '<p class="muted">No notes yet. Add them from a fighter\'s page.</p>')
                     + '<p class="note">Only Moderators and above can see these. Add, pin, edit and delete them on each fighter\'s page.</p>')
            blocks.append(('<span id="notes"></span>FIGHTER NOTES · MOD+ ONLY', inner))
        except Exception:
            traceback.print_exc()

    links = ('<a class="btn btn-gold btn-sm" href="/commentary">🎙️ COMMENTARY DESK</a>'
             '<a class="btn btn-ghost btn-sm" href="/results">RESULTS (EDIT)</a><a class="btn btn-ghost btn-sm" href="/rankings">RANKINGS (EDIT)</a>')
    if viewer.levels["mod"]:
        links = ('<a class="btn btn-gold btn-sm" href="/cardbuilder">🥊 CARD BUILDER</a><a class="btn btn-gold btn-sm" href="/eventdesk">📋 EVENT DESK</a>'
                 '<a class="btn btn-ghost btn-sm" href="/signupdms">SIGN-UP DMS</a><a class="btn btn-ghost btn-sm" href="/discipline">WARNINGS</a>') + links
    if viewer.levels["senior"]:
        links += '<a class="btn btn-ghost btn-sm" href="/chat-activity">CHAT ACTIVITY</a><a class="btn btn-ghost btn-sm" href="/stats">SITE STATS</a>'
    links += '<a class="btn btn-ghost btn-sm" href="/suggestions">SUGGESTIONS</a>'
    level = "HEAD MODERATOR+" if viewer.levels["senior"] else "MODERATOR" if viewer.levels["mod"] else "HELPER"
    sections = "".join(f'<section class="block bt"><div class="head-t rv"><h2 class="d h-m">{title}</h2></div>{inner}</section>' for title, inner in blocks)
    body = page_hero(f"STAFF · {level}", "STAFF", "STAFF", f'<div class="btns l-up">{links}</div>'
                     '<p class="muted l-up">Staff buttons also show on results, rankings and fighter pages while you\'re logged in. Everything you do is logged in pfo-bot.</p>') + \
        f'<div class="wrap">{sections}</div>'
    return page(ctx, "Staff", "staff", body, "PFO staff dashboard.")


# ------------------------------------------------------------
# Card builder /cardbuilder (Moderator+)
#
# Live sign-ups, who's fighting and who isn't, and a drag and drop card
# with a set number of fights on each section. The page talks to
# /api/cardbuilder and shares its drafts with /createfights.
# ------------------------------------------------------------

_builder_fighters = {}
BUILDER_FIGHTER_SECONDS = 45      # records and ranks shown in the builder are at most this old


def builder_fighter(ctx, user_id):
    hit = _builder_fighters.get((ctx.gid, user_id))
    if hit and time.time() - hit[0] < BUILDER_FIGHTER_SECONDS:
        return hit[1]
    profile = ctx.matchmaking_profile(ctx.guild, user_id)
    member = ctx.guild.get_member(user_id)
    rank = profile["rank"]
    flags = []
    if not member:
        flags.append("Left the server")
    if ctx.get_active_suspension(ctx.gid, user_id):
        flags.append("Suspended")
    if user_id in ctx.away_now(ctx.gid):
        flags.append("Away")
    info = {"id": str(user_id), "name": fighter_name(ctx, user_id), "avatar": avatar_url(ctx, user_id, 64) or "",
            "weight": profile["weight"] or "", "rank": "C" if rank == 0 else f"#{rank}" if rank else "",
            "record": profile["record"], "streak": profile["streak"] or "", "flags": flags}
    if len(_builder_fighters) > 600:
        _builder_fighters.clear()
    _builder_fighters[(ctx.gid, user_id)] = (time.time(), info)
    return info


def builder_index(ctx, viewer):
    """The first screen: sign-ups, unfinished cards and saved cards."""
    signups = []
    for kind in ("live_card", "fight_night"):
        session = ctx.get_latest_signup_session(ctx.gid, kind)
        if session:
            draft = ctx.draft_for_session(ctx.gid, session)
            signups.append({"type": kind, "title": ctx.SIGNUP_LABELS[kind].title(), "count": ctx.get_signup_count(session["id"]),
                            "open": bool(session["active"]), "draft": draft["event"] if draft else ""})
    drafts = []
    for row in ctx.open_card_drafts(ctx.gid, viewer.user_id):
        ready = sum(1 for bout in json.loads(row["bouts"]) if bout[0] and bout[1])
        drafts.append({"id": row["id"], "event": row["event"], "fights": ready, "at": row["updated_at"],
                       "by": player_name(ctx, row["author_id"]), "editing": bool(row["card_id"])})
    saved = []
    for row in ctx.q("SELECT * FROM fight_cards WHERE guild_id = ? ORDER BY id DESC LIMIT 12", (ctx.gid,)):
        bouts = ctx.saved_card_bouts(row["id"])
        # Only cards still to come are worth hiding or showing.
        ahead = time.time() - datetime.fromisoformat(row["created_at"]).timestamp() < 21 * 86400 and not ctx.event_fights(ctx.gid, row["event"])
        saved.append({"id": row["id"], "event": row["event"], "fights": len(bouts), "at": (row["created_at"] or "")[:10],
                      "public": (ctx.fight_card_public(row) or "no") if ahead else "",
                      "text": ctx.card_as_text(ctx.guild, row["event"], bouts, ctx.saved_card_sizes(row))})
    return {"ok": True, "signups": signups, "drafts": drafts, "saved": saved}


def builder_state(ctx, draft, known=""):
    """Everything the page shows for one card. Just {'same'} if nothing has changed since `known`."""
    signed = ctx.draft_signup_ids(ctx.guild, draft)
    session = ctx.get_session(draft["session_id"]) if draft["session_id"] else None
    key = f'{draft["rev"]}.{_hash(json.dumps([signed, bool(session and session["active"])]))[:12]}'
    if known == key:
        return {"ok": True, "same": True}
    bouts = json.loads(draft["bouts"])
    sizes = ctx.card_sizes(bouts, json.loads(draft["sizes"] or "null"))
    fighters = {str(uid): builder_fighter(ctx, uid) for uid in dict.fromkeys(signed + [u for bout in bouts for u in bout[:2] if u])}
    ratings, checks, profiles = None, {}, {}
    for a, b, _ in bouts:
        if not (a and b):
            continue
        warnings = ctx.card_fight_warnings(ctx.guild, a, b, profiles)
        if session:
            warnings += [f'{fighters[str(u)]["name"]} isn\'t signed up' for u in (a, b) if u not in signed]
        ratings = ratings if ratings is not None else ctx.compute_ratings(ctx.gid)
        chance = round(100 * ctx.win_chance(ctx.rating_for(ctx.gid, a, ratings), ctx.rating_for(ctx.gid, b, ratings)))
        checks[f"{a}-{b}"] = {"warnings": warnings, "chance": chance}
    return {
        "ok": True, "key": key, "id": draft["id"], "rev": draft["rev"], "event": draft["event"], "sizes": sizes,
        "bouts": [[str(a) if a else None, str(b) if b else None, w] for a, b, w in bouts],
        "signed": [str(uid) for uid in signed], "fighters": fighters, "checks": checks,
        "session": {"title": ctx.SIGNUP_LABELS[session["signup_type"]].title(), "open": bool(session["active"])} if session else None,
        "text": ctx.draft_as_text(ctx.guild, draft["event"], bouts, sizes),
        "editing": bool(draft["card_id"]), "max": ctx.CARD_MAX_FIGHTS, "weights": list(ctx.DIVISION_NAMES),
    }


def builder_clean(ctx, draft, body):
    """Checks a card sent by the page. Returns (event, bouts, sizes) or raises ActionError."""
    event = " ".join(str(body.get("event") or "").split())[:80]
    if not event:
        raise ActionError("Give the card a name.")
    raw, sizes = body.get("bouts"), body.get("sizes")
    if not isinstance(raw, list) or len(raw) > ctx.CARD_MAX_FIGHTS:
        raise ActionError(f"A card can have up to {ctx.CARD_MAX_FIGHTS} fights.")
    if (not isinstance(sizes, list) or len(sizes) != 3 or any(type(n) is not int or n < 0 for n in sizes) or sum(sizes) != len(raw)):
        raise ActionError("The fight numbers don't add up. Refresh the page and try again.")
    old = json.loads(draft["bouts"])
    known = {uid for bout in old for uid in bout[:2] if uid}
    seen, bouts = set(), []
    for bout in raw:
        if not isinstance(bout, list) or len(bout) != 3:
            raise ActionError("That card couldn't be read. Refresh the page and try again.")
        ids = [_int(uid, 0) if uid else None for uid in bout[:2]]
        for uid in ids:
            if uid is None:
                continue
            member = ctx.guild.get_member(uid)
            if uid not in known and (not member or member.bot):
                raise ActionError("One of those fighters isn't in the server.")
            if uid in seen:
                raise ActionError(f"{fighter_name(ctx, uid)} is on the card twice.")
            seen.add(uid)
        weight = bout[2]
        if weight == "auto":
            weight = ctx.auto_weight(ctx.gid, *ids) if all(ids) else None
        elif weight not in ctx.DIVISION_NAMES:
            weight = None
        bouts.append([*ids, weight if any(ids) else None])
    return event, bouts, sizes


def builder_auto(ctx, draft):
    """Fills the empty slots with suggested fights. Returns (added, left over), or (None, 0) if someone else changed the card."""
    bouts = json.loads(draft["bouts"])
    sizes = ctx.card_sizes(bouts, json.loads(draft["sizes"] or "null"))
    paired = {uid for bout in bouts for uid in bout[:2] if uid}
    blocked = paired | set(ctx.away_now(ctx.gid)) | {row["user_id"] for row in ctx.all_active_suspensions(ctx.gid)}
    suggested, _ = ctx.suggest_fights(ctx.guild, [uid for uid in ctx.draft_signup_ids(ctx.guild, draft) if uid not in blocked])
    new = [[a, b, weight or ctx.auto_weight(ctx.gid, a, b)] for weight, pairs in suggested.items() for a, b, _ in pairs]
    added = ctx.add_bouts_to_card(bouts, sizes, new, False)
    if added and not ctx.write_card_draft(draft["id"], draft["rev"], bouts=bouts, sizes=sizes):
        return None, 0
    return added, len(new) - added


def builder_opponents(ctx, draft, user_id):
    """The best opponents for one fighter, from this card's sign-ups (or every fighter, if it has no list)."""
    pool = [uid for uid in ctx.draft_signup_ids(ctx.guild, draft) if ctx.guild.get_member(uid)]
    pool = pool or [member.id for member in ctx.guild.members if ctx.is_tracked_fighter(member)]
    best = ctx.suggest_opponents(ctx.guild, user_id, pool, 40)
    return {"ok": True, "best": [{"id": str(row["id"]), "why": row["why"], "chance": row["chance"]} for row in best],
            "fighters": {str(row["id"]): builder_fighter(ctx, row["id"]) for row in best}}


TITLE_ALERT_DAYS = 30


def builder_rankings(ctx):
    """The rankings and title alerts beside the card."""
    today = datetime.now(timezone.utc).date()
    here = lambda uid: bool(uid and ctx.guild.get_member(uid))
    divisions, alerts, used = [], [], []
    for weight in ctx.DIVISION_NAMES:
        rows = [row for row in ctx.get_division_rankings(ctx.gid, weight) if row["rank"] <= 15 and here(row["discord_user_id"])]
        interim = ctx.get_division_belts(ctx.gid, weight).get("interim")
        interim = interim if here(interim) else None
        if not rows and not interim:
            continue
        ranked = [(row["rank"], row["discord_user_id"]) for row in rows]
        divisions.append({"name": weight, "rows": [{"id": str(uid), "place": "C" if rank == 0 else f"#{rank}"} for rank, uid in ranked]})
        used += [uid for _, uid in ranked] + ([interim] if interim else [])
        champion = next((uid for rank, uid in ranked if rank == 0), None)
        line = [uid for rank, uid in ranked if rank and uid not in (champion, interim)]
        line = ([interim] if interim and interim != champion else []) + line
        if not champion:
            if len(line) > 1:
                alerts.append({"title": f"{weight}: the title is vacant", "text": "Next in line for it", "ids": [str(uid) for uid in line[:2]]})
            continue
        reigns, outcomes = ctx.title_lineage(ctx.gid, weight)
        if not line or not reigns or reigns[-1]["user_id"] != champion:
            continue
        since = [reigns[-1]["start"]] + [ctx.fight_day(fight) for fight in ctx.q(
            "SELECT * FROM fights WHERE guild_id = ? AND division = ? AND (winner_id = ? OR loser_id = ?)", (ctx.gid, weight, champion, champion))
            if outcomes.get(fight["id"]) in ("defence", "draw")]
        try:
            days = (today - datetime.fromisoformat(max(since)[:10]).date()).days
        except ValueError:
            continue
        if days >= TITLE_ALERT_DAYS:
            alerts.append({"title": f"{weight}: no title defence for {days} days",
                           "text": f'Next in line: {"the interim champion" if line[0] == interim else "the top contender"}', "ids": [str(champion), str(line[0])], "days": days})
    alerts.sort(key=lambda row: -row.get("days", 10 ** 6))

    # Signed up again and again since their last fight, and still waiting.
    _, _, _, last_fight = ctx.activity_data(ctx.gid)
    waits = {}
    for row in ctx.q("SELECT DISTINCT signups.discord_user_id AS uid, signup_sessions.id, signup_sessions.created_at AS at FROM signups "
                     "JOIN signup_sessions ON signup_sessions.id = signups.session_id WHERE guild_id = ?", (ctx.gid,)):
        at = ctx.parse_stamp(row["at"])
        fought = last_fight.get(row["uid"])
        if at and (not fought or at.date() > fought):
            waits[row["uid"]] = waits.get(row["uid"], 0) + 1
    waiting = sorted(((n, uid) for uid, n in waits.items() if n >= 2 and here(uid) and ctx.is_tracked_fighter(ctx.guild.get_member(uid))), reverse=True)[:5]
    used += [uid for _, uid in waiting]
    return {"ok": True, "divisions": divisions, "alerts": alerts,
            "waiting": [{"id": str(uid), "text": f"Signed up {n} times " + (f"since their last fight ({(today - last_fight[uid]).days} days ago)" if uid in last_fight else "and no fight yet")}
                        for n, uid in waiting],
            "fighters": {str(uid): builder_fighter(ctx, uid) for uid in dict.fromkeys(used)}}


def render_cardbuilder(ctx, viewer, query):
    body = page_hero("STAFF · MODERATOR+", "CARD BUILDER", "CARD",
                     '<p class="muted l-up">Live sign-ups on the left, the card on the right. It\'s the same card as '
                     '<b>/createfights</b>, so you can start here and carry on in Discord.</p>') + """
<div class="wrap cb-wrap" id="cardbuilder"><p class="muted" role="status">Loading…</p></div>
<noscript><p class="wrap muted">The card builder needs JavaScript.</p></noscript>"""
    return page(ctx, "Card builder", "staff", body, "Build a PFO fight card.")


# ------------------------------------------------------------
# Event desk /eventdesk, sign-up DMs /signupdms and warnings
# /discipline (Moderator+)
#
# Everything here uses the same bot functions as the Discord commands
# (/dmlivecard, /dmfightnight, /replacefight, /cancelfight, /result,
# /warn, /unsuspend, /away), so the rules are the same in both places.
# ------------------------------------------------------------

def desk_embed(embed):
    """A Discord message as plain data for the preview on the page."""
    return {"author": embed.author.name or "", "title": embed.title or "", "text": embed.description or "",
            "fields": [[field.name, field.value] for field in embed.fields]}


def desk_name(notice):
    return row_get(notice, "event") or ("Live Card" if notice["kind"] == "live_card" else "Fight Night")


def desk_when(notice):
    raw = str(row_get(notice, "event_date" if notice["kind"] == "live_card" else "deadline", "") or "")
    return (int(raw), "") if raw.isdigit() else (None, raw)


def desk_index(ctx):
    now = time.time()
    cards, notices = [], []
    for row in ctx.q("SELECT * FROM fight_cards WHERE guild_id = ? ORDER BY id DESC LIMIT 12", (ctx.gid,)):
        if (now - datetime.fromisoformat(row["created_at"]).timestamp() > 21 * 86400 or ctx.event_fights(ctx.gid, row["event"])
                or desk_card_notice(ctx, row)):
            continue
        count = len(ctx.saved_card_bouts(row["id"]))
        cards.append({"id": row["id"], "event": row["event"], "fights": count,
                      "kind": "fight_night" if "night" in row["event"].lower() else "live_card"})
    for notice in ctx.q("SELECT * FROM card_notices WHERE guild_id = ? ORDER BY id DESC LIMIT 8", (ctx.gid,)):
        if now - ctx.notice_created_ts(notice) < 30 * 86400:
            notices.append({"id": notice["id"], "name": desk_name(notice), "kind": ctx.SIGNUP_LABELS[notice["kind"]].title(),
                            "when": desk_when(notice)[0]})
    return {"ok": True, "cards": cards, "notices": notices}


def desk_card_notice(ctx, card):
    """The DMs already sent for this saved card, or None."""
    saved = datetime.fromisoformat(card["created_at"]).timestamp()
    notice = ctx.find_card_notice(ctx.gid, card["event"])
    return notice if notice and ctx.notice_created_ts(notice) >= saved else None


def desk_state(ctx, notice, known=""):
    layout = ctx.notice_layout(notice)
    rows = {row["user_id"]: row for row in ctx.get_card_fighters(notice["id"])}
    gone = ctx.notice_cancelled(notice)
    results = ctx.results_logged_for(ctx.gid, [(a, b) for a, b, _ in layout], notice["created_at"])
    live = notice["kind"] == "live_card"
    fighters, fights = {}, []
    for a, b, spot in layout:
        pair = frozenset((a, b))
        for uid in (a, b):
            row = rows[uid] if uid in rows else None
            fighters[str(uid)] = {"name": fighter_name(ctx, uid), "avatar": avatar_url(ctx, uid, 64) or "", "off": pair in gone,
                                  "dm": row["dm_status"] if row else "", "in": bool(row and row["checked_in_at"])}
        fight = results.get(pair)
        text = ""
        if fight:
            text = ctx.METHOD_LABELS[fight["method"]] if fight["method"] in ("DRAW", "NC") else \
                f'{fighter_name(ctx, fight["winner_id"])} won · {ctx.METHOD_LABELS[fight["method"]]}' + (f', round {fight["round"]}' if fight["round"] else "")
        fights.append({"a": str(a), "b": str(b), "spot": spot_label(spot), "weight": ctx.auto_weight(ctx.gid, a, b) or "",
                       "cancelled": pair in gone, "result": text})
    on = [f for f in fighters.values() if not f["off"]]
    when, when_text = desk_when(notice)
    state = {"ok": True, "id": notice["id"], "name": desk_name(notice), "live": live, "when": when, "when_text": when_text,
             "sending": notice["id"] in ctx._card_dms_running, "fighters": fighters, "fights": fights,
             "sent": sum(f["dm"] == "sent" for f in on), "in": sum(f["in"] for f in on), "total": len(on),
             "active": bool(notice["active"]), "weights": list(ctx.DIVISION_NAMES)}
    state["key"] = _hash(json.dumps(state, sort_keys=True))[:16]
    return {"ok": True, "same": True} if known == state["key"] else state


def outreach_state(ctx):
    """Open sign-ups with who'd get each DM, and the batches sent before."""
    now = time.time()
    lists = []
    day = lambda value: value.strftime("%d %b %Y").lstrip("0") if value else ""
    for kind in ("live_card", "fight_night"):
        session = ctx.get_active_session(ctx.gid, kind)
        if not session:
            continue
        due = ctx.last_call_from(session)
        for what, label in ctx.OUTREACH_KINDS.items():
            batch = ctx.q("SELECT * FROM outreach_batches WHERE session_id = ? AND kind = ?", (session["id"], what))
            status = batch[0]["status"] if batch else "ready"
            people = [] if status in ("sending", "sent") else ctx.outreach_people(ctx.guild, what, session)
            lists.append({"session": session["id"], "kind": what, "label": label, "event": ctx.outreach_event(session), "status": status,
                          "due": due if what == "lastcall" and due and due > now else None, "closes": row_get(session, "closes_at"),
                          "people": [{"id": str(p["id"]), "name": fighter_name(ctx, p["id"]), "avatar": avatar_url(ctx, p["id"], 64) or "",
                                      "missed": p["missed"], "added": p["added"], "ticked": p["ticked"], "fight": day(p["last_fight"]), "signup": day(p["last_signup"]),
                                      "days": round((now - p["last_dm"]) / 86400) if p["last_dm"] else None,
                                      "opponent": fighter_name(ctx, p["opponent"]) if p["opponent"] else ""} for p in people]})
    before = []
    for batch in ctx.q("SELECT * FROM outreach_batches WHERE guild_id = ? AND status IN ('sending', 'sent') ORDER BY decided_at DESC LIMIT 10", (ctx.gid,)):
        session = ctx.get_session(batch["session_id"])
        signed = {row["discord_user_id"] for row in ctx.get_signups(batch["session_id"])}
        rows = ctx.q("SELECT * FROM outreach_dms WHERE batch_id = ?", (batch["id"],))
        before.append({"label": ctx.OUTREACH_KINDS[batch["kind"]], "event": ctx.outreach_event(session) if session else "", "at": batch["decided_at"],
                       "by": player_name(ctx, batch["decided_by"]), "sending": batch["status"] == "sending",
                       "people": [{"name": fighter_name(ctx, row["user_id"]), "status": row["status"],
                                   "answer": "signed" if row["status"] == "sent" and row["user_id"] in signed else row["answer"] or ""} for row in rows]})
    off = [fighter_name(ctx, row["user_id"]) for row in ctx.q("SELECT user_id FROM outreach_off WHERE guild_id = ?", (ctx.gid,))]
    return {"ok": True, "lists": lists, "before": before, "off": off}


def discipline_state(ctx):
    who = lambda uid: {"id": str(uid), "name": fighter_name(ctx, uid), "avatar": avatar_url(ctx, uid, 64) or "", "here": bool(ctx.guild.get_member(uid))}
    suspended = [{**who(row["user_id"]), "until": row["ends_at"]} for row in ctx.all_active_suspensions(ctx.gid)]
    out = {row["id"] for row in suspended}
    warned = {}
    for row in ctx.q("SELECT * FROM warnings WHERE guild_id = ? AND active = 1 ORDER BY id", (ctx.gid,)):
        warned.setdefault(row["user_id"], []).append(row)
    warned = [{**who(uid), "count": len(rows), "reason": rows[-1]["reason"] or "", "by": player_name(ctx, rows[-1]["warned_by"]), "at": rows[-1]["created_at"]}
              for uid, rows in warned.items() if str(uid) not in out]
    away = [{**who(uid), "until": row["until"], "reason": row["reason"] or ""} for uid, row in ctx.away_now(ctx.gid).items()]
    history = [{**who(row["user_id"]), "at": row["created_at"], "what": "Warned" if row["active"] else "Warned (since removed or used)",
                "reason": row["reason"] or "", "by": player_name(ctx, row["warned_by"])}
               for row in ctx.q("SELECT * FROM warnings WHERE guild_id = ? ORDER BY id DESC LIMIT 80", (ctx.gid,))]
    history += [{**who(row["user_id"]), "at": row["starts_at"], "what": "Suspended" + (" (lifted early)" if row["status"] == "lifted" else ""),
                 "reason": "", "by": player_name(ctx, row["created_by"]) if row["created_by"] else "", "until": row["ends_at"]}
                for row in ctx.q("SELECT * FROM suspensions WHERE guild_id = ? ORDER BY id DESC LIMIT 80", (ctx.gid,))]
    history.sort(key=lambda row: -row["at"])
    return {"ok": True, "suspended": suspended, "warned": warned, "away": away, "history": history[:80],
            "max": ctx.MAX_WARNINGS, "days": ctx.SUSPENSION_DAYS}


def _desk_page(ctx, title, first, last, about, box):
    body = page_hero("STAFF · MODERATOR+", first, last, f'<p class="muted l-up">{about}</p>') + \
        f'<div class="wrap sd-wrap" id="{box}"><p class="muted" role="status">Loading…</p></div><noscript><p class="wrap muted">This page needs JavaScript.</p></noscript>'
    return page(ctx, title, "staff", body, f"PFO staff: {title.lower()}.")


def render_eventdesk(ctx, viewer, query):
    return _desk_page(ctx, "Event desk", "EVENT DESK", "DESK", "Send the card DMs, watch check-in, change fights and enter results.", "eventdesk")


def render_signupdms(ctx, viewer, query):
    return _desk_page(ctx, "Sign-up DMs", "SIGN-UP DMS", "DMS", "Nothing is sent until you approve it here. You can see exactly who gets one.", "signupdms")


def render_discipline(ctx, viewer, query):
    return _desk_page(ctx, "Warnings", "WARNINGS", "WARNINGS", "Warnings, suspensions and fighters who are away, with the history.", "discipline")


# ------------------------------------------------------------
# Site stats /stats (Head Moderator+)
# ------------------------------------------------------------

def render_stats(ctx, viewer, query):
    now = int(time.time())
    day = 86400
    q = ctx.q

    def one(sql, params=()):
        try:
            return q(sql, params)[0][0] or 0
        except Exception:
            return 0

    accounts = one("SELECT COUNT(*) FROM web_accounts")
    new_week = one("SELECT COUNT(*) FROM web_accounts WHERE first_login > ?", (now - 7 * day,))
    active_week = one("SELECT COUNT(DISTINCT user_id) FROM web_sessions WHERE last_seen > ?", (now - 7 * day,))
    kinds = {"Fighters": 0, "Staff": 0, "Fans": 0, "Left the server": 0}
    for row in q("SELECT user_id FROM web_accounts"):
        member = ctx.guild.get_member(row["user_id"])
        levels = member_levels(ctx.g, ctx.guild, member) if member else None
        if not member:
            kinds["Left the server"] += 1
        elif levels["staff"]:
            kinds["Staff"] += 1
        elif levels["fighter"]:
            kinds["Fighters"] += 1
        else:
            kinds["Fans"] += 1
    posted = one("SELECT COUNT(DISTINCT user_id) FROM social_posts WHERE guild_id = ?", (ctx.gid,))

    since30 = (datetime.now(timezone.utc) - timedelta(days=29)).strftime("%Y-%m-%d")
    since7 = (datetime.now(timezone.utc) - timedelta(days=6)).strftime("%Y-%m-%d")
    views30 = one("SELECT COUNT(*) FROM site_views WHERE day >= ?", (since30,))
    views7 = one("SELECT COUNT(*) FROM site_views WHERE day >= ?", (since7,))
    visitors30 = one("SELECT COUNT(DISTINCT visitor || day) FROM site_views WHERE day >= ?", (since30,))
    visitors7 = one("SELECT COUNT(DISTINCT visitor || day) FROM site_views WHERE day >= ?", (since7,))
    logged_share = one("SELECT ROUND(100.0 * SUM(logged_in) / COUNT(*)) FROM site_views WHERE day >= ?", (since30,))
    installs = one("SELECT COUNT(DISTINCT visitor || day) FROM site_views WHERE installed = 1 AND day >= ?", (since30,))

    daily = q("SELECT day, COUNT(*) AS views, COUNT(DISTINCT visitor) AS people FROM site_views WHERE day >= ? GROUP BY day ORDER BY day", (since30,))
    fight_days = {r["d"] for r in q("SELECT DISTINCT substr(created_at, 1, 10) AS d FROM fights WHERE guild_id = ? AND created_at >= ?", (ctx.gid, since30))}
    peak = max([r["people"] for r in daily] or [1])
    bars = "".join(f'<div class="sbar{" sbar-fight" if r["day"] in fight_days else ""}" title="{esc(r["day"])}: {r["people"]} visitors, {r["views"]} views">'
                   f'<span style="height:{max(3, round(100 * r["people"] / peak))}%"></span><small>{int(r["day"][8:])}</small></div>' for r in daily)

    def split(column, limit=8):
        rows = q(f"SELECT COALESCE({column}, 'Unknown') AS k, COUNT(DISTINCT visitor || day) AS n FROM site_views WHERE day >= ? "
                 f"GROUP BY k ORDER BY n DESC LIMIT {limit}", (since30,))
        total = sum(r["n"] for r in rows) or 1
        return "".join(f'<li><span class="prank-who">{esc(r["k"])}</span><span class="sbar-h"><span style="width:{round(100 * r["n"] / total)}%"></span></span>'
                       f'<span class="prank-v tab">{round(100 * r["n"] / total)}%</span></li>' for r in rows)

    top_pages = "".join(f'<li><span class="prank-who">{esc(r["path"])}</span><span class="prank-v tab">{r["n"]:,}</span></li>' for r in
                        q("SELECT path, COUNT(*) AS n FROM site_views WHERE day >= ? GROUP BY path ORDER BY n DESC LIMIT 12", (since30,)))
    returning = one("SELECT COUNT(*) FROM (SELECT visitor FROM site_views WHERE day >= ? GROUP BY visitor HAVING COUNT(DISTINCT day) > 1)", (since30,))
    per_visit = round(views30 / visitors30, 1) if visitors30 else 0
    hours = {}
    for r in q("SELECT at FROM site_views WHERE day >= ?", (since30,)):
        h = uk_time(r["at"]).hour
        hours[h] = hours.get(h, 0) + 1
    hpeak = max(hours.values() or [1])
    hour_bars = "".join(f'<div class="sbar" title="{h:02d}:00 UK: {hours.get(h, 0)} views"><span style="height:{max(2, round(100 * hours.get(h, 0) / hpeak))}%"></span>'
                        f'<small>{h if h % 3 == 0 else ""}</small></div>' for h in range(24))

    def box(title, inner, note=""):
        return f'<div class="pbox"><h3 class="pbox-h">{title}</h3>{inner}{f"<p class=pbox-note>{note}</p>" if note else ""}</div>'

    strip = (chip("ACCOUNTS", f"{accounts:,}", "gold") + chip("NEW THIS WEEK", f"{new_week:,}") + chip("ACTIVE THIS WEEK", f"{active_week:,}")
             + chip("VISITORS · 7 DAYS", f"{visitors7:,}") + chip("PAGE VIEWS · 7 DAYS", f"{views7:,}"))
    body = page_hero("HEAD MODERATOR+ ONLY", "SITE STATS", "STATS", f'<div class="evchips l-up">{strip}</div>') + f"""
<div class="wrap">
  <section class="block"><div class="head-t rv"><span class="eyebrow">LAST 30 DAYS · GOLD = FIGHT NIGHTS</span><h2 class="d h-m">VISITORS PER DAY</h2></div>
    <div class="sbars">{bars or '<p class="empty">No visits counted yet.</p>'}</div>
    <p class="note">{visitors30:,} visitors · {views30:,} page views · {per_visit} pages per visit · {logged_share}% of views logged in · {returning:,} came back on another day</p></section>
  <section class="block bt"><div class="pgrid pgrid-3">
    {box("ACCOUNTS", "".join(f'<li><span class="prank-who">{k}</span><span class="prank-v tab">{v:,}</span></li>' for k, v in kinds.items()).join(['<ol class="prank prank-plain">', '</ol>']),
         f"{posted} have posted on Social")}
    {box("PHONE VS DESKTOP", f'<ol class="prank prank-plain">{split("device")}</ol>', f"{installs} visits from the home-screen app")}
    {box("WHERE THEY COME FROM", f'<ol class="prank prank-plain">{split("source")}</ol>', "New arrivals only, not clicks around the site")}
    {box("COUNTRIES", f'<ol class="prank prank-plain">{split("country")}</ol>', "From Cloudflare, once the proxy is on")}
    {box("BROWSERS", f'<ol class="prank prank-plain">{split("browser")}</ol>')}
    {box("SYSTEMS", f'<ol class="prank prank-plain">{split("system")}</ol>')}
    {box("TOP PAGES", f'<ol class="prank prank-plain">{top_pages}</ol>')}
    {box("BUSIEST HOURS (UK)", f'<div class="sbars sbars-h">{hour_bars}</div>')}
  </div>
  <p class="note">Counted by the site itself: no cookies, no outside trackers, no IP addresses kept. A visitor is an anonymous code that changes every day, so the same person on two days counts twice.</p></section>
</div>"""
    return page(ctx, "Site stats", "stats", body, "PFO site stats.")


def render_need_login(ctx, title, path, reason="Log in with Discord to see this page."):
    body = page_hero("LOG IN", title.upper(), "PFO") + f'<div class="wrap"><section class="block">{login_box(reason, path)}</section></div>'
    return page(ctx, title, "me", body)


def render_no_access(ctx, title, text):
    body = page_hero("NO ACCESS", title.upper(), "PFO") + f'<div class="wrap"><section class="block"><p class="muted">{esc(text)}</p>' \
        f'<div class="btns"><a class="btn btn-ghost" href="/">HOME</a></div></section></div>'
    return page(ctx, title, "me", body)


# ------------------------------------------------------------
# PWA files
# ------------------------------------------------------------

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" rx="96" fill="#08080A"/>
<rect x="24" y="24" width="464" height="464" rx="80" fill="none" stroke="#C9A24A" stroke-width="10"/>
<text x="256" y="318" font-family="Arial Black, Arial, sans-serif" font-weight="900" font-size="190" fill="#E2C27A" text-anchor="middle" letter-spacing="-6">PFO</text></svg>"""

_icon_cache = {}


def icon_png(size):
    if size in _icon_cache:
        return _icon_cache[size]
    try:
        from PIL import Image, ImageDraw, ImageFont
        import io as _io
        image = Image.new("RGB", (size, size), (8, 8, 10))
        draw = ImageDraw.Draw(image)
        pad = size // 20
        draw.rounded_rectangle([pad, pad, size - pad, size - pad], radius=size // 6, outline=(201, 162, 74), width=max(2, size // 50))
        font = None
        for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf", "arialbd.ttf"):
            try:
                font = ImageFont.truetype(path, size // 3)
                break
            except Exception:
                continue
        font = font or ImageFont.load_default()
        box = draw.textbbox((0, 0), "PFO", font=font)
        draw.text(((size - (box[2] - box[0])) / 2 - box[0], (size - (box[3] - box[1])) / 2 - box[1]), "PFO", font=font, fill=(226, 194, 122))
        out = _io.BytesIO()
        image.save(out, "PNG")
        _icon_cache[size] = out.getvalue()
    except Exception:
        _icon_cache[size] = None
    return _icon_cache[size]


def manifest_json():
    icons = [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}]
    if icon_png(192):
        icons = [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                 {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                 {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}] + icons
    return json.dumps({
        "name": "Prestige Fighting Organisation", "short_name": "PFO", "start_url": "/?source=app", "scope": "/",
        "display": "standalone", "background_color": "#08080A", "theme_color": "#08080A",
        "description": "PFO rankings, results, live cards, betting and fantasy.", "icons": icons,
    })


SERVICE_WORKER = r"""
// PFO: keeps the styles and script on the phone so pages open fast,
// and shows the last copy of a page when there's no signal.
var CACHE = 'pfo-v__VERSION__';
self.addEventListener('install', function (e) {
  e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(['/assets/site.css?v=__VERSION__', '/assets/site.js?v=__VERSION__', '/offline']); }).catch(function () {}));
  self.skipWaiting();
});
self.addEventListener('activate', function (e) {
  e.waitUntil(caches.keys().then(function (keys) { return Promise.all(keys.filter(function (k) { return k !== CACHE; }).map(function (k) { return caches.delete(k); })); }));
  self.clients.claim();
});
self.addEventListener('fetch', function (e) {
  var req = e.request, url = new URL(req.url);
  if (req.method !== 'GET' || url.origin !== location.origin) return;
  if (url.pathname.indexOf('/api/') === 0 || url.pathname.indexOf('/auth/') === 0 || url.pathname === '/login') return;
  if (url.pathname.indexOf('/assets/') === 0 || url.pathname.indexOf('/media/') === 0) {
    e.respondWith(caches.match(req).then(function (hit) { return hit || fetch(req).then(function (res) {
      var copy = res.clone(); caches.open(CACHE).then(function (c) { c.put(req, copy); }); return res; }); }));
    return;
  }
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req).catch(function () { return caches.match('/offline'); }));
  }
});
"""


# ------------------------------------------------------------
# Teams /teams and /team/ID
# ------------------------------------------------------------

def team_name_html(team):
    tag = f'<span class="tm-tag">{esc(team["tag"])}</span>' if row_get(team, "tag") else ""
    return f'{tag}{esc(team["name"])}'


def team_card(ctx, team, i=0):
    members = ctx.team_members(team["id"])
    rec = ctx.team_record(ctx.gid, team["id"])
    faces = "".join(avatar_html(ctx, uid, fighter_name(ctx, uid), "av av-sm") for uid, _ in members[:8])
    champs = sum(1 for uid, _ in members if ctx.is_any_champion(ctx.gid, uid))
    owners = ctx.team_owner_ids(team)
    owner = ", ".join(fighter_name(ctx, uid) for uid in owners)
    return f"""
      <a class="tmcard {stagger(i, 3)}" href="/team/{team['id']}">
        <span class="d tmcard-name">{team_name_html(team)}</span>
        <span class="muted">Owner{'s' if len(owners) > 1 else ''}: {esc(owner)} · {len(members)} member{'s' if len(members) != 1 else ''}</span>
        <span class="tmcard-faces">{faces}</span>
        <span class="tmcard-stats">
          <span><b class="d">{rec['wins']}-{rec['losses']}-{rec['draws']}</b>TEAM RECORD</span>
          <span><b class="d">{rec['finishes']}</b>FINISHES</span>
          <span><b class="d{' gold' if champs else ''}">{champs}</b>CHAMPS</span>
        </span>
      </a>"""


def render_teams(ctx):
    teams = list(ctx.all_teams(ctx.gid))
    scored = []
    for t in teams:
        rec = ctx.team_record(ctx.gid, t["id"])
        scored.append((rec["wins"] - rec["losses"], rec["wins"], t))
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]["name"].lower()))
    cards = "".join(team_card(ctx, t, i) for i, (_, _, t) in enumerate(scored))
    total = sum(len(ctx.team_members(t["id"])) for t in teams)
    strip = chip("TEAMS", len(teams)) + chip("FIGHTERS ON TEAMS", total, "gold")
    how = """
  <section class="block bt"><div class="head-t rv"><span class="eyebrow">IN DISCORD</span><h2 class="d h-m">JOINING A TEAM</h2></div>
    <div class="pgrid">
      <div class="pbox"><h3 class="pbox-h">1 · SET UP BY STAFF</h3><p class="muted">Staff create each team and its Discord role, and pick the owners.</p></div>
      <div class="pbox"><h3 class="pbox-h">2 · GET THE ROLE</h3><p class="muted">Anyone with a team's role is on that team. Want in? Speak to the team's owner or a staff member.</p></div>
      <div class="pbox"><h3 class="pbox-h">3 · FIGHT</h3><p class="muted">Every fight members have while on the team counts towards the team record.</p></div>
    </div>
    <p class="note">See any team in Discord with <code>/team</code>.</p>
  </section>"""
    body = page_hero("FIGHT CAMPS OF THE PFO", "TEAMS", "TEAM", f'<div class="evchips l-up">{strip}</div>') + f"""
<div class="wrap">
  <section class="block"><div class="tmgrid">{cards or '<p class="empty">No teams yet. Staff set teams up in the Discord.</p>'}</div></section>
  {how}
</div>"""
    return page(ctx, "Teams", "teams", body, "PFO fighter teams, members and team records.", image=og_path(ctx, "page", "teams"))


def render_team(ctx, team_id):
    team = ctx.get_team(team_id)
    if not team or team["guild_id"] != ctx.gid:
        return None
    members = ctx.team_members(team["id"])
    owners = ctx.team_owner_ids(team)
    rec = ctx.team_record(ctx.gid, team["id"])
    rows = ""
    cache = {}
    for i, (uid, joined) in enumerate(members):
        name = fighter_name(ctx, uid)
        stats = stats_for(ctx, uid, cache)
        division = main_division(ctx, uid)
        rank = rank_in(ctx, uid, division) if division else None
        role = '<span class="badge badge-gold">OWNER</span>' if uid in owners else ""
        rows += f"""
          <li class="row rank-row {stagger(i, 3)}">
            {avatar_html(ctx, uid, name, 'av av-sm')}
            <span class="tm-who">{name_link(ctx, uid, name, 'd rank-name')}<span class="muted">{esc((division or '').upper())}{(' · ' + esc(rank_label(rank))) if rank is not None else ''}</span></span>
            {role}
            <span class="muted tab">{esc(ctx.stats_record(stats) if stats else '')}</span>
          </li>"""
    # Recent team fights
    fights = []
    for uid, joined in members:
        start = datetime.fromtimestamp(joined, timezone.utc).isoformat()
        fights += ctx.q("SELECT * FROM fights WHERE guild_id = ? AND (winner_id = ? OR loser_id = ?) AND created_at >= ?",
                        (ctx.gid, uid, uid, start))
    seen, recent = set(), []
    for f in sorted(fights, key=lambda f: f["created_at"], reverse=True):
        if f["id"] not in seen:
            seen.add(f["id"])
            recent.append(f)
    results = "".join(result_row(ctx, f, i) for i, f in enumerate(recent[:12]))
    created = datetime.fromtimestamp(team["created_at"], timezone.utc)
    strip = (chip("TEAM RECORD", f"{rec['wins']}-{rec['losses']}-{rec['draws']}", "gold") + chip("FINISHES", rec["finishes"])
             + chip("TITLE WINS", rec["titles"]) + chip("MEMBERS", len(members)))
    label = (f"[{team['tag']}] " if row_get(team, "tag") else "") + team["name"]
    body = page_hero(f"TEAM · SINCE {created.day} {created:%b %Y}".upper(), label.upper(), row_get(team, "tag") or "TEAM",
                     f'<div class="evchips l-up">{strip}</div>') + f"""
<div class="wrap">
  <section class="block"><div class="head-t rv"><h2 class="d h-m">ROSTER</h2></div><ol class="list">{rows}</ol></section>
  <section class="block bt"><div class="head-t rv"><span class="eyebrow">WHILE ON THE TEAM</span><h2 class="d h-m">TEAM FIGHTS</h2></div>
    <div class="list">{results or '<p class="empty">No fights since the team started.</p>'}</div></section>
  <p class="note"><a href="/teams">← All teams</a></p>
</div>"""
    return page(ctx, label, "teams", body, f"{label}: PFO team roster and record.")


# ------------------------------------------------------------
# Staff & contacts /staff (public)
# ------------------------------------------------------------

STAFF_CONTACT = os.getenv("STAFF_CONTACT", "").strip()
STAFF_ORDER = ["Owner", "Vice President", "Head Moderator", "Moderator", "Helper"]
STAFF_ABOUT = {
    "Owner": "Runs the league",
    "Vice President": "Runs the league with the owner",
    "Head Moderator": "Leads the staff team, betting and the economy",
    "Moderator": "Rankings, stats, transfers and discipline",
    "Helper": "Sign-ups, cards, results and recaps",
}


def render_staff_public(ctx):
    guild = ctx.guild
    has = ctx.has_any_role
    groups = {name: [] for name in STAFF_ORDER}
    for member in getattr(guild, "members", []):
        if member.bot:
            continue
        group = None
        if member.id == guild.owner_id:
            group = "Owner"
        else:
            for name in STAFF_ORDER:
                if has(member, [name]):
                    group = name
                    break
        if group:
            groups[group].append(member)
    blocks = ""
    count = 0
    for name in STAFF_ORDER:
        people = sorted(groups[name], key=lambda m: clean_name(ctx, m.display_name).lower())
        if not people:
            continue
        count += len(people)
        cards = "".join(
            f'<div class="stcard {stagger(i, 3)}">{avatar_html(ctx, m.id, clean_name(ctx, m.display_name), "av av-md")}'
            f'<span class="stcard-t"><span class="d stcard-n">{esc(clean_name(ctx, m.display_name))}</span>'
            f'<span class="muted">@{esc(m.name)}</span></span></div>' for i, m in enumerate(people))
        blocks += (f'<section class="block bt"><div class="head-t rv"><span class="eyebrow">{esc(STAFF_ABOUT.get(name, "").upper())}</span>'
                   f'<h2 class="d h-m">{esc(name.upper())}{"S" if len(people) > 1 and not name.endswith("s") else ""}</h2></div>'
                   f'<div class="stgrid">{cards}</div></section>')
    contact = STAFF_CONTACT or "Got a question or a problem? Message any Moderator in the Discord. For anything about a fight result, include the event and your opponent."
    discord_btn = discord_button("Open the Discord", "btn-gold-solid") if DISCORD_INVITE else ""
    body = page_hero("WHO RUNS THE PFO", "STAFF", "STAFF",
                     f'<div class="evchips l-up">{chip("STAFF", count, "gold")}</div><div class="btns l-up">{discord_btn}'
                     '<a class="btn btn-ghost" href="/dashboard" data-staff-only hidden>STAFF DASHBOARD</a></div>') + f"""
<div class="wrap">
  <section class="block"><div class="loginbox stcontact rv"><span class="eyebrow">CONTACT</span><p>{esc(contact)}</p></div></section>
  {blocks or '<section class="block"><p class="empty">No staff roles found.</p></section>'}
</div>"""
    return page(ctx, "Staff", "staffpage", body, "The PFO staff team and how to contact them.")


# ------------------------------------------------------------
# Fighter cards  /cards, /me/cards and the card images
# ------------------------------------------------------------

CARD_TIER_ORDER = ["goat", "double", "champion", "former", "contender", "ranked", "prospect"]
CARD_TIER_TEXT = {"goat": "GOAT", "former": "FORMER CHAMP", "double": "DOUBLE CHAMP", "champion": "CHAMPION", "contender": "CONTENDER", "ranked": "RANKED", "prospect": "PROSPECT"}


def card_bust():
    """Changes every 10 minutes so card pictures refresh after results."""
    return int(time.time() // 600)


def card_version(info):
    """Changes whenever anything on the card changes, so browsers never show an old copy."""
    if not info:
        return str(card_bust())
    raw = json.dumps({k: v for k, v in info.items() if k != "made"}, sort_keys=True, default=str) + SITE_VERSION
    return hashlib.sha1(raw.encode()).hexdigest()[:10]


def fighter_card_img(user_id, name="", cls="cardimg", lazy=True, info=None):
    return (f'<img class="{cls}" src="/cardimg/fighter/{user_id}.png?v={card_version(info)}" width="500" height="700" '
            f'alt="{esc(name)} fighter card"{" loading=lazy" if lazy else ""}>')


def pull_card_img(pull_id, name="", cls="cardimg", info=None):
    version = f"?v={card_version(info)}" if info else ""   # an upgraded card gets a new picture straight away
    return (f'<img class="{cls}" src="/cardimg/pull/{pull_id}.png{version}" width="500" height="700" '
            f'alt="{esc(name)} card" loading="lazy">')


def card_sell_value(ctx, row):
    """Spare value: the bot's card_sell (upgrades don't raise it), or the tier price on an older bot."""
    sell = getattr(ctx, "card_sell", None) if "card_sell" in ctx.g else None
    return sell(row) if sell else ctx.CARD_SELL[row["tier"]]


def fights_like_block(ctx, user_id, stats):
    fn = getattr(ctx, "fights_like", None)
    if not fn or not stats:
        return ""
    try:
        matches = fn(stats, ctx.fighter_division(ctx.gid, user_id), top=3)
    except Exception:
        return ""
    if not matches:
        return ""
    name, score = matches[0]
    style = ctx.fights_like_style(name) if getattr(ctx, "fights_like_style", None) else ""
    values = ctx.ufc_styles().get(name)
    wins = stats["wins"]
    by = stats["wins_by"]
    total = wins + stats["losses"]
    mine = [round(100 * wins / total) if total else 0, round(100 * by.get("KO/TKO", 0) / wins) if wins else 0,
            round(100 * by.get("SUB", 0) / wins) if wins else 0, round(100 * by.get("DEC", 0) / wins) if wins else 0]
    theirs = [0, 0, 0, 0]
    if values:
        _, w, l, ko, sub, dec = values[:6]
        theirs = [round(100 * w / (w + l)) if w + l else 0, round(100 * ko / w) if w else 0,
                  round(100 * sub / w) if w else 0, round(100 * dec / w) if w else 0]
    bars = "".join(
        f'<div class="lk-bar"><span class="lk-k">{label}</span>'
        f'<span class="lk-t"><i style="width:{a}%"></i></span><span class="lk-t lk-u"><i style="width:{b}%"></i></span></div>'
        for label, a, b in zip(["WIN %", "KO", "SUB", "DEC"], mine, theirs))
    others = " · ".join(f"{esc(n)} {s}%" for n, s in matches[1:])
    record = f"{values[1]}-{values[2]}" if values else ""
    return f"""
  <section class="block bt likeblock" aria-labelledby="flike">
    <div class="like">
      <div class="like-ring" style="--p:{score}"><span class="d">{score}%</span></div>
      <div class="like-t">
        <span class="eyebrow" id="flike">FIGHTS LIKE</span>
        <span class="d like-name">{esc(name.upper())}</span>
        <span class="muted">{esc(style)}{(' · UFC record ' + esc(record)) if record else ''}{(' · next closest: ' + others) if others else ''}</span>
      </div>
    </div>
    <div class="lk-legend"><span><i class="lk-dot"></i>PFO</span><span><i class="lk-dot lk-dot-u"></i>{esc(name)}</span></div>
    <div class="lk-bars">{bars}</div>
    <p class="note">Matched on win rate and how they win. Just for fun.</p>
  </section>"""


def render_cards(ctx):
    tiers, cards = ctx.pool_by_tier(ctx.guild)
    order = sorted(cards.values(), key=lambda c: (CARD_TIER_ORDER.index(c["tier"]), -c["ovr"], c["name"].lower()))
    tiles = ""
    for i, info in enumerate(order):
        tiles += (f'<a class="cardtile {stagger(i, 4)}" href="{fighter_url(info["user_id"])}#card" data-tier="{info["tier"]}">'
                  f'{fighter_card_img(info["user_id"], info["name"], info=info)}</a>')
    counts = "".join(chip(CARD_TIER_TEXT[t], len(tiers.get(t, [])), "gold" if t in ("goat", "double", "champion") else "")
                     for t in CARD_TIER_ORDER if tiers.get(t))
    filters = '<div class="cardfilter" data-cardfilter><button type="button" class="on" data-ct="">ALL</button>' + "".join(
        f'<button type="button" data-ct="{t}">{CARD_TIER_TEXT[t]}</button>' for t in CARD_TIER_ORDER if tiers.get(t)) + '</div>'
    packs = "".join(
        f'<div class="pbox"><h3 class="pbox-h">{esc(ctx.SHOP_ITEMS[k][1])} {esc(ctx.SHOP_ITEMS[k][0].upper())} · {ctx.item_price(ctx.gid, k):,}</h3>'
        f'<p class="muted">{esc(ctx.SHOP_ITEMS[k][5])}</p></div>' for k in ("pack_common", "pack_rare", "pack_champ"))

    # Pack Board: this week's top pullers (same as /packboard)
    board_html = ""
    if "pack_board" in ctx.g:
        try:
            start, end, label = ctx.pack_week(0)
            board = ctx.pack_board(ctx.gid, start, end)
            top = ctx.pack_board_rows(board, "points")[:3]
            prizes = list(ctx.PACKBOARD_PRIZES) + [0, 0, 0]
            pods = ""
            for place in (1, 0, 2):
                if place < len(top):
                    uid, e, value = top[place]
                    pods += (f'<div class="pod{" pod1" if place == 0 else ""}"><span class="d pod-place">{("1ST", "2ND", "3RD")[place]}</span>'
                             f'<span class="pod-name">{name_link(ctx, uid, fighter_name(ctx, uid))}</span>'
                             f'<span class="muted">{esc(value)} · {e["packs"]} pack{"s" if e["packs"] != 1 else ""}</span>'
                             f'{f"<span class=pod-prize>+{prizes[place]:,}</span>" if prizes[place] else ""}</div>')
            best = ctx.pack_board_rows(board, "best")[:1]
            pull = ""
            if best:
                uid, e, _ = best[0]
                pull = (f'<p class="pullweek"><span class="eyebrow-grey">PULL OF THE WEEK</span> {name_link(ctx, uid, fighter_name(ctx, uid))} pulled '
                        f'<b>{esc(ctx._pull_text(e))}</b> · {e["best"][2]} pts</p>')
            points = " · ".join(f"{ctx.CARD_TIER_NAMES[t]} {p}" for t, p in ctx.PACK_POINTS.items())
            board_html = (f'<section class="block bt"><div class="head-t rv"><span class="eyebrow">{esc(label.upper())}</span>'
                          f'<h2 class="d h-m">PACK BOARD</h2></div>'
                          + (f'<div class="podium">{pods}</div>{pull}' if pods else '<p class="muted">No packs opened yet this week. Open one to get on the board.</p>')
                          + f'<p class="note">Points for every card pulled from a pack this week: {esc(points)}. The top 3 win coins on Monday. '
                            'Use /packboard in Discord for every board.</p></section>')
        except Exception:
            traceback.print_exc()
    body = page_hero("COLLECT THE LEAGUE", "CARDS", "CARD", f'<div class="evchips l-up">{chip("FIGHTERS", len(order))}{counts}</div>'
                     '<div class="btns l-up"><a class="btn btn-gold" href="/shop">GET PACKS</a><a class="btn btn-ghost" href="/me/cards">MY CARDS</a></div>') + f"""
<div class="wrap">
  {board_html}
  <section class="block">{filters}<div class="cardgrid">{tiles or '<p class="empty">Cards appear for fighters with a weight class role or a UFC fighter name.</p>'}</div></section>
  <section class="block bt"><div class="head-t rv"><span class="eyebrow">IN THE SHOP</span><h2 class="d h-m">PACKS</h2></div>
    <div class="pgrid">{packs}</div>
    <p class="note">Each card's tier comes from where the fighter stands: GOAT, Double Champ, Champion, Former Champ, Contender (#1 to #5), Ranked, Prospect.
    Cards you pull keep the tier they had that day. Duplicates sell for {', '.join(f'{CARD_TIER_TEXT[t].title()} {ctx.CARD_SELL[t]:,}' for t in reversed(CARD_TIER_ORDER))}.</p>
  </section>
</div>"""
    return page(ctx, "Cards", "cards", body, "Every PFO fighter's trading card. Collect them from packs in the shop.")


def render_my_cards(ctx, viewer, query):
    uid = viewer.user_id
    gid = ctx.gid
    have, total = ctx.collection_progress(ctx.guild, uid)
    spares = ctx.spare_cards(gid, uid)
    worth = sum(card_sell_value(ctx, r) for r in spares)

    # Pack just opened
    pack_html = ""
    raw = str(query.get("pack", "") or "")
    if raw.isdigit():
        rows = ctx.q("SELECT * FROM card_packs WHERE id = ? AND user_id = ? AND guild_id = ?", (int(raw), uid, gid))
        if rows:
            pack = rows[0]
            pulls = ctx.pack_cards(pack["id"])
            dupes = ctx.duplicates_in_pack(gid, uid, pack["id"])
            dupe_ids = {r["id"] for r in dupes}
            cards_html = "".join(f'<div class="packcard {stagger(i, 3)}">{pull_card_img(r["id"], ctx.card_info(r)["name"])}'
                                 f'<span class="muted">{CARD_TIER_TEXT[r["tier"]].title()}{" · duplicate" if r["id"] in dupe_ids else ""}{" · sold" if r["status"] == "sold" else ""}</span></div>'
                                 for i, r in enumerate(pulls))
            buttons = ""
            if dupes and not pack["decided"]:
                value = sum(card_sell_value(ctx, r) for r in dupes)
                buttons = (f'<div class="btns"><button class="btn btn-ghost" type="button" data-packdecide="{pack["id"]}" data-d="keep">KEEP DUPLICATES</button>'
                           f'<button class="btn btn-gold" type="button" data-packdecide="{pack["id"]}" data-d="sell">SELL DUPLICATES (+{value:,})</button></div>')
            pack_html = f"""
  <section class="block packopen" aria-label="Pack opened">
    <div class="head-t rv"><span class="eyebrow">{esc(ctx.PACK_NAMES[pack['pack']].upper())} OPENED</span><h2 class="d h-m">YOU PULLED</h2></div>
    <div class="packrow">{cards_html}</div>
    {buttons}
  </section>"""

    # Trades
    trades = ctx.q("SELECT * FROM card_trades WHERE guild_id = ? AND status = 'open' AND (from_id = ? OR to_id = ?) ORDER BY id DESC",
                   (gid, uid, uid))
    trade_rows = ""
    for t in trades:
        give = ctx.trade_card_rows(json.loads(t["give_cards"]))
        want = ctx.trade_card_rows(json.loads(t["want_cards"]))
        incoming = t["to_id"] == uid
        other = t["from_id"] if incoming else t["to_id"]

        def side(rows, coins):
            bits = [f'<span class="tr-card tier-{r["tier"]}">{esc(ctx.card_info(r)["name"])} <b>{ctx.card_info(r)["ovr"]}</b></span>' for r in rows]
            if coins:
                bits.append(f'<span class="tr-card">{coins:,} coins</span>')
            return "".join(bits) or '<span class="muted">Nothing</span>'
        you_give = side(want, t["want_coins"]) if incoming else side(give, t["give_coins"])
        you_get = side(give, t["give_coins"]) if incoming else side(want, t["want_coins"])
        actions = (f'<button class="btn btn-gold btn-sm" type="button" data-trade="{t["id"]}" data-a="accept">ACCEPT</button>'
                   f'<button class="btn btn-ghost btn-sm" type="button" data-trade="{t["id"]}" data-a="decline">DECLINE</button>') if incoming else \
                  f'<button class="btn btn-ghost btn-sm" type="button" data-trade="{t["id"]}" data-a="decline">WITHDRAW</button>'
        trade_rows += f"""
      <div class="trade">
        <span class="eyebrow-grey">{'FROM' if incoming else 'TO'} {esc(player_name(ctx, other).upper())} · ENDS {when_html(t['created_at'] + ctx.TRADE_HOURS * 3600, True)}</span>
        <div class="trade-sides"><div><span class="num-l">YOU GIVE</span>{you_give}</div><div><span class="num-l">YOU GET</span>{you_get}</div></div>
        <div class="btns">{actions}</div>
      </div>"""

    # Collection
    groups = {}
    for row in ctx.owned_cards(gid, uid, include_held=True):
        groups.setdefault((row["fighter_id"], row["tier"]), []).append(row)
    ordered = sorted(groups.values(), key=lambda rows: (CARD_TIER_ORDER.index(rows[0]["tier"]), -ctx.card_info(rows[-1])["ovr"]))
    grid = ""
    for i, rows in enumerate(ordered):
        info = ctx.card_info(rows[-1])
        held = any(r["status"] == "held" for r in rows)
        grid += (f'<div class="cardtile {stagger(i, 4)}" data-tier="{rows[0]["tier"]}">{pull_card_img(rows[-1]["id"], info["name"], info=info)}'
                 + (f'<span class="cardcount">×{len(rows)}</span>' if len(rows) > 1 else "")
                 + ('<span class="cardheld">IN A TRADE</span>' if held else "") + '</div>')
    upgrade_html = ""
    if "card_upgrades" in ctx.g:
        try:
            for row, now, price in ctx.card_upgrades(ctx.guild, uid)[:30]:
                old = ctx.card_info(row)
                tier_note = f" · becomes {CARD_TIER_TEXT[now['tier']].title()}" if now["tier"] != row["tier"] else ""
                upgrade_html += (f'<li><span class="prank-who"><b>{esc(now["name"])}</b> <span class="tab">{old.get("ovr")} → {now["ovr"]}</span>'
                                 f'<span class="muted">Card No. {row["id"]:04d}{esc(tier_note)}</span></span>'
                                 f'<button class="btn btn-gold btn-sm" type="button" data-upgrade="{row["id"]}" data-price="{price}">UPGRADE · {price:,}</button></li>')
        except Exception:
            traceback.print_exc()
    upgrade_section = (f'<section class="block bt" id="upgrades"><div class="head-t rv"><span class="eyebrow">FIGHTERS WHO HAVE IMPROVED</span>'
                       f'<h2 class="d h-m">UPGRADE CARDS</h2></div><ol class="prank prank-plain upglist">{upgrade_html}</ol>'
                       '<p class="note">Upgrading brings a card up to the fighter\'s current rating. The price depends on the new overall. '
                       'An upgraded card still sells as a spare for what it was pulled as.</p></section>') if upgrade_html else ""
    mine_options = "".join(
        f'<label class="tr-pick"><input type="checkbox" name="give" value="{r["id"]}"> {esc(ctx.card_label(r))}</label>'
        for r in reversed(ctx.owned_cards(gid, uid)))
    sell_btn = (f'<button class="btn btn-ghost" type="button" data-sellspares>SELL {len(spares)} SPARE{"S" if len(spares) != 1 else ""} (+{worth:,})</button>'
                if spares else "")
    body = page_hero("MY PFO", "MY CARDS", "CARD", f'<div class="evchips l-up">{chip("COLLECTION", f"{have}/{total}", "gold")}'
                     f'{chip("CARDS", sum(len(g) for g in groups.values()))}{chip("SPARES", len(spares))}</div>'
                     f'<div class="btns l-up"><a class="btn btn-gold" href="/shop">GET PACKS</a><a class="btn btn-ghost" href="/cards">ALL CARDS</a>{sell_btn}</div>') + f"""
<div class="wrap">
  {pack_html}
  {f'<section class="block bt"><div class="head-t rv"><h2 class="d h-m">OPEN TRADES</h2></div>{trade_rows}</section>' if trade_rows else ''}
  {upgrade_section}
  <section class="block bt"><div class="head-t rv"><span class="eyebrow">{have} OF {total} FIGHTERS</span><h2 class="d h-m">COLLECTION</h2></div>
    <div class="cardgrid">{grid or '<p class="empty">No cards yet. Packs are in the shop.</p>'}</div></section>
  <section class="block bt" id="newtrade"><div class="head-t rv"><span class="eyebrow">UP TO {ctx.TRADE_MAX_CARDS} CARDS A SIDE</span><h2 class="d h-m">MAKE A TRADE</h2></div>
    <div class="tradeform" data-tradeform>
      <label class="num-l" for="trwho">TRADE WITH</label>
      <input id="trwho" class="tr-in" type="search" placeholder="Start typing a name" autocomplete="off">
      <div id="trwhores" class="pickres"></div>
      <div class="tr-cols">
        <div><span class="num-l">YOUR CARDS</span><div class="tr-list" id="trmine">{mine_options or '<p class="muted">No cards free to trade.</p>'}</div>
          <label class="num-l" for="trgivec">ADD COINS</label><input id="trgivec" class="tr-in" type="number" min="0" step="50" value="0"></div>
        <div><span class="num-l">THEIR CARDS</span><div class="tr-list" id="trtheirs"><p class="muted">Pick who first.</p></div>
          <label class="num-l" for="trwantc">ASK FOR COINS</label><input id="trwantc" class="tr-in" type="number" min="0" step="50" value="0"></div>
      </div>
      <button class="btn btn-gold" type="button" id="trsend">SEND OFFER</button>
      <p class="note">The offer is posted in the Discord for them to accept. Your cards and coins are held until they answer, or for {ctx.TRADE_HOURS} hours.</p>
    </div>
  </section>
</div>"""
    return page(ctx, "My cards", "me", body, "Your PFO fighter card collection.")


# ------------------------------------------------------------
# Replays
# ------------------------------------------------------------

def site_host():
    return re.sub(r"^https?://", "", SITE_URL or "prestigefightingorg.com").split("/")[0].split(":")[0]


def replay_player(ctx, vod, eyebrow="LAST EVENT · REPLAY", show_results=True):
    if not vod:
        return ""
    video, clip = vod["video_id"], vod["clip_id"]
    host = site_host()
    if video:
        src = f"https://player.twitch.tv/?video=v{esc(video)}&parent={esc(host)}&autoplay=true&muted=true"
    else:
        src = f"https://clips.twitch.tv/embed?clip={esc(clip)}&parent={esc(host)}&autoplay=true&muted=true"
    frame = (f'<div class="watch-frame" data-replay="{esc(video or "")}" data-host="{esc(host)}">'
             f'<iframe src="{src}" title="{esc(vod["event"])} replay" allowfullscreen allow="autoplay; fullscreen"></iframe></div>')
    results = ""
    if show_results:
        fights = ctx.event_fights(ctx.gid, vod["event"]) if getattr(ctx, "event_fights", None) else []
        rows = "".join(result_row(ctx, f, i) for i, f in enumerate(list(reversed(fights))[:6]))
        if rows:
            results = (f'<div class="replay-res"><span class="num-l">RESULTS</span><div class="list">{rows}</div>'
                       f'<a class="btn btn-gold btn-sm" href="{event_url(vod["event"])}">FULL RESULTS</a></div>')
    url = vod["url"] if vod["url"].startswith("http") else "https://" + vod["url"]
    return f"""
  <section class="block bt replay" id="replay" aria-label="{esc(vod['event'])} replay">
    <div class="head rv"><div class="head-t"><span class="eyebrow">{esc(eyebrow)}</span><h2 class="d h-m">{esc(vod['event'].upper())}</h2></div>
      <a class="btn btn-ghost btn-sm" href="{esc(url)}" target="_blank" rel="noopener">WATCH ON TWITCH ↗</a></div>
    <div class="replay-grid{' replay-solo' if not results else ''}">{frame}{results}</div>
    <p class="note">Plays muted on a loop. Tap the player for sound.</p>
  </section>"""


def is_live_now(ctx):
    try:
        rows = ctx.q("SELECT live FROM twitch_state WHERE id = 1")
        return bool(rows and rows[0]["live"])
    except Exception:
        return False


def home_replay(ctx):
    fn = getattr(ctx, "latest_vod", None)
    if not fn or is_live_now(ctx):
        return ""
    try:
        return replay_player(ctx, fn(ctx.gid))
    except Exception:
        return ""


def add_page_routes(app, bot, g, serve, html_response):
    """Routes for the pages added with logins. Personal pages are built per visitor and never cached."""

    def guild():
        return pick_guild(bot, g)

    def private_response(text, status=200):
        return web.Response(text=text, status=status, content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "private, no-store"})

    async def personal(request, title, maker, need=None, need_text="You don't have access to this page."):
        if not bot.is_ready():
            return html_response(render_starting(), 503)
        gd = guild()
        if gd is None:
            return html_response(render_starting(), 503)
        ctx = Ctx(g, gd)
        viewer = Viewer(g, gd, read_session(g, request))
        try:
            if not viewer.session:
                html = await asyncio.to_thread(render_need_login, ctx, title, request.path_qs)
                return private_response(html)
            if not viewer.ok:
                html = await asyncio.to_thread(render_no_access, ctx, title, "You need to be in the PFO Discord to use this.")
                return private_response(html, 403)
            if need and not viewer.levels.get(need):
                html = await asyncio.to_thread(render_no_access, ctx, title, need_text)
                return private_response(html, 403)
            html = await asyncio.to_thread(maker, ctx, viewer, request.query)
            return private_response(html)
        except Exception as error:
            traceback.print_exc()
            note = g.get("note_error")
            if note:
                note(f"Website page: {request.path}", error, viewer.user_id)
            return private_response("<!doctype html><meta charset=utf-8><body style='background:#08080A;color:#eee;font:16px system-ui;padding:40px'>"
                                    "<p>Something went wrong loading this page. Staff have been told.</p><p><a style='color:#E2C27A' href='/'>Home</a></p>", 500)

    async def me_page(request):
        return await personal(request, "My PFO", render_me)

    async def my_cards_page(request):
        return await personal(request, "My cards", render_my_cards)

    async def cards_page(request):
        return await serve(request, "cards", render_cards)

    # Profile Theme banners: the normal profile banner in the theme's colour (used by /profile in Discord).
    _theme_banners = _THEME_BANNERS
    _theme_lock = asyncio.Lock()

    async def make_theme_banner(theme):
        hit = _theme_banners.get(theme)
        if hit and time.time() - hit[0] < 6 * 3600:
            return hit[1]
        async with _theme_lock:
            hit = _theme_banners.get(theme)
            if hit and time.time() - hit[0] < 6 * 3600:
                return hit[1]
            url = g["asset_url"](g["PROFILE_BANNER_FILE"]) if g.get("asset_url") else None
            if not url:
                return None
            import aiohttp
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
                async with session.get(url) as response:
                    if response.status != 200:
                        print(f"Theme banner: couldn't load {url} ({response.status})")
                        return None
                    source = await response.read()
            data = await asyncio.to_thread(g["themed_banner_gif"], source, theme)
            _theme_banners[theme] = (time.time(), data)
            print(f"Theme banner ready: {theme} ({len(data) // 1024} KB)")
            return data

    async def theme_banner(request):
        theme = request.match_info.get("theme", "")
        if theme not in (g.get("PROFILE_THEME_TINTS") or {}) or "themed_banner_gif" not in g:
            raise web.HTTPNotFound()
        try:
            data = await make_theme_banner(theme)
        except Exception as error:
            print(f"Theme banner {theme} failed: {error}")
            data = None
        if not data:
            raise web.HTTPNotFound()
        return web.Response(body=data, content_type="image/gif", headers={"Cache-Control": "public, max-age=86400"})

    async def warm_theme_banners():
        await asyncio.sleep(30)
        for theme in (g.get("PROFILE_THEME_TINTS") or {}):
            try:
                await make_theme_banner(theme)
            except Exception as error:
                print(f"Theme banner warm-up {theme} failed: {error}")

    if "themed_banner_gif" in g:
        try:
            asyncio.get_event_loop().create_task(warm_theme_banners())
        except Exception as error:
            print(f"Theme banner warm-up not started: {error}")

    _card_png = {}

    async def card_image(request):
        kind = request.match_info.get("kind", "")
        raw = request.match_info.get("ident", "")
        if kind not in ("fighter", "pull") or not raw.isdigit():
            raise web.HTTPNotFound()
        gd = guild()
        if gd is None:
            raise web.HTTPServiceUnavailable()
        key = (kind, int(raw), request.query.get("v", ""))
        hit = _card_png.get(key)
        if hit and time.time() - hit[0] < 600:
            data = hit[1]
        else:
            if kind == "fighter":
                member = gd.get_member(int(raw))
                if not member:
                    raise web.HTTPNotFound()
                data = await g["card_png_for_fighter"](gd, member)
            else:
                rows = g["discipline_query"]("SELECT * FROM card_pulls WHERE id = ? AND guild_id = ?", (int(raw), gd.id))
                if not rows:
                    raise web.HTTPNotFound()
                data = await g["card_png_for_pull"](gd, rows[0])
            if not data:
                raise web.HTTPNotFound()
            if len(_card_png) > 300:
                _card_png.clear()
            _card_png[key] = (time.time(), data)
        headers = {"Cache-Control": "public, max-age=600"}
        if request.query.get("download"):
            headers["Content-Disposition"] = f'attachment; filename="pfo-card-{raw}.png"'
        return web.Response(body=data, content_type="image/png", headers=headers)

    @action_route(bot, g, bucket="cards", limit=20, window=60)
    async def cards_pack(viewer, body, request):
        gd = guild()
        pack_id = _int(body.get("pack_id"), 0)
        rows = g["discipline_query"]("SELECT * FROM card_packs WHERE id = ? AND user_id = ? AND guild_id = ?", (pack_id, viewer.user_id, gd.id))
        if not rows:
            raise ActionError("That pack isn't yours.")
        if rows[0]["decided"]:
            raise ActionError("Already done.")
        if body.get("decision") == "sell":
            total = g["sell_cards"](gd.id, viewer.user_id, g["duplicates_in_pack"](gd.id, viewer.user_id, pack_id))
            message = f"Sold for {total:,} coins."
        else:
            total, message = 0, "Kept. You can sell spares any time."
        g["discipline_query"]("UPDATE card_packs SET decided = ? WHERE id = ?", ("sell" if body.get("decision") == "sell" else "keep", pack_id), write=True)
        return {"ok": True, "message": message, "balance": g["get_wallet"](gd.id, viewer.user_id)["balance"]}

    @action_route(bot, g, bucket="themes", limit=20, window=60)
    async def use_theme(viewer, body, request):
        gd = guild()
        if "switch_theme" not in g:
            raise ActionError("Themes aren't switched on yet.")
        key = str(body.get("theme") or "")
        message = g["switch_theme"](gd.id, viewer.user_id, None if key == "none" else key)
        if message.startswith("❌"):
            raise ActionError(message.replace("❌ ", ""))
        return {"ok": True, "message": message.replace("🎨 ", "").replace("**", "")}

    @action_route(bot, g, bucket="cards", limit=20, window=60)
    async def cards_upgrade(viewer, body, request):
        gd = guild()
        if "upgrade_card" not in g:
            raise ActionError("Card upgrades aren't switched on yet.")
        ok, message = g["upgrade_card"](gd, viewer.user_id, _int(body.get("card_id"), 0))
        if not ok:
            raise ActionError(message.replace("❌ ", ""))
        return {"ok": True, "message": message.replace("⬆️ ", "").replace("**", "").replace(g.get("COIN", ""), "").replace("  ", " "),
                "balance": g["get_wallet"](gd.id, viewer.user_id)["balance"]}

    @action_route(bot, g, bucket="spin", limit=10, window=60)
    async def daily_spin(viewer, body, request):
        gd = guild()
        if "do_spin" not in g:
            raise ActionError("The daily spin isn't switched on yet.")
        blocked = g["member_too_new"](gd, viewer.user_id) if "member_too_new" in g else None
        if blocked:
            raise ActionError(re.sub(r"[*_`]", "", blocked))
        result = g["do_spin"](gd.id, viewer.user_id)
        if not result["claimed"]:
            raise ActionError("You've already spun today. The wheel resets at midnight UK time.")
        key, emoji, label, _, reward = result["prize"]
        if key == "again":
            message = "Spin again! You get one more spin today."
        else:
            message = f"You won {label}!"
            if result.get("pack_id"):
                message += " Your cards are on My cards."
            elif not isinstance(reward, int) and reward not in g.get("PACK_ITEMS", {}):
                message += " It's in My items and is used on your next bet."
        if result.get("top_up"):
            message += f" You were nearly out, so you got topped up to {g['BROKE_TOP_UP']:,}."
        return {"ok": True, "message": message, "index": result["index"], "again": key == "again",
                "pack_id": result.get("pack_id"), "streak": result["streak"],
                "balance": g["get_wallet"](gd.id, viewer.user_id)["balance"]}

    @action_route(bot, g, bucket="cards", limit=20, window=60)
    async def cards_sell_spares(viewer, body, request):
        gd = guild()
        spares = g["spare_cards"](gd.id, viewer.user_id)
        if not spares:
            raise ActionError("No spare cards to sell.")
        total = g["sell_cards"](gd.id, viewer.user_id, spares)
        return {"ok": True, "message": f"Sold {len(spares)} spare card{'s' if len(spares) != 1 else ''} for {total:,} coins.",
                "balance": g["get_wallet"](gd.id, viewer.user_id)["balance"]}

    @action_route(bot, g, bucket="trade", limit=10, window=60)
    async def cards_trade(viewer, body, request):
        gd = guild()
        to = gd.get_member(_int(body.get("to"), 0))
        if not to or to.bot:
            raise ActionError("Pick who you're trading with.")
        give = [_int(x, 0) for x in (body.get("give") or [])][:5]
        want = [_int(x, 0) for x in (body.get("want") or [])][:5]
        trade_id, error = g["create_trade"](gd.id, viewer.user_id, to.id, [x for x in give if x], [x for x in want if x],
                                            max(0, _int(body.get("give_coins"), 0) or 0), max(0, _int(body.get("want_coins"), 0) or 0))
        if error:
            raise ActionError(re.sub(r"^[^\w]+", "", error).replace("**", ""))
        posted = await g["post_web_trade"](gd, trade_id)
        await g["trade_log"](gd, f"<@{viewer.user_id}> offered <@{to.id}> a trade from the website (#{trade_id}).")
        return {"ok": True, "message": "Offer sent." + ("" if posted else " (It couldn't be posted in the Discord, but they can see it on My cards.)")}

    @action_route(bot, g, bucket="trade", limit=20, window=60)
    async def cards_trade_respond(viewer, body, request):
        gd = guild()
        trade = g["get_trade"](_int(body.get("trade_id"), 0))
        if not trade or trade["guild_id"] != gd.id or viewer.user_id not in (trade["from_id"], trade["to_id"]):
            raise ActionError("That trade isn't yours.")
        if trade["status"] != "open":
            raise ActionError("That trade is closed.")
        if body.get("action") == "accept":
            if viewer.user_id != trade["to_id"]:
                raise ActionError("Only the person it's for can accept.")
            error = g["complete_trade"](trade, viewer.user_id)
            if error and g["get_trade"](trade["id"])["status"] == "open":
                raise ActionError(re.sub(r"^[^\w]+", "", error).replace("**", ""))
            message = error or "Trade done. The cards are yours."
            if not error:
                await g["trade_log"](gd, f"<@{trade['from_id']}> and <@{trade['to_id']}> traded on the website (#{trade['id']}).")
        else:
            g["release_trade"](trade, "withdrawn" if viewer.user_id == trade["from_id"] else "declined", viewer.user_id)
            message = "Trade withdrawn." if viewer.user_id == trade["from_id"] else "Trade declined."
        await g["refresh_trade_post"](trade["id"])
        return {"ok": True, "message": message, "balance": g["get_wallet"](gd.id, viewer.user_id)["balance"]}

    async def cards_of(request):
        viewer = viewer_for(bot, g, request)
        if not viewer.ok:
            return jres({"cards": []}, 401)
        gd = guild()
        uid = _int(request.query.get("user"), 0)
        rows = g["owned_cards"](gd.id, uid) if uid and uid != viewer.user_id else []
        return jres({"cards": [{"id": r["id"], "label": re.sub(r"^\S+\s", "", g["card_label"](r)), "tier": r["tier"]} for r in reversed(rows)]})

    async def teams_page(request):
        return await serve(request, "teams", render_teams)

    async def team_page(request):
        raw = request.match_info.get("team_id", "")
        if not raw.isdigit():
            return await serve(request, "404", render_404, 404)
        return await serve(request, f"team:{raw}", lambda ctx: render_team(ctx, int(raw)))

    async def staff_public(request):
        return await serve(request, "staffpublic", render_staff_public)

    async def staff_page(request):
        return await personal(request, "Staff", render_staff, "staff", "The staff dashboard is for Helpers and above.")

    async def commentary_page(request):
        return await personal(request, "Commentary", render_commentary, "commentary",
                              "The commentary desk is for Helpers and above and the [COMMENTARY] role.")

    @action_route(bot, g, need="commentary", bucket="cnotes", limit=60, window=60)
    async def commentary_note(viewer, body, request):
        gd = guild()
        card_id = _int(body.get("card_id"), 0)
        pair = str(body.get("pair") or "")
        if not card_id or not re.fullmatch(r"\d+-\d+", pair):
            raise ActionError("That fight couldn't be found.")
        text = str(body.get("text") or "")[:3000]
        g["discipline_query"]("INSERT OR REPLACE INTO commentary_notes (guild_id, card_id, pair, text, updated_by, updated_at) "
                              "VALUES (?, ?, ?, ?, ?, ?)", (gd.id, card_id, pair, text, viewer.user_id, int(time.time())), write=True)
        return {"ok": True, "message": "Saved"}

    @action_route(bot, g, need="staff", bucket="ctitle", limit=30, window=60)
    async def commentary_title(viewer, body, request):
        gd = guild()
        card_id = _int(body.get("card_id"), 0)
        pair = str(body.get("pair") or "")
        if not card_id or not re.fullmatch(r"\d+-\d+", pair):
            raise ActionError("That fight couldn't be found.")
        if body.get("on"):
            g["discipline_query"]("INSERT OR REPLACE INTO commentary_titles (guild_id, card_id, pair, set_by, set_at) VALUES (?, ?, ?, ?, ?)",
                                  (gd.id, card_id, pair, viewer.user_id, int(time.time())), write=True)
            return {"ok": True, "message": "Marked as a title fight."}
        g["discipline_query"]("DELETE FROM commentary_titles WHERE guild_id = ? AND card_id = ? AND pair = ?", (gd.id, card_id, pair), write=True)
        return {"ok": True, "message": "No longer a title fight."}

    async def overlay_page(request):
        logo = ""
        try:
            logo = g["asset_url"](g["LOGO_FILE"]) if g.get("asset_url") else ""
        except Exception:
            pass
        return web.Response(text=OVERLAY_PAGE.replace("__LOGO__", esc(logo or "")), content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store"})

    async def overlay_api(request):
        gd = guild()
        if gd is None or not bot.is_ready():
            return jres({"ok": False}, 503)
        try:
            data = await asyncio.to_thread(overlay_payload, Ctx(g, gd))
        except Exception as error:
            print(f"Overlay state failed: {error}")
            return jres({"ok": False}, 500)
        return jres(dict(data, ok=True))

    @action_route(bot, g, need="commentary", bucket="overlay", limit=120, window=60)
    async def overlay_set(viewer, body, request):
        gd = guild()
        ctx = Ctx(g, gd)
        state = overlay_state(ctx)
        card_id = _int(body.get("card_id"), 0) or state["card_id"]
        if card_id and not ctx.q("SELECT id FROM card_notices WHERE guild_id = ? AND id = ?", (gd.id, card_id)):
            raise ActionError("That card couldn't be found.")
        pair = state["pair"] if card_id == state["card_id"] else ""
        message = "Overlay updated"
        if "pair" in body:
            pair = str(body.get("pair") or "")
            if pair and not re.fullmatch(r"\d+-\d+", pair):
                raise ActionError("That fight couldn't be found.")
            message = "Now showing this fight"
        show = state["show"]
        if "show" in body:
            show = str(body.get("show") or "")
            if show not in OVERLAY_SHOWS:
                raise ActionError("Pick something to show.")
            message = {"off": "Overlay hidden", "result": "Showing the result"}.get(show, "Showing on stream")
        swap = bool(body["swap"]) if "swap" in body else state["swap"]
        auto = bool(body["auto"]) if "auto" in body else state["auto"]
        if "swap" in body:
            message = "Corners swapped" if swap else "Corners back to normal"
        if "auto" in body:
            message = "Results will pop up by themselves" if auto else "Results only show when you press Result"
        g["discipline_query"]("INSERT OR REPLACE INTO overlay_state (guild_id, card_id, pair, show, swap, auto, updated_by, updated_at) "
                              "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                              (gd.id, card_id, pair, show, 1 if swap else 0, 1 if auto else 0, viewer.user_id, time.time_ns()), write=True)
        return {"ok": True, "message": message}

    async def stats_page(request):
        return await personal(request, "Site stats", render_stats, "senior", "Site stats are for Head Moderators and above.")

    async def shop(request):
        return await serve(request, "shop", render_shop)

    async def social(request):
        return await serve(request, "social", render_social)

    async def records(request):
        return await serve(request, "records", render_records)

    async def awards(request):
        return await serve(request, "awards", render_awards)

    async def week(request):
        wanted = (request.query.get("w") or "")[:10]
        if wanted and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", wanted):
            wanted = ""
        return await serve(request, f"week:{wanted}", lambda ctx: render_week(ctx, wanted or None))

    async def app_page(request):
        return await serve(request, "app", render_app)

    async def offline(request):
        return await serve(request, "offline", lambda ctx: page(ctx, "Offline", "home", page_hero("NO CONNECTION", "OFFLINE", "PFO") +
                                                                  '<div class="wrap"><section class="block"><p class="muted">You\'re offline. Pages you\'ve opened before will '
                                                                  'still load. Try again when you have signal.</p></section></div>'))

    async def manifest(request):
        return web.Response(text=manifest_json(), content_type="application/manifest+json", headers={"Cache-Control": "public, max-age=86400"})

    async def service_worker(request):
        return web.Response(text=SERVICE_WORKER.replace("__VERSION__", SITE_VERSION), content_type="application/javascript",
                            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})

    async def icon_svg(request):
        return web.Response(text=ICON_SVG, content_type="image/svg+xml", headers={"Cache-Control": "public, max-age=604800"})

    async def icon(request):
        size = 512 if "512" in request.path else 192
        data = await asyncio.to_thread(icon_png, size)
        if not data:
            return redirect("/icon.svg")
        return web.Response(body=data, content_type="image/png", headers={"Cache-Control": "public, max-age=604800"})

    # ---------------- personal fragments ----------------
    async def home_panel(request):
        viewer = viewer_for(bot, g, request)
        if not viewer.ok:
            return jres({"html": ""})
        try:
            html = await asyncio.to_thread(render_home_panel, Ctx(g, guild()), viewer)
        except Exception as error:
            traceback.print_exc()
            note = g.get("note_error")
            if note:
                note("Website: home panel", error, viewer.user_id)
            html = ""
        return jres({"html": html})

    @action_route(bot, g, bucket="tasks", limit=6, window=60)
    async def claim_tasks(viewer, body, request):
        gd = guild()
        blocked = g["member_too_new"](gd, viewer.user_id)
        if blocked:
            raise ActionError(re.sub(r"^[^\w]+", "", blocked).replace("**", ""))
        total, names = g["claim_tasks"](gd.id, viewer.user_id)
        if not total:
            raise ActionError("Nothing to claim yet.")
        return {"ok": True, "message": f"Claimed {total:,} coins.", "balance": g["get_wallet"](gd.id, viewer.user_id)["balance"]}

    # ---------------- staff actions ----------------
    @action_route(bot, g, need="staff", bucket="staff", limit=40, window=60)
    async def staff_fight(viewer, body, request):
        gd = guild()
        fight_id = _int(body.get("fight_id"), 0)
        if body.get("action") == "remove":
            ok, message = await g["web_remove_fight"](gd, fight_id, viewer.user_id)
        else:
            edits = {}
            for key in ("method", "round", "event"):
                if body.get(key) not in (None, ""):
                    edits[key] = body.get(key)
            if body.get("title_fight") is not None:
                edits["title_fight"] = bool(body.get("title_fight"))
            if body.get("swap"):
                edits["swap"] = True
            ok, message = await g["web_edit_fight"](gd, fight_id, viewer.user_id, edits)
        if not ok:
            raise ActionError(message)
        _cache.clear()
        return {"ok": True, "message": message}

    @action_route(bot, g, need="staff", bucket="staff", limit=40, window=60)
    async def staff_rank(viewer, body, request):
        gd = guild()
        rank = body.get("rank")
        rank = None if rank in (None, "", "remove") else _int(rank)
        if body.get("rank") not in (None, "", "remove") and rank is None:
            raise ActionError("Pick a rank.")
        ok, message = await g["web_set_rank"](gd, str(body.get("weight", "")), _int(body.get("user_id"), 0), rank, viewer.user_id)
        if not ok:
            raise ActionError(message)
        _cache.clear()
        return {"ok": True, "message": message}

    @action_route(bot, g, need="staff", bucket="staff", limit=40, window=60)
    async def staff_shop(viewer, body, request):
        ok, message = await g["web_shop_decision"](guild(), _int(body.get("item_id"), 0), viewer.user_id, bool(body.get("approve")))
        if not ok:
            raise ActionError(message)
        return {"ok": True, "message": message}

    async def staff_fight_info(request):
        viewer = viewer_for(bot, g, request)
        if not viewer.ok or not viewer.levels["staff"]:
            return jres({"ok": False}, 403)
        fight = g["get_fight"](guild().id, _int(request.query.get("id"), 0))
        if not fight:
            return jres({"ok": False}, 404)
        return jres({"ok": True, "id": fight["id"], "method": fight["method"], "round": fight["round"], "event": fight["event"] or "",
                     "title_fight": bool(fight["title_fight"]), "winner": fighter_name(Ctx(g, guild()), fight["winner_id"], fight["winner_name"]),
                     "loser": fighter_name(Ctx(g, guild()), fight["loser_id"], fight["loser_name"])})

    for path, handler in (("/me/cards", my_cards_page), ("/cards", cards_page), ("/cardimg/{kind}/{ident}.png", card_image),
                          ("/theme-banner/{theme}.gif", theme_banner),
                          ("/api/cards/of", cards_of)):
        app.router.add_get(path, handler)
    for path, handler in (("/api/cards/pack", cards_pack), ("/api/cards/sell", cards_sell_spares), ("/api/cards/upgrade", cards_upgrade), ("/api/themes/use", use_theme),
                          ("/api/spin", daily_spin), ("/api/cards/trade", cards_trade),
                          ("/api/cards/trade/respond", cards_trade_respond)):
        app.router.add_post(path, handler)
    # ---- staff fighter notes (Moderator+ only; never sent to anyone else) ----
    def note_json(viewer, row):
        own = row["author_id"] == viewer.user_id
        ctx_ = Ctx(g, guild())
        return {"id": row["id"], "kind": row["kind"], "kind_name": NOTE_KINDS.get(row["kind"], row["kind"]), "text": row["text"],
                "pinned": bool(row["pinned"]), "author": player_name(ctx_, row["author_id"]), "at": row["created_at"],
                "edited": bool(row["edited_at"]), "can_edit": own or viewer.levels["senior"]}

    async def staff_notes_list(request):
        viewer = viewer_for(bot, g, request)
        if not viewer.ok or not viewer.levels["mod"]:
            return jres({"ok": False}, 403)
        uid = _int(request.query.get("user_id"), 0)
        rows = g["discipline_query"]("SELECT * FROM staff_notes WHERE guild_id = ? AND user_id = ? ORDER BY pinned DESC, created_at DESC",
                                     (guild().id, uid))
        return jres({"ok": True, "notes": [note_json(viewer, r) for r in rows], "kinds": NOTE_KINDS})

    @action_route(bot, g, need="mod", bucket="notes", limit=40, window=60)
    async def staff_notes_change(viewer, body, request):
        gd = guild()
        action = body.get("action")
        if action == "add":
            uid = _int(body.get("user_id"), 0)
            text = str(body.get("text") or "").strip()[:1000]
            kind = body.get("kind") if body.get("kind") in NOTE_KINDS else "general"
            if not uid or not text:
                raise ActionError("Write a note first.")
            g["discipline_query"]("INSERT INTO staff_notes (guild_id, user_id, author_id, kind, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                                  (gd.id, uid, viewer.user_id, kind, text, int(time.time())), write=True)
            return {"ok": True, "message": "Note added."}
        rows = g["discipline_query"]("SELECT * FROM staff_notes WHERE id = ? AND guild_id = ?", (_int(body.get("note_id"), 0), gd.id))
        if not rows:
            raise ActionError("That note doesn't exist any more.")
        row = rows[0]
        can_edit = row["author_id"] == viewer.user_id or viewer.levels["senior"]
        if action == "pin":
            g["discipline_query"]("UPDATE staff_notes SET pinned = ? WHERE id = ?", (0 if row["pinned"] else 1, row["id"]), write=True)
            return {"ok": True, "message": "Unpinned." if row["pinned"] else "Pinned."}
        if not can_edit:
            raise ActionError("You can only change your own notes. Head Moderators and above can change anyone's.")
        if action == "edit":
            text = str(body.get("text") or "").strip()[:1000]
            kind = body.get("kind") if body.get("kind") in NOTE_KINDS else row["kind"]
            if not text:
                raise ActionError("A note can't be empty. Delete it instead.")
            g["discipline_query"]("UPDATE staff_notes SET text = ?, kind = ?, edited_at = ? WHERE id = ?",
                                  (text, kind, int(time.time()), row["id"]), write=True)
            return {"ok": True, "message": "Note saved."}
        if action == "delete":
            g["discipline_query"]("DELETE FROM staff_notes WHERE id = ?", (row["id"],), write=True)
            return {"ok": True, "message": "Note deleted."}
        raise ActionError("Unknown action.")

    # ---------------- event desk, sign-up DMs and warnings (Moderator+) ----------------

    def desk_page(title, maker):
        async def handler(request):
            return await personal(request, title, maker, "mod", "This page is for Moderators and above.")
        return handler

    def staff_state(maker):
        async def handler(request):
            viewer = viewer_for(bot, g, request)
            if not viewer.ok or not viewer.levels["mod"]:
                return jres({"ok": False, "message": "This page is for Moderators and above."}, 403)
            try:
                return jres(await asyncio.to_thread(maker, Ctx(g, guild()), request.query))
            except ActionError as error:
                return jres({"ok": False, "message": error.message}, error.status)
        return handler

    def desk_notice(value):
        notice = g["get_notice"](_int(value, 0))
        if not notice or notice["guild_id"] != guild().id:
            raise ActionError("That card doesn't exist any more.", 404)
        return notice

    def desk_get(ctx, query):
        return desk_state(ctx, desk_notice(query["card"]), query.get("key", "")) if query.get("card") else desk_index(ctx)

    @action_route(bot, g, need="mod", bucket="eventdesk", limit=60, window=60)
    async def desk_action(viewer, body, request):
        gd, what, c = guild(), body.get("action"), Ctx(g, guild())

        if what in ("preview", "send"):
            rows = g["discipline_query"]("SELECT * FROM fight_cards WHERE id = ? AND guild_id = ?", (_int(body.get("saved"), 0), gd.id))
            if not rows:
                raise ActionError("Pick a saved card first.")
            card = rows[0]
            if desk_card_notice(c, card):
                raise ActionError(f"The DMs for {card['event']} have already gone out. Open it from the list instead.", 409)
            kind = body.get("kind")
            if kind not in ("live_card", "fight_night"):
                raise ActionError("Choose Live Card or Fight Night.")
            moment = g["parse_event_datetime"](str(body.get("when") or "")[:60])
            when = int(moment.timestamp()) if moment else 0
            if not when:
                raise ActionError("Write the date and time like 09/01/2027 20:00 (UK time).")
            if not time.time() < when < time.time() + 180 * 86400:
                raise ActionError("That time has already passed." if when <= time.time() else "That date is too far away. Check the year.")
            fighters = g["saved_card_fighters"](gd, card["id"])
            missing = [clean_name(c, name) for _, name, member, _ in fighters if not member]
            if what == "preview":
                user_id, _, _, opponent = fighters[0]
                sizes = g["saved_card_sizes"](card)
                spot = g["bout_spots"](len(fighters) // 2, *(sizes or (None, None, None)))[0]
                embed = g["create_selection_dm_embed"](
                    kind, event=card["event"], event_date=str(when), deadline=str(when), spot=spot,
                    opponent_text=f"**{fighter_name(c, opponent)}**", venue=g["latest_venue"](gd.id, kind))
                return {"ok": True, "message": "", "embed": desk_embed(embed), "to": fighter_name(c, user_id), "count": len(fighters), "missing": missing,
                        "button": "Check In" if kind == "live_card" else ""}
            notice_id = await g["web_send_card_dms"](gd, viewer.user_id, card, kind, when)
            _cache.clear()
            return {"ok": True, "message": f"Sending {len(fighters)} DMs. This page shows each one as it goes.", "card": notice_id}

        notice = desk_notice(body.get("card"))
        busy = notice["id"] in g["_card_dms_running"]

        if what == "resend":
            if busy:
                raise ActionError("The DMs are still going out.")
            count = g["web_resend_card_dms"](gd, viewer.user_id, notice)
            return {"ok": True, "message": f"Trying {count} again." if count else "Everyone has had their DM."}

        if what == "remind":
            if notice["kind"] != "live_card" or not notice["active"]:
                raise ActionError("Check-in isn't open for this card.")
            if busy:
                raise ActionError("The card DMs are still going out. Try again when they're done.")
            count, wait = g["web_remind_checkins"](gd, viewer.user_id, notice)
            if wait:
                raise ActionError(f"A reminder just went out. You can send another in {wait} minute{'s' if wait != 1 else ''}.")
            return {"ok": True, "message": f"Reminding {count} fighter{'s' if count != 1 else ''}." if count else "Everyone has checked in."}

        a, b = _int(body.get("a"), 0), _int(body.get("b"), 0)
        pairs = [(x, y) for x, y, _ in g["notice_layout"](notice)]
        if (a, b) not in pairs:
            raise ActionError("That fight has changed. Here's the newest card.", 409)
        off = frozenset((a, b)) in g["notice_cancelled"](notice)
        done = frozenset((a, b)) in g["results_logged_for"](gd.id, [(a, b)], notice["created_at"])

        if done:
            raise ActionError("That fight already has a result. Change it on the Results page.", 409)

        if what in ("cancel", "restore"):
            if off == (what == "cancel"):
                raise ActionError("That's already done.", 409)
            message = await g["web_cancel_fight"](gd, viewer.user_id, notice, a, b, what == "cancel", body.get("dm") is not False)
            _cache.clear()
            return {"ok": True, "message": message}

        if off:
            raise ActionError("That fight is cancelled. Put it back on first.", 409)

        if what == "replace":
            if busy:
                raise ActionError("The card DMs are still going out. Try again when they're done.")
            out, new = _int(body.get("out"), 0), gd.get_member(_int(body.get("new"), 0))
            if out not in (a, b):
                raise ActionError("Choose who is dropping out.")
            if not new or new.bot or new.id == out:
                raise ActionError("Choose the replacement from the list.")
            if g["get_card_fighter"](notice["id"], new.id):
                raise ActionError(f"{fighter_name(c, new.id)} is already on this card.")
            if g["get_active_suspension"](gd.id, new.id):
                raise ActionError(f"{fighter_name(c, new.id)} is suspended.")
            member = gd.get_member(out)
            lines = await g["replace_fighter"](gd, notice, out, member.display_name if member else fighter_name(c, out), new,
                                               body.get("dm") is not False, viewer.user_id)
            _cache.clear()
            text = re.sub(r"<@!?(\d+)>", lambda match: fighter_name(c, int(match.group(1))), " ".join(lines))
            return {"ok": True, "message": re.sub(r"[*_`]", "", text)}

        if what == "result":
            winner, method = _int(body.get("winner"), 0), body.get("method")
            if method not in g["METHOD_LABELS"]:
                raise ActionError("Choose how it ended.")
            if winner not in (a, b):
                raise ActionError("Choose the winner.")
            number = _int(body.get("round"), 0)
            division = body.get("division") if body.get("division") in g["DIVISION_NAMES"] else None
            belt = body.get("belt")
            if belt in ("title", "interim") and not division:
                raise ActionError("Choose the weight class for a title fight.")
            ok, message = await g["web_log_result"](gd, viewer.member, pairs, notice["created_at"], {
                "winner_id": winner, "loser_id": b if winner == a else a, "method": method,
                "round": number if 1 <= number <= 5 and method in ("KO/TKO", "SUB", "DQ") else None, "division": division,
                "title_fight": belt == "title", "interim": belt == "interim", "event": row_get(notice, "event"), "date": g["today_iso"]()})
            _cache.clear()
            if not ok:
                raise ActionError(message, 409)
            return {"ok": True, "message": re.sub(r"<@!?(\d+)>", lambda match: fighter_name(c, int(match.group(1))), message)}

        raise ActionError("Unknown action.")

    @action_route(bot, g, need="mod", bucket="signupdms", limit=120, window=60)
    async def outreach_action(viewer, body, request):
        gd, what, kind = guild(), body.get("action"), body.get("kind")
        session = g["get_session"](_int(body.get("session"), 0))
        if kind not in g["OUTREACH_KINDS"] or not session or session["guild_id"] != gd.id or session["active"] != 1:
            raise ActionError("Those sign-ups are closed.")
        if what in ("add", "remove", "tick", "untick"):
            user_id = _int(body.get("user"), 0)
            try:
                g["edit_outreach"](gd, kind, session, user_id, what)
            except g["CardInputError"] as error:
                raise ActionError(str(error), 409)
            name = fighter_name(Ctx(g, gd), user_id)
            return {"ok": True, "message": {"add": f"{name} is on the list.", "remove": f"{name} is off the list."}.get(what, "")}
        if what == "preview":
            user_id = _int(body.get("user"), 0)
            person = next((p for p in await asyncio.to_thread(g["outreach_people"], gd, kind, session) if p["id"] == user_id), None)
            if not person:
                raise ActionError("They don't need this DM any more.")
            return {"ok": True, "message": "", "embed": desk_embed(g["outreach_embed"](gd, kind, session, user_id, person["opponent"])),
                    "to": fighter_name(Ctx(g, gd), user_id), "buttons": ["Sign me up", "Not this time", "Stop these DMs"]}
        if what == "send":
            people = body.get("people")
            if not isinstance(people, list) or not people or len(people) > 500:
                raise ActionError("Tick at least one fighter.")
            try:
                count = g["approve_outreach"](gd, viewer.user_id, kind, session, [_int(uid, 0) for uid in people])
            except g["CardInputError"] as error:
                raise ActionError(str(error), 409)
            return {"ok": True, "message": f"Approved. Sending to {count} fighter{'s' if count != 1 else ''}."}
        if what == "skip":
            g["skip_outreach"](gd, viewer.user_id, kind, session)
            return {"ok": True, "message": "Skipped. Nobody gets this one."}
        raise ActionError("Unknown action.")

    @action_route(bot, g, need="mod", bucket="discipline", limit=30, window=60)
    async def discipline_action(viewer, body, request):
        gd, what, user_id = guild(), body.get("action"), _int(body.get("user"), 0)
        member = gd.get_member(user_id)
        name = fighter_name(Ctx(g, gd), user_id)
        reason = " ".join(str(body.get("reason") or "").split())[:500] or None
        plain = lambda text: re.sub(r"<t:(\d+)(?::\w)?>", lambda m: datetime.fromtimestamp(int(m.group(1)), timezone.utc).strftime("%d %B"),
                                    re.sub(r"<@!?\d+>", name, re.sub(r" ?\(<t:\d+:R>\)|[*_`]", "", text)))
        if what == "warn":
            if not member or member.bot:
                raise ActionError("Pick a member of the server.")
            if g["get_active_suspension"](gd.id, user_id):
                raise ActionError(f"{name} is already suspended.")
            # Two people warning at once (or a double tap) would suspend by accident.
            if _int(body.get("count"), -1) != len(g["active_warnings"](gd.id, user_id)):
                raise ActionError(f"{name}'s warnings just changed. Check them and try again.", 409)
            return {"ok": True, "message": plain(" ".join(await g["give_warning"](gd, member, viewer.user_id, reason, body.get("dm") is not False)))}
        if what == "count":
            if not member or member.bot:
                raise ActionError("Pick a member of the server.")
            return {"ok": True, "message": "", "count": len(g["active_warnings"](gd.id, user_id)), "suspended": bool(g["get_active_suspension"](gd.id, user_id))}
        if what == "unwarn":
            left = await g["take_warning_off"](gd, user_id, viewer.user_id)
            if left is None:
                raise ActionError(f"{name} has no warnings.")
            return {"ok": True, "message": f"Warning removed. {name} now has {left}/{g['MAX_WARNINGS']}."}
        if what == "lift":
            if not await g["lift_suspension"](gd, user_id, viewer.user_id):
                raise ActionError(f"{name} isn't suspended.")
            return {"ok": True, "message": f"{name} can sign up again. Their warnings are cleared."}
        if what in ("away", "back"):
            days = _int(body.get("days"), 0) if what == "away" else None
            if what == "away" and (not member or member.bot):
                raise ActionError("Pick a member of the server.")
            if what == "away" and not 1 <= days <= 180:
                raise ActionError("Away can be 1 to 180 days.")
            return {"ok": True, "message": plain(await g["set_away"](gd, user_id, viewer.user_id, days, reason))}
        raise ActionError("Unknown action.")

    for path, title, maker, state, action in (
        ("eventdesk", "Event desk", render_eventdesk, desk_get, desk_action),
        ("signupdms", "Sign-up DMs", render_signupdms, lambda ctx, query: outreach_state(ctx), outreach_action),
        ("discipline", "Warnings", render_discipline, lambda ctx, query: discipline_state(ctx), discipline_action),
    ):
        app.router.add_get(f"/{path}", desk_page(title, maker))
        app.router.add_get(f"/api/{path}", staff_state(state))
        app.router.add_post(f"/api/{path}", action)

    # ---------------- card builder (Moderator+) ----------------
    # Works on the same drafts as /createfights, so a card can be started
    # here and carried on in Discord, or the other way round.

    async def cardbuilder_page(request):
        return await personal(request, "Card builder", render_cardbuilder, "mod", "The card builder is for Moderators and above.")

    def builder_draft(viewer, draft_id):
        draft = g["get_card_draft"](_int(draft_id, 0))
        if not draft or draft["guild_id"] != guild().id or not (draft["shared"] or draft["author_id"] == viewer.user_id):
            raise ActionError("This card has already been saved or thrown away.", 404)
        return draft

    def builder_check(viewer, body):
        """The draft, as long as this page has the newest version of it."""
        draft = builder_draft(viewer, body.get("draft"))
        if draft["rev"] != _int(body.get("rev"), -1):
            raise ActionError("Someone else just changed this card. Here's the newest version.", 409)
        return draft

    async def cardbuilder_state(request):
        viewer = viewer_for(bot, g, request)
        if not viewer.ok or not viewer.levels["mod"]:
            return jres({"ok": False, "message": "The card builder is for Moderators and above."}, 403)
        try:
            if request.query.get("fighter"):
                member = guild().get_member(_int(request.query["fighter"], 0))
                if not member or member.bot:
                    raise ActionError("That member isn't in the server.", 404)
                return jres({"ok": True, "fighter": await asyncio.to_thread(builder_fighter, Ctx(g, guild()), member.id)})
            if request.query.get("rankings"):
                return jres(await asyncio.to_thread(builder_rankings, Ctx(g, guild())))
            if not request.query.get("draft"):
                return jres(await asyncio.to_thread(builder_index, Ctx(g, guild()), viewer))
            draft = builder_draft(viewer, request.query["draft"])
            if request.query.get("opponents"):
                member = guild().get_member(_int(request.query["opponents"], 0))
                if not member or member.bot:
                    raise ActionError("That member isn't in the server.", 404)
                return jres(await asyncio.to_thread(builder_opponents, Ctx(g, guild()), draft, member.id))
            return jres(await asyncio.to_thread(builder_state, Ctx(g, guild()), draft, request.query.get("key", "")))
        except ActionError as error:
            return jres({"ok": False, "message": error.message}, error.status)

    @action_route(bot, g, need="mod", bucket="cardbuilder", limit=120, window=60)
    async def cardbuilder_action(viewer, body, request):
        gd = guild()
        what = body.get("action")
        wrong = g["CardInputError"]

        if what == "open":
            # Carry on with the unfinished card for this sign-up, or start one.
            kind = body.get("type") if body.get("type") in g["SIGNUP_LABELS"] else None
            session = g["get_latest_signup_session"](gd.id, kind) if kind else None
            if not body.get("fresh"):
                old = g["draft_for_session"](gd.id, session) if kind and session else None
                if old:
                    return {"ok": True, "draft": old["id"], "message": f"Carrying on with {old['event']}."}
            bouts, sizes = g["resize_card"]([], [0, 0, 0], [5, 4, 0])
            draft_id = g["create_card_draft"](
                gd.id, viewer.user_id, g["default_card_name"](kind), [], kind, True, session["id"] if session else None, bouts, sizes)
            return {"ok": True, "draft": draft_id, "message": "New card started."}

        if what == "edit":
            rows = g["discipline_query"]("SELECT * FROM fight_cards WHERE id = ? AND guild_id = ?", (_int(body.get("card"), 0), gd.id))
            if not rows:
                raise ActionError("That card doesn't exist any more.")
            card = rows[0]
            for old in g["open_card_drafts"](gd.id):
                if old["card_id"] == card["id"] and old["shared"]:
                    return {"ok": True, "draft": old["id"], "message": f"Carrying on with {old['event']}."}
            bouts = [list(bout) for bout in g["saved_card_bouts"](card["id"])]
            draft_id = g["create_card_draft"](gd.id, viewer.user_id, card["event"], [], None, True, None, bouts,
                                              g["saved_card_sizes"](card), card["id"])
            return {"ok": True, "draft": draft_id, "message": f"Editing {card['event']}."}

        if what == "show":
            rows = g["discipline_query"]("SELECT * FROM fight_cards WHERE id = ? AND guild_id = ?", (_int(body.get("card"), 0), gd.id))
            if not rows:
                raise ActionError("That card doesn't exist any more.")
            show = body.get("show") is True
            g["set_fight_card_hidden"](gd.id, rows[0]["id"], not show)
            _cache.clear()
            await g["web_staff_log"](gd, viewer.user_id, f"{'showed' if show else 'hid'} the card **{rows[0]['event']}** {'on' if show else 'from'} the website.")
            return {"ok": True, "message": f"{rows[0]['event']} is on the website now." if show else f"{rows[0]['event']} is private until its DMs go out."}

        draft = builder_check(viewer, body)

        if what == "save":
            event, bouts, sizes = await asyncio.to_thread(builder_clean, Ctx(g, gd), draft, body)
            if not g["write_card_draft"](draft["id"], draft["rev"], event=event, bouts=bouts, sizes=sizes):
                raise ActionError("Someone else just changed this card. Here's the newest version.", 409)
        elif what == "auto":
            added, left = await asyncio.to_thread(builder_auto, Ctx(g, gd), draft)
            if added is None:
                raise ActionError("Someone else just changed this card. Here's the newest version.", 409)
        elif what == "publish":
            try:
                card_id, count = g["publish_card_draft"](gd, draft, viewer.user_id)
            except wrong as error:
                raise ActionError(str(error))
            _cache.clear()
            await g["web_staff_log"](gd, viewer.user_id, f"{'changed' if draft['card_id'] else 'saved'} the card **{draft['event']}** "
                                                         f"({count} fight{'s' if count != 1 else ''}). See it with `/viewcard`.")
            private = not g["fight_card_public"](g["discipline_query"]("SELECT * FROM fight_cards WHERE id = ?", (card_id,))[0])
            return {"ok": True, "message": f"Saved {draft['event']} ({count} fight{'s' if count != 1 else ''})."
                                           + (" It's private until the DMs go out." if private else ""), "card": card_id}
        elif what == "discard":
            g["discipline_query"]("DELETE FROM card_drafts WHERE id = ? AND rev = ?", (draft["id"], draft["rev"]), write=True)
            return {"ok": True, "message": "Draft thrown away."}
        else:
            raise ActionError("Unknown action.")

        state = await asyncio.to_thread(builder_state, Ctx(g, gd), builder_draft(viewer, draft["id"]))
        if what == "auto":
            state["message"] = (f"Added {added} suggested fight{'s' if added != 1 else ''}." if added else "Nothing to add.") + \
                (f" {left} more would fit if you add fight slots." if left else "")
        return state

    app.router.add_get("/cardbuilder", cardbuilder_page)
    app.router.add_get("/api/cardbuilder", cardbuilder_state)
    app.router.add_post("/api/cardbuilder", cardbuilder_action)

    async def suggestions_page(request):
        return await personal(request, "Suggestions", render_ideas, "staff", "Only staff can read suggestions.")

    async def chat_page(request):
        return await personal(request, "Chat activity", render_chat_activity, "senior", "Chat activity is for Head Moderators and above.")

    async def how_page(request):
        return await serve(request, "how", render_how)

    for path, handler in (("/suggestions", suggestions_page), ("/chat-activity", chat_page), ("/how-pfo-works", how_page), ("/me", me_page), ("/dashboard", staff_page), ("/staff", staff_public), ("/teams", teams_page),
                          ("/team/{team_id}", team_page), ("/stats", stats_page), ("/shop", shop), ("/social", social),
                          ("/records", records), ("/awards", awards), ("/week", week), ("/app", app_page), ("/offline", offline),
                          ("/manifest.webmanifest", manifest), ("/sw.js", service_worker), ("/icon.svg", icon_svg),
                          ("/icon-192.png", icon), ("/icon-512.png", icon), ("/api/home", home_panel), ("/api/staff/fight", staff_fight_info),
                          ("/api/staff/notes", staff_notes_list), ("/commentary", commentary_page),
                          ("/overlay", overlay_page), ("/api/overlay/state", overlay_api)):
        app.router.add_get(path, handler)
    for path, handler in (("/api/tasks/claim", claim_tasks), ("/api/staff/fight", staff_fight), ("/api/staff/rank", staff_rank),
                          ("/api/staff/shop", staff_shop), ("/api/staff/notes", staff_notes_change),
                          ("/api/commentary/note", commentary_note), ("/api/commentary/title", commentary_title),
                          ("/api/overlay/set", overlay_set)):
        app.router.add_post(path, handler)


def make_app(bot, g):

    def html_response(text, status=200):
        return web.Response(text=text, status=status, content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "public, max-age=30, stale-while-revalidate=120"})

    async def serve(request, key, maker, status=200):
        if not bot.is_ready():
            return html_response(render_starting(), 503)
        try:
            text = await build(bot, g, key, maker)
        except Exception as error:
            traceback.print_exc()
            note = g.get("note_error")
            if note:
                note(f"Website page: {request.path}", error)
            return html_response("<!doctype html><meta charset=utf-8><body style='background:#08080A;color:#eee;font:16px system-ui;padding:40px'>"
                                 "<p>Something went wrong loading this page. Try again in a moment.</p><p><a style='color:#E2C27A' href='/'>Home</a></p>", 500)
        if text is None:
            return html_response(await build(bot, g, "404", render_404), 404)
        return html_response(text, status)

    async def home(request):
        return await serve(request, "home", render_home)

    async def rankings(request):
        division = request.query.get("d")
        return await serve(request, f"rankings:{division}", lambda ctx: render_rankings(ctx, division))

    async def fighters(request):
        return await serve(request, "fighters", render_fighters)

    async def fighter(request):
        raw = request.match_info.get("user_id", "")
        if not raw.isdigit():
            return await serve(request, "404", render_404, 404)
        return await serve(request, f"fighter:{raw}", lambda ctx: render_fighter(ctx, int(raw)))

    async def results(request):
        raw = request.query.get("page", "1")
        page_no = int(raw) if raw.isdigit() else 1
        filters = {key: (request.query.get(key) or "").strip()[:40] for key in RESULT_FILTERS}
        filters = {key: value for key, value in filters.items() if value}
        key = "results:" + str(page_no) + ":" + urlencode(sorted(filters.items()))
        return await serve(request, key, lambda ctx: render_results(ctx, page_no, filters))

    async def titles(request):
        return await serve(request, "titles", render_titles)

    async def leaderboards(request):
        return await serve(request, "leaderboards", render_leaderboards)

    async def hall(request):
        return await serve(request, "halloffame", render_hall_of_fame)

    async def event_page(request):
        slug = request.match_info.get("name", "")
        return await serve(request, f"event:{slug.lower()}", lambda ctx: render_event(ctx, slug))

    async def live(request):
        return await serve(request, "live", render_live)

    async def sportsbook(request):
        return await serve(request, "sportsbook", render_sportsbook)

    async def fantasy(request):
        return await serve(request, "fantasy", render_fantasy)

    async def compare(request):
        def number(key):
            raw = request.query.get(key, "")
            return int(raw) if raw.isdigit() else None
        a, b = number("a"), number("b")
        return await serve(request, f"compare:{a}:{b}", lambda ctx: render_compare(ctx, a, b))

    async def css(request):
        return web.Response(text=SITE_CSS, content_type="text/css", headers={"Cache-Control": "public, max-age=86400"})

    async def js(request):
        return web.Response(text=SITE_JS, content_type="application/javascript", headers={"Cache-Control": "public, max-age=86400"})

    async def belt_js(request):
        return web.Response(text=BELT_JS, content_type="application/javascript", headers={"Cache-Control": "public, max-age=86400"})

    def picture(data):
        raw = base64.b64decode(data)

        async def handler(request):
            return web.Response(body=raw, content_type="image/webp", headers={"Cache-Control": "public, max-age=604800"})
        return handler

    async def search(request):
        if not bot.is_ready():
            return jres({"groups": []}, 503)
        text = await build(bot, g, "search", render_search)
        return web.Response(text=text or '{"groups":[]}', content_type="application/json", headers={"Cache-Control": "public, max-age=60"})

    async def og(request):
        gd = pick_guild(bot, g) if bot.is_ready() else None
        if gd is None or not rate_ok(f"og:{client_ip(request)}", 120, 60):
            return web.Response(status=503)
        ref = request.match_info["ref"]
        ref = ref[:-4] if ref.endswith(".png") else ref
        try:
            png = await og_picture(g, gd, request.match_info["kind"], ref[:150])
        except Exception as error:
            traceback.print_exc()
            if g.get("note_error"):
                g["note_error"]("Link preview picture", error, alert=False)
            png = None
        if not png:
            return web.Response(status=404)
        return web.Response(body=png, content_type="image/png", headers={"Cache-Control": "public, max-age=3600"})

    async def health(request):
        return web.Response(text="ok")

    async def not_found(request):
        return await serve(request, "404", render_404, 404)

    @web.middleware
    async def security(request, handler):
        try:
            response = await handler(request)
        except web.HTTPException as http_error:
            response = http_error
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if secure_cookie_flag():
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        try:
            if (request.method == "GET" and response.status == 200 and (response.content_type or "") == "text/html"
                    and not request.path.startswith(("/api/", "/assets/", "/media/", "/auth/", "/overlay"))):
                logged_in = SESSION_COOKIE in request.cookies
                asyncio.get_running_loop().run_in_executor(None, record_view, g, request, logged_in)
                if logged_in:
                    asyncio.get_running_loop().run_in_executor(None, record_task_visit, bot, g, request)
        except Exception:
            pass
        if isinstance(response, web.HTTPException):
            raise response
        return response

    try:
        setup_web_tables(g)
    except Exception as error:
        print(f"Website tables: {error}")

    app = web.Application(middlewares=[security], client_max_size=6 * 1024 * 1024)
    add_account_routes(app, bot, g)
    add_action_routes(app, bot, g)
    app.router.add_get("/", home)
    app.router.add_get("/rankings", rankings)
    app.router.add_get("/fighters", fighters)
    app.router.add_get("/fighter/{user_id}", fighter)
    app.router.add_get("/results", results)
    app.router.add_get("/titles", titles)
    app.router.add_get("/leaderboards", leaderboards)
    app.router.add_get("/hall-of-fame", hall)
    app.router.add_get("/event/{name}", event_page)
    app.router.add_get("/live", live)
    app.router.add_get("/sportsbook", sportsbook)
    app.router.add_get("/bets", sportsbook)
    app.router.add_get("/fantasy", fantasy)
    app.router.add_get("/compare", compare)
    app.router.add_get("/assets/site.css", css)
    app.router.add_get("/assets/site.js", js)
    app.router.add_get("/assets/belt.js", belt_js)
    app.router.add_get("/assets/grain.webp", picture(GRAIN_WEBP))
    app.router.add_get("/assets/brush.webp", picture(BRUSH_WEBP))
    app.router.add_get("/api/search", search)
    app.router.add_get("/og/{kind}/{ref}", og)
    app.router.add_get("/health", health)
    add_page_routes(app, bot, g, serve, html_response)
    app.router.add_get("/{tail:.*}", not_found)

    return app


_runner = None


async def start(bot, g):
    """Starts the website. Called once from the bot's setup_hook."""

    global _runner

    if not WEBSITE_ON:
        print("Website is turned off (WEBSITE=off).")
        return

    if web is None:
        print("Website: aiohttp isn't installed, so the website can't start.")
        return

    if _runner is not None:
        return

    port = int(os.getenv("PORT", "8080"))
    _runner = web.AppRunner(make_app(bot, g), access_log=None)
    await _runner.setup()
    await web.TCPSite(_runner, "0.0.0.0", port).start()

    print(f"PFO website running on port {port}.")