import asyncio
import collections
import datetime
import json
import math
import os
import random
import re
import time
import urllib.parse
from typing import Optional

import aiohttp
import discord
from discord import app_commands

intents = discord.Intents.default()
intents.message_content = True  # required to read message content in /count_mrps

client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


# Category definitions (resources and attributes)
NON_RESEARCH_GENERAL = ["Food", "Wood", "Stone", "Mounts", "Magic Points"]
GENERAL = ["Food", "Wood", "Stone", "Mounts", "Research", "Magic Points"]
LUXURY = [
    "Narcotics",
    "Spices",
    "Medicinal Herbs",
    "Dyes",
    "Magical Crystals",
    "Gold",
    "Moonstone",
    "Furs",
    "Quintessence",
    "Cocoa",
    "Star Iron",
    "Tea",
]
NON_RESEARCH_GENERAL_PLUS_IRON = NON_RESEARCH_GENERAL + ["Iron"]
ALL = GENERAL + ["Iron"] + LUXURY

DUEL_ATTRIBUTES = ["Cunning", "Prowess", "Strategy"]
ALL_ATTRIBUTES = ["Rulership", "Cunning", "Charisma", "Prowess", "Magic", "Strategy"]

CATEGORIES = {
    "nrg_iron": NON_RESEARCH_GENERAL_PLUS_IRON,
    "nrg": NON_RESEARCH_GENERAL,
    "general": GENERAL,
    "luxury": LUXURY,
    "all": ALL,
    "attr_duel": DUEL_ATTRIBUTES,
    "attr_all": ALL_ATTRIBUTES,
}


# MRP stat-block counting configuration
# Any text channel whose name starts with this prefix is scanned.
MRP_CHANNEL_PREFIX = "mech-rp-"
STAT_BLOCK_WORDS = ["Rulership", "Cunning", "Charisma", "Prowess", "Magic", "Strategy"]
# Matches session-start markers like "start of rp for session" and
# "START OF SESSION 82" (any trailing number, case-insensitive).
SESSION_START_PATTERN = re.compile(r"start of (?:rp for )?session", re.IGNORECASE)
# Same marker, but capturing the session number (e.g. "START OF SESSION 82").
NUMBERED_SESSION_START_PATTERN = re.compile(
    r"start of (?:rp for )?session\s*#?\s*(\d+)", re.IGNORECASE
)
# /start-next-session only posts in channels active within this many days.
ACTIVE_CHANNEL_DAYS = 30
# ...and only if the previous session marker is at least this many days old.
MIN_DAYS_BETWEEN_SESSIONS = 4
# /start-next-session also posts in every text channel whose name ends with this.
LOG_CHANNEL_SUFFIX = "log"

POA_BASE_URL = "https://pathofages.com"
HELLO_ENDPOINT = f"{POA_BASE_URL}/api/hello"
CHANGE_REQUEST_ENDPOINT = f"{POA_BASE_URL}/api/change-request"
CREATE_REQUEST_ENDPOINT = f"{POA_BASE_URL}/api/create-request"
NATION_LIST_ENDPOINT = f"{POA_BASE_URL}/api/hex-map/nation-list"
POA_TIMEOUT = aiohttp.ClientTimeout(total=15)

# Nation fields players can request changes to, copied from the site's nation
# schema (json-data/schemas/nations.json). Most have a list of allowed
# "choices"; fields with "type": "number" (infamy, prestige) take a number.
NATION_FIELDS_PATH = os.path.join(os.path.dirname(__file__), "nation_change_fields.json")
with open(NATION_FIELDS_PATH, encoding="utf-8") as _fields_file:
    NATION_FIELDS = json.load(_fields_file)

# The nation list (names and overlords) for autocomplete is fetched from the
# site and reused for this long.
NATION_CACHE_SECONDS = 300
_nation_cache = {"nations": [], "fetched_at": 0.0}

# Compliance levels a vassal can be set to (the site's schema also has "None",
# which only applies to nations without an overlord).
COMPLIANCE_LEVELS = ["Rebellious", "Defiant", "Neutral", "Compliant", "Loyal"]

# Longest new value shown in a change-request reply before it's cut short.
DISPLAY_VALUE_LIMIT = 300

# Names of artifacts, characters and regions, from the site's
# /api/names/<data_type> (needs the API key). Cached per data type for
# NATION_CACHE_SECONDS. "supported" is False when the site doesn't have the
# endpoint yet (it was added alongside owner-by-name in /api/change-request).
NAMES_ENDPOINT = f"{POA_BASE_URL}/api/names"
_names_cache = {}  # data_type -> {"names": [...], "fetched_at": float, "supported": bool}

# /trade endpoints on the site (paths under POA_BASE_URL), and how long its
# offer and per-user lists are reused for autocomplete.
TRADE_RESOURCES_PATH = "/api/trade-resources"
MARKET_OFFERS_PATH = "/api/market-offers"
TRADE_USER_PATH = "/api/trade-routes/for-user"
TRADE_ROUTES_PATH = "/api/trade-routes"
MARKET_TRADE_ENDPOINT = f"{POA_BASE_URL}/api/market-trade"
TRADE_PROPOSE_ENDPOINT = f"{POA_BASE_URL}{TRADE_ROUTES_PATH}/propose"
TRADE_LIST_CACHE_SECONDS = 60
_site_cache = {}  # path -> {"status", "data", "fetched_at"}

# Artifact fields /artifact-edit can change, copied from the site's artifact
# schema (json-data/schemas/artifacts.json).
ARTIFACT_RARITIES = ["Mundane", "Good", "Great", "Legendary", "Mythical"]
ARTIFACT_FIELDS = {
    "name": "Name",
    "rarity": "Rarity",
    "equipped": "Equipped",
    "archived": "Archived",
    "effect_description": "Effect Description",
    "owner": "Owner",
}
ARTIFACT_YES_NO_FIELDS = {"equipped", "archived"}
# Owner options besides a character, matching the site's edit form.
ARTIFACT_OWNER_UNKNOWN = "Unknown"
ARTIFACT_OWNER_LOST_PREFIX = "Lost in "

# Character titles by tier, loaded from titles.json (built from the PoA sheet)
TITLES_PATH = os.path.join(os.path.dirname(__file__), "titles.json")
with open(TITLES_PATH, encoding="utf-8") as _titles_file:
    TITLES = json.load(_titles_file)

STAT_BLOCK_PATTERNS = [
    re.compile(rf"\b{re.escape(w)}\b", re.IGNORECASE) for w in STAT_BLOCK_WORDS
]


def is_stat_block(content: str) -> bool:
    return all(p.search(content) for p in STAT_BLOCK_PATTERNS)


def poa_headers() -> dict:
    """Headers for Path of Ages API calls. The site's bot endpoints need the
    shared key (BOT_API_KEY on the site), given to the bot as POA_API_KEY."""
    key = os.environ.get("POA_API_KEY", "")
    return {"X-API-Key": key} if key else {}


async def get_nations() -> list:
    """Nations from the site as [{"name", "overlord"}] sorted by name, cached
    for NATION_CACHE_SECONDS. "overlord" is "" for nations that aren't
    vassals. On a failed fetch the last known list (possibly empty) is
    returned."""
    now = time.monotonic()
    if _nation_cache["nations"] and now - _nation_cache["fetched_at"] < NATION_CACHE_SECONDS:
        return _nation_cache["nations"]
    try:
        # Autocomplete must answer Discord within 3 seconds.
        timeout = aiohttp.ClientTimeout(total=2.5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(NATION_LIST_ENDPOINT) as resp:
                data = await resp.json()
        nations = sorted(
            (
                {"name": n["name"], "overlord": n.get("overlord") or ""}
                for n in data.get("nations", [])
                if n.get("name")
            ),
            key=lambda n: n["name"],
        )
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, KeyError, AttributeError):
        return _nation_cache["nations"]
    _nation_cache["nations"] = nations
    _nation_cache["fetched_at"] = now
    return nations


async def get_nation_names() -> list:
    return [n["name"] for n in await get_nations()]


async def get_names(data_type: str, timeout_seconds: float = 2.5):
    """(names, supported) for artifacts, characters or regions from the
    site's /api/names endpoint, cached for NATION_CACHE_SECONDS.
    `supported` is False when the site answered 404, i.e. it doesn't have
    the endpoint yet, and None when it couldn't be reached at all. On a
    failed fetch the last known list is returned."""
    now = time.monotonic()
    cached = _names_cache.get(data_type)
    if cached and now - cached["fetched_at"] < NATION_CACHE_SECONDS:
        return cached["names"], cached["supported"]
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"{NAMES_ENDPOINT}/{data_type}", headers=poa_headers()
            ) as resp:
                status = resp.status
                data = await resp.json() if status == 200 else {}
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        if cached:
            return cached["names"], cached["supported"]
        return [], None
    if status == 404:
        names, supported = [], False
    elif status == 200:
        names, supported = [n for n in data.get("names", []) if isinstance(n, str)], True
    else:
        if cached:
            return cached["names"], cached["supported"]
        return [], None
    _names_cache[data_type] = {"names": names, "fetched_at": now, "supported": supported}
    return names, supported


async def get_artifact_owner_options() -> list:
    """Everything an artifact's owner can be set to: character names, then
    "Unknown" and "Lost in <region>" (the site's edit form offers the same)."""
    characters, _ = await get_names("characters")
    regions, _ = await get_names("regions")
    return (
        characters
        + [ARTIFACT_OWNER_UNKNOWN]
        + [ARTIFACT_OWNER_LOST_PREFIX + r for r in regions]
    )


async def post_request(interaction: discord.Interaction, endpoint: str, payload: dict):
    """Send a request to one of the site's API endpoints on behalf of whoever
    ran the command. Replies with an error (publicly, apart from a missing
    API key) and returns None if it couldn't be sent; otherwise returns
    (status, data) with the interaction deferred, for the caller to reply."""
    if not poa_headers():
        await interaction.response.send_message(
            "The bot isn't set up with the site's API key (POA_API_KEY), "
            "so it can't submit change requests.",
            ephemeral=True,
        )
        return None

    if not interaction.response.is_done():
        await interaction.response.defer()

    try:
        async with aiohttp.ClientSession(timeout=POA_TIMEOUT) as session:
            async with session.post(endpoint, json=payload, headers=poa_headers()) as resp:
                status = resp.status
                try:
                    data = await resp.json()
                except (aiohttp.ContentTypeError, ValueError):
                    data = {}
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        await interaction.followup.send(f"Couldn't reach the Path of Ages site: {exc}")
        return None
    return status, data


DISCORD_MESSAGE_LIMIT = 2000


def split_message(lines, limit: int = DISCORD_MESSAGE_LIMIT) -> list:
    """Join lines into as few messages as fit Discord's length limit,
    breaking only between lines (a single over-long line is cut)."""
    messages, current = [], ""
    for line in lines:
        line = line if len(line) <= limit else line[: limit - 1] + "…"
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            messages.append(current)
            candidate = line
        current = candidate
    if current or not messages:
        messages.append(current)
    return messages


async def send_lines(interaction: discord.Interaction, lines) -> None:
    """Send lines as one followup, or several if they're over Discord's limit."""
    for message in split_message(lines):
        await interaction.followup.send(message, allowed_mentions=discord.AllowedMentions.none())


def short_display(text: str) -> str:
    """`text` on one line, cut to DISPLAY_VALUE_LIMIT characters, with
    markdown escaped, so long values (e.g. an artifact's effect
    description) can't push a reply past Discord's 2000-character limit."""
    shown = " ".join(str(text).split())
    if len(shown) > DISPLAY_VALUE_LIMIT:
        shown = shown[:DISPLAY_VALUE_LIMIT].rstrip() + "…"
    return discord.utils.escape_markdown(shown)


def request_failed_message(status: int, data: dict, what: str) -> str:
    if status == 401:
        return "The site rejected the bot's API key, so the request wasn't submitted."
    error = data.get("error") or f"unexpected response from the site (status {status})"
    return f"{what} failed: {discord.utils.escape_markdown(error)}"


async def submit_change(
    interaction: discord.Interaction,
    data_type: str,
    item_name: str,
    field: str,
    label: str,
    new_value,
    reason: str,
    display_value: Optional[str] = None,
):
    """File a change request on the site setting `field` of the `data_type`
    item named `item_name` to `new_value`, on behalf of whoever ran the
    command, and reply with the result. `display_value` is how the new
    value is shown in the reply, if not just the value itself."""
    # The requester is always whoever ran the command.
    payload = {
        "user": str(interaction.user.id),
        "data_type": data_type,
        "name": item_name,
        "new_data": {field: new_value},
        "reason": reason,
    }
    result = await post_request(interaction, CHANGE_REQUEST_ENDPOINT, payload)
    if result is None:
        return
    status, data = result

    item_text = discord.utils.escape_markdown(item_name)
    shown = short_display(display_value if display_value is not None else new_value)
    if status == 201 and data.get("change_id"):
        message = "\n".join(
            [
                f"{interaction.user.mention} requested a change to **{item_text}**: "
                f"{label} → **{shown}**",
                f"Reason: {discord.utils.escape_markdown(reason)}",
                f"Pending moderator approval: <{POA_BASE_URL}/changes/item/{data['change_id']}>",
            ]
        )
    else:
        message = request_failed_message(status, data, f"Change request for **{item_text}**")

    await interaction.followup.send(message, allowed_mentions=discord.AllowedMentions.none())


async def submit_create(
    interaction: discord.Interaction,
    data_type: str,
    new_data: dict,
    reason: str,
    summary: str,
):
    """File a request on the site to create a new `data_type` item from
    `new_data`, on behalf of whoever ran the command, and reply with the
    result. `summary` describes the new item in the reply (markdown already
    escaped)."""
    payload = {
        "user": str(interaction.user.id),
        "data_type": data_type,
        "new_data": new_data,
        "reason": reason,
    }
    result = await post_request(interaction, CREATE_REQUEST_ENDPOINT, payload)
    if result is None:
        return
    status, data = result

    name_text = discord.utils.escape_markdown(new_data.get("name", ""))
    if status == 201 and data.get("change_id"):
        message = "\n".join(
            [
                f"{interaction.user.mention} requested a new {summary}",
                f"Reason: {discord.utils.escape_markdown(reason)}",
                f"Pending moderator approval: <{POA_BASE_URL}/changes/item/{data['change_id']}>",
            ]
        )
    else:
        message = request_failed_message(status, data, f"Request to create **{name_text}**")

    await interaction.followup.send(message, allowed_mentions=discord.AllowedMentions.none())


def match_choices(options, current: str, limit: int = 25) -> list:
    """Options containing `current` (case-insensitive), prefix matches first."""
    current = current.lower()
    starts = [o for o in options if o.lower().startswith(current)]
    contains = [o for o in options if current in o.lower() and o not in starts]
    return (starts + contains)[:limit]


def is_number_field(field: str) -> bool:
    return NATION_FIELDS[field].get("type") == "number"


def canonical_choice(field: str, value: str):
    """The allowed value for `field` matching `value` ignoring case, or None."""
    for choice in NATION_FIELDS[field]["choices"]:
        if choice.lower() == value.strip().lower():
            return choice
    return None


def parse_total(value: str):
    """A new total typed by the user, e.g. "45", "1,200" or "2.5", as an int
    when whole, else a float. None for anything else, including signed
    values like "+5" or "-3", which look like changes rather than totals."""
    text = value.strip().replace(",", "")
    if not text or text[0] in "+-":
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def previous_session_by_vote(numbers):
    """Return (winning_number, its_votes, total_votes), or None if no votes.

    The most common number wins; a tie goes to the highest tied number.
    """
    counts = collections.Counter(numbers)
    if not counts:
        return None
    winner, votes = max(counts.items(), key=lambda item: (item[1], item[0]))
    return winner, votes, sum(counts.values())


@client.event
async def on_ready():
    print(f"Logged in as {client.user} (id: {client.user.id})")
    await tree.sync()


# /random's Nation Action category: each action and what it does.
NATION_ACTIONS = {
    "Centralize": (
        "Nation may remove a number of territory hexes equal to their Rulership, "
        "without suffering negative karma."
    ),
    "Draft": (
        "Nation may recruit an amount of civilian units equal to their Rulership, "
        "which may exceed unit cap; losing access to the same number of pops for "
        "the session. These units disappear at the start of the next session."
    ),
    "Educate": (
        "Character gains a random positive title with tier equal to half their "
        "Rulership, rounded up."
    ),
    "Expand": (
        "Nation gains a number of territory hexes equal to half their Rulership, "
        "rounded up, adhering to expansion rules."
    ),
    "Focus": (
        "Nation progress quest gains progress equal to a third of their Rulership, "
        "rounded up."
    ),
    "Gather": (
        "Nation gains a number of chosen non-research general resources equal to "
        "half their Rulership, rounded up. This counts as gathering resources for "
        "the purposes of abilities that increase the amount gathered."
    ),
    "New Tax": "Nation gains an amount of money equal to $20 (Per Era) * their Rulership.",
    "Pacify": (
        "Nation decreases their stability loss chance by an amount equal to 15% "
        "times their Rulership."
    ),
    "Plan": (
        "Nation gains a bonus to a specific mech-rp that session equal to their "
        "Rulership; going away if unused."
    ),
    "Policy Change": (
        "Nation may change one law without the loss of stability; if the law is "
        "scaled, it may be moved a number of tiers equal to half their Rulership, "
        "rounded up."
    ),
    "Reach": (
        "Nation increases their diplomatic range for the session by an amount equal"
        " to their Rulership."
    ),
    "Stabilize": (
        "Nation increases their stability gain chance by an amount equal to 20% "
        "times their Rulership."
    ),
}


@tree.command(name="random", description="Pick a random resource, attribute or nation action")
@app_commands.choices(
    category=[
        app_commands.Choice(
            name="Resources: Non-Research General + Iron", value="nrg_iron"
        ),
        app_commands.Choice(name="Resources: Non-Research General", value="nrg"),
        app_commands.Choice(name="Resources: General", value="general"),
        app_commands.Choice(name="Resources: Luxury", value="luxury"),
        app_commands.Choice(name="Resources: All", value="all"),
        app_commands.Choice(name="Attribute: Duel", value="attr_duel"),
        app_commands.Choice(name="Attribute: All", value="attr_all"),
        app_commands.Choice(name="Nation Action", value="nation_action"),
    ]
)
@app_commands.describe(amount="How many to roll (1-100, default 1)")
async def random_command(
    interaction: discord.Interaction,
    category: app_commands.Choice[str],
    amount: app_commands.Range[int, 1, 100] = 1,
):
    if category.value == "nation_action":
        counts = collections.Counter(random.choices(list(NATION_ACTIONS), k=amount))
        await interaction.response.send_message(
            "\n".join(
                f"**{name}**{f' ×{counts[name]}' if counts[name] > 1 else ''}: {effect}"
                for name, effect in NATION_ACTIONS.items()
                if name in counts
            )
        )
        return

    resources = CATEGORIES[category.value]
    rolls = random.choices(resources, k=amount)
    counts = collections.Counter(rolls)
    parts = [
        f"{count} {name}"
        for name, count in sorted(
            counts.items(), key=lambda item: resources.index(item[0])
        )
    ]
    await interaction.response.send_message("; ".join(parts))


@tree.command(
    name="count_mrps",
    description="Count stat-block messages since the last session start in the mech-rp channels",
)
async def count_mrps(interaction: discord.Interaction):
    await interaction.response.defer()

    if interaction.guild is None:
        await interaction.followup.send("This command can only be used in a server.")
        return

    channels = sorted(
        (
            c
            for c in interaction.guild.text_channels
            if c.name.startswith(MRP_CHANNEL_PREFIX)
        ),
        key=lambda c: c.name,
    )
    if not channels:
        await interaction.followup.send(
            f"No channels found starting with '{MRP_CHANNEL_PREFIX}'."
        )
        return

    lines = ["**Stat-block messages since last session start:**"]
    total = 0

    for channel in channels:
        name = channel.name
        count = 0
        marker_found = False
        try:
            async for message in channel.history(limit=None):
                if SESSION_START_PATTERN.search(message.content):
                    marker_found = True
                    break
                if is_stat_block(message.content):
                    count += 1
        except discord.Forbidden:
            lines.append(f"  {name}: no access")
            continue

        total += count
        if marker_found:
            lines.append(f"  {name}: {count}")
        else:
            lines.append(f"  {name}: {count} (no session marker — whole history)")

    lines.append(f"Total: {total}")
    await send_lines(interaction, lines)


@tree.command(
    name="count_mrp_threads",
    description="Count threads created since the last session start in the mech-rp channels",
)
async def count_mrp_threads(interaction: discord.Interaction):
    await interaction.response.defer()

    if interaction.guild is None:
        await interaction.followup.send("This command can only be used in a server.")
        return

    channels = sorted(
        (
            c
            for c in interaction.guild.text_channels
            if c.name.startswith(MRP_CHANNEL_PREFIX)
        ),
        key=lambda c: c.name,
    )
    if not channels:
        await interaction.followup.send(
            f"No channels found starting with '{MRP_CHANNEL_PREFIX}'."
        )
        return

    lines = ["**Threads since last session start:**"]
    total = 0

    for channel in channels:
        name = channel.name
        try:
            # Timestamp of the most recent session-start message (history is
            # newest-first, so the first match is the most recent one).
            marker_time = None
            async for message in channel.history(limit=None):
                if SESSION_START_PATTERN.search(message.content):
                    marker_time = message.created_at
                    break

            # Collect active + archived threads, de-duplicated by id.
            threads = {t.id: t for t in channel.threads}
            async for thread in channel.archived_threads(limit=None):
                threads[thread.id] = thread

            if marker_time is None:
                count = len(threads)
            else:
                count = sum(
                    1
                    for t in threads.values()
                    if t.created_at is not None and t.created_at > marker_time
                )
        except discord.Forbidden:
            lines.append(f"  {name}: no access")
            continue

        total += count
        if marker_time is not None:
            lines.append(f"  {name}: {count}")
        else:
            lines.append(f"  {name}: {count} (no session marker — all threads)")

    lines.append(f"Total: {total}")
    await send_lines(interaction, lines)


@tree.command(
    name="start-next-session",
    description="Post the next numbered START OF SESSION message in active mech-rp channels and log channels",
)
async def start_next_session(interaction: discord.Interaction):
    await interaction.response.defer()

    if interaction.guild is None:
        await interaction.followup.send("This command can only be used in a server.")
        return

    mrp_channels = sorted(
        (
            c
            for c in interaction.guild.text_channels
            if c.name.startswith(MRP_CHANNEL_PREFIX)
        ),
        key=lambda c: c.name,
    )
    if not mrp_channels:
        await interaction.followup.send(
            f"No channels found starting with '{MRP_CHANNEL_PREFIX}'."
        )
        return

    # Log channels also get the message, but don't vote on the session number
    # and are posted to whether or not they have been active recently.
    log_channels = sorted(
        (
            c
            for c in interaction.guild.text_channels
            if c.name.endswith(LOG_CHANNEL_SUFFIX)
        ),
        key=lambda c: c.name,
    )
    channels = mrp_channels + [c for c in log_channels if c not in mrp_channels]

    now = discord.utils.utcnow()
    cutoff = now - datetime.timedelta(days=ACTIVE_CHANNEL_DAYS)
    recent_session_cutoff = now - datetime.timedelta(days=MIN_DAYS_BETWEEN_SESSIONS)

    # Pass 1: for each channel, note whether it is active and find its most
    # recent numbered session-start marker (newest-first).
    info = {}  # channel -> (active, marker_number, marker_time)
    no_access = []
    for channel in channels:
        try:
            latest = [m async for m in channel.history(limit=1)]
            active = bool(latest) and latest[0].created_at >= cutoff

            if channel in mrp_channels:
                # mech-rp channels vote, so search their whole history.
                history = channel.history(limit=None)
            else:
                # Log channels don't vote; they only need the duplicate check,
                # which looks at the last MIN_DAYS_BETWEEN_SESSIONS days.
                history = channel.history(
                    limit=None, after=recent_session_cutoff, oldest_first=False
                )

            number = None
            marker_time = None
            async for message in history:
                match = NUMBERED_SESSION_START_PATTERN.search(message.content)
                if match:
                    number = int(match.group(1))
                    marker_time = message.created_at
                    break
        except discord.Forbidden:
            no_access.append(channel)
            continue
        info[channel] = (active, number, marker_time)

    # The previous session number is decided by majority vote among every
    # mech-rp channel that has a numbered marker (active or not).
    vote = previous_session_by_vote(
        info[c][1] for c in mrp_channels if c in info and info[c][1] is not None
    )
    if vote is None:
        await interaction.followup.send(
            "No numbered START OF SESSION message found in any "
            f"'{MRP_CHANNEL_PREFIX}' channel, so there's no session number to continue from."
        )
        return

    previous, votes, voters = vote
    next_number = previous + 1
    lines = [
        f"**Start of session {next_number}** "
        f"(previous session {previous}: {votes} of {voters} channels agree)"
    ]

    # Pass 2: post the next session number in each eligible channel.
    for channel in channels:
        name = channel.name
        if channel in no_access:
            lines.append(f"  {name}: no access")
            continue

        active, number, marker_time = info[channel]
        if not active and channel not in log_channels:
            lines.append(f"  {name}: skipped (inactive {ACTIVE_CHANNEL_DAYS}+ days)")
            continue
        if number is not None and number >= next_number:
            lines.append(f"  {name}: skipped (already at session {number})")
            continue
        if marker_time is not None and marker_time > recent_session_cutoff:
            lines.append(
                f"  {name}: skipped (session {number} started within "
                f"{MIN_DAYS_BETWEEN_SESSIONS} days)"
            )
            continue

        try:
            await channel.send(f"START OF SESSION {next_number}")
        except discord.Forbidden:
            lines.append(f"  {name}: no permission to post")
            continue
        lines.append(f"  {name}: posted session {next_number}")

    await send_lines(interaction, lines)


@tree.command(name="hello",description="Call the Path of Ages hello API and return its response")
async def hello(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        async with aiohttp.ClientSession(timeout=POA_TIMEOUT) as session:
            async with session.post(
                HELLO_ENDPOINT, json={"message": "Hello"}, headers=poa_headers()
            ) as resp:
                data = await resp.json()
                if resp.status == 200:
                    await interaction.followup.send(data.get("message", str(data)))
                else:
                    error = data.get("error", f"Request failed with status {resp.status}")
                    await interaction.followup.send(f"Error: {error}")
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        await interaction.followup.send(f"Error contacting the API: {exc}")


async def nation_autocomplete(interaction: discord.Interaction, current: str):
    names = await get_nation_names()
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in match_choices(names, current)]


async def nation_value_autocomplete(interaction: discord.Interaction, current: str):
    # Suggest only the allowed values for the field already picked.
    field = getattr(interaction.namespace, "field", None)
    if field not in NATION_FIELDS or is_number_field(field):
        return []
    choices = match_choices(NATION_FIELDS[field]["choices"], current)
    return [app_commands.Choice(name=c, value=c) for c in choices]


@tree.command(
    name="gov-laws",
    description="Request a change to a nation's laws, stances, infamy or prestige (needs moderator approval)",
)
@app_commands.describe(
    nation="The nation to change",
    field="The law, stance, infamy or prestige to change",
    value="The new value (for infamy or prestige, the new total)",
    reason="Why you're requesting this change",
)
@app_commands.choices(
    field=[
        app_commands.Choice(name=info["label"], value=key)
        for key, info in NATION_FIELDS.items()
    ]
)
@app_commands.autocomplete(nation=nation_autocomplete, value=nation_value_autocomplete)
async def gov_laws(
    interaction: discord.Interaction,
    nation: str,
    field: app_commands.Choice[str],
    value: str,
    reason: app_commands.Range[str, 1, 500],
):
    label = NATION_FIELDS[field.value]["label"]
    if is_number_field(field.value):
        new_value = parse_total(value)
        if new_value is None:
            await interaction.response.send_message(
                f"Enter the new {label} total as a number, like 45. "
                "Changes like +5 or -3 aren't supported.",
                ephemeral=True,
            )
            return
    else:
        new_value = canonical_choice(field.value, value)
        if new_value is None:
            allowed = ", ".join(NATION_FIELDS[field.value]["choices"])
            await interaction.response.send_message(
                f"'{value}' isn't a valid {label}. Choose one of: {allowed}", ephemeral=True
            )
            return

    await submit_change(interaction, "nations", nation, field.value, label, new_value, reason)


async def vassal_autocomplete(interaction: discord.Interaction, current: str):
    # Only nations with an overlord. Typing an overlord's name also finds
    # that overlord's vassals.
    labels = {}
    for n in await get_nations():
        if n["overlord"]:
            labels[f"{n['name']} (vassal of {n['overlord']})"] = n["name"]
    return [
        app_commands.Choice(name=label[:100], value=labels[label][:100])
        for label in match_choices(list(labels), current)
    ]


@tree.command(
    name="vassal-actions",
    description="Request a change to a vassal nation's compliance (a moderator must approve it)",
)
@app_commands.describe(
    vassal="The vassal nation to change",
    compliance="The new compliance level",
    reason="Why you're requesting this change",
)
@app_commands.choices(
    compliance=[app_commands.Choice(name=level, value=level) for level in COMPLIANCE_LEVELS]
)
@app_commands.autocomplete(vassal=vassal_autocomplete)
async def vassal_actions(
    interaction: discord.Interaction,
    vassal: str,
    compliance: app_commands.Choice[str],
    reason: app_commands.Range[str, 1, 500],
):
    # Catch typos and non-vassals before filing anything, using the nation
    # list autocomplete already loaded (fetching it here could miss Discord's
    # 3-second deadline). If there's no list, leave the check to the site.
    nations = _nation_cache["nations"]
    if nations:
        match = next((n for n in nations if n["name"] == vassal), None)
        if match is None:
            await interaction.response.send_message(
                f"No nation named '{vassal}' was found on the site.", ephemeral=True
            )
            return
        if not match["overlord"]:
            await interaction.response.send_message(
                f"'{vassal}' doesn't have an overlord, so it has no compliance to change.",
                ephemeral=True,
            )
            return

    await submit_change(
        interaction, "nations", vassal, "compliance", "Compliance", compliance.value, reason
    )


def parse_yes_no(value: str):
    """True for yes/true/y, False for no/false/n (any case), else None."""
    text = value.strip().lower()
    if text in ("yes", "y", "true"):
        return True
    if text in ("no", "n", "false"):
        return False
    return None


def canonical_option(options, value: str):
    """The option equal to `value` ignoring case and surrounding spaces, or None."""
    wanted = value.strip().lower()
    return next((o for o in options if o.lower() == wanted), None)


class EffectDescriptionModal(discord.ui.Modal):
    """Pop-up with a multi-line box for an artifact's new effect description."""

    def __init__(self, artifact: str, reason: str, initial: str = ""):
        super().__init__(title=f"Effect description: {artifact}"[:45])
        self.artifact = artifact
        self.reason = reason
        self.description = discord.ui.TextInput(
            label="New effect description",
            style=discord.TextStyle.paragraph,
            max_length=4000,
            required=True,
            default=initial[:4000] or None,
        )
        self.add_item(self.description)

    async def on_submit(self, interaction: discord.Interaction):
        await submit_change(
            interaction,
            "artifacts",
            self.artifact,
            "effect_description",
            ARTIFACT_FIELDS["effect_description"],
            self.description.value.strip(),
            self.reason,
        )


async def artifact_autocomplete(interaction: discord.Interaction, current: str):
    names, _ = await get_names("artifacts")
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in match_choices(names, current)]


async def artifact_value_autocomplete(interaction: discord.Interaction, current: str):
    # Suggest values for the field already picked.
    field = getattr(interaction.namespace, "field", None)
    if field == "rarity":
        options = ARTIFACT_RARITIES
    elif field in ARTIFACT_YES_NO_FIELDS:
        options = ["Yes", "No"]
    elif field == "owner":
        options = await get_artifact_owner_options()
    else:
        return []
    return [app_commands.Choice(name=o[:100], value=o[:100]) for o in match_choices(options, current)]


@tree.command(
    name="artifact-edit",
    description="Request a change to an artifact (a moderator must approve it)",
)
@app_commands.describe(
    artifact="The artifact to change",
    field="What to change",
    reason="Why you're requesting this change",
    value="The new value (for Effect Description, leave empty to type it in a pop-up)",
)
@app_commands.choices(
    field=[app_commands.Choice(name=label, value=key) for key, label in ARTIFACT_FIELDS.items()]
)
@app_commands.autocomplete(artifact=artifact_autocomplete, value=artifact_value_autocomplete)
async def artifact_edit(
    interaction: discord.Interaction,
    artifact: str,
    field: app_commands.Choice[str],
    reason: app_commands.Range[str, 1, 500],
    value: Optional[str] = None,
):
    key = field.value
    label = ARTIFACT_FIELDS[key]

    async def tell_user(text: str):
        await interaction.response.send_message(text, ephemeral=True)

    if not poa_headers():
        await tell_user(
            "The bot isn't set up with the site's API key (POA_API_KEY), "
            "so it can't submit change requests."
        )
        return

    # Catch typos using the artifact list autocomplete already loaded (a
    # fresh fetch here could miss Discord's 3-second deadline). Without a
    # list, leave the check to the site.
    cached = _names_cache.get("artifacts")
    if cached and cached["supported"] and cached["names"] and artifact not in cached["names"]:
        await tell_user(f"No artifact named '{artifact}' was found on the site.")
        return

    if key == "effect_description":
        # A pop-up gives room for long, multi-line text. Its own submit
        # files the request.
        await interaction.response.send_modal(EffectDescriptionModal(artifact, reason, value or ""))
        return

    if value is None or not value.strip():
        await tell_user(f"Enter the new {label} in `value`.")
        return

    display = None
    if key == "rarity":
        new_value = canonical_option(ARTIFACT_RARITIES, value)
        if new_value is None:
            await tell_user(f"'{value}' isn't a valid Rarity. Choose one of: {', '.join(ARTIFACT_RARITIES)}")
            return
    elif key in ARTIFACT_YES_NO_FIELDS:
        new_value = parse_yes_no(value)
        if new_value is None:
            await tell_user(f"{label} must be Yes or No.")
            return
        display = "Yes" if new_value else "No"
    elif key == "name":
        new_value = value.strip()
    else:  # owner
        # Owner needs the site to translate a character's name into its id;
        # older versions of the site would store the name itself and break
        # the link. Check for that support (the site added /api/names with
        # it) and for a valid owner, fetching both lists at once to stay
        # inside Discord's 3-second deadline.
        (characters, supported), (regions, _) = await asyncio.gather(
            get_names("characters", 2.0), get_names("regions", 2.0)
        )
        if supported is False:
            await tell_user(
                "Owner changes need an update to the Path of Ages site that isn't live yet, "
                "so nothing was sent."
            )
            return
        if supported is None:
            await tell_user("Couldn't reach the Path of Ages site to check the owner. Try again.")
            return
        options = (
            characters
            + [ARTIFACT_OWNER_UNKNOWN]
            + [ARTIFACT_OWNER_LOST_PREFIX + r for r in regions]
        )
        new_value = canonical_option(options, value)
        if new_value is None:
            await tell_user(
                f"No character named '{value}' was found. Owner can be a character, "
                f"'{ARTIFACT_OWNER_UNKNOWN}', or 'Lost in' followed by a region."
            )
            return

    await submit_change(interaction, "artifacts", artifact, key, label, new_value, reason, display)


class NewArtifactModal(discord.ui.Modal):
    """Pop-up for a new artifact's effect description, which the site
    requires. Submitting it files the creation request."""

    def __init__(self, new_data: dict, reason: str):
        super().__init__(title=f"New artifact: {new_data['name']}"[:45])
        self.new_data = new_data
        self.reason = reason
        self.description = discord.ui.TextInput(
            label="Effect description",
            style=discord.TextStyle.paragraph,
            max_length=4000,
            required=True,
        )
        self.add_item(self.description)

    async def on_submit(self, interaction: discord.Interaction):
        new_data = dict(self.new_data, effect_description=self.description.value.strip())
        parts = [f"artifact **{discord.utils.escape_markdown(new_data['name'])}** ({new_data['rarity']})"]
        if new_data.get("owner"):
            parts.append(f"owner {discord.utils.escape_markdown(new_data['owner'])}")
        if new_data.get("creator"):
            parts.append(f"creator {discord.utils.escape_markdown(new_data['creator'])}")
        summary = ", ".join(parts) + f": {short_display(new_data['effect_description'])}"
        await submit_create(interaction, "artifacts", new_data, self.reason, summary)


async def owner_autocomplete(interaction: discord.Interaction, current: str):
    options = await get_artifact_owner_options()
    return [app_commands.Choice(name=o[:100], value=o[:100]) for o in match_choices(options, current)]


async def character_autocomplete(interaction: discord.Interaction, current: str):
    names, _ = await get_names("characters")
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in match_choices(names, current)]


@tree.command(
    name="artifact-new",
    description="Request a new artifact (a moderator must approve it)",
)
@app_commands.describe(
    name="The new artifact's name (must not already exist)",
    rarity="The new artifact's rarity",
    reason="Why you're requesting this artifact",
    owner="Who owns it: a character, Unknown, or Lost in a region (optional)",
    creator="The character who created it (optional; can't be changed later)",
)
@app_commands.choices(
    rarity=[app_commands.Choice(name=r, value=r) for r in ARTIFACT_RARITIES]
)
@app_commands.autocomplete(owner=owner_autocomplete, creator=character_autocomplete)
async def artifact_new(
    interaction: discord.Interaction,
    name: app_commands.Range[str, 1, 100],
    rarity: app_commands.Choice[str],
    reason: app_commands.Range[str, 1, 500],
    owner: Optional[str] = None,
    creator: Optional[str] = None,
):
    async def tell_user(text: str):
        await interaction.response.send_message(text, ephemeral=True)

    if not poa_headers():
        await tell_user(
            "The bot isn't set up with the site's API key (POA_API_KEY), "
            "so it can't submit change requests."
        )
        return

    name = name.strip()
    if not name:
        await tell_user("The artifact needs a name.")
        return

    # Creating needs the site's /api/create-request, which was added along
    # with /api/names, so the name lists double as the check for it. Fetch
    # them together to stay inside Discord's 3-second deadline.
    (artifacts, supported), (characters, _), (regions, _) = await asyncio.gather(
        get_names("artifacts", 2.0), get_names("characters", 2.0), get_names("regions", 2.0)
    )
    if supported is False:
        await tell_user(
            "Creating artifacts needs an update to the Path of Ages site that isn't live yet, "
            "so nothing was sent."
        )
        return
    if supported is None:
        await tell_user("Couldn't reach the Path of Ages site. Try again.")
        return
    if name in artifacts:
        await tell_user(f"An artifact named '{name}' already exists. Choose a different name.")
        return

    new_data = {"name": name, "rarity": rarity.value}
    if owner:
        owner_options = (
            characters
            + [ARTIFACT_OWNER_UNKNOWN]
            + [ARTIFACT_OWNER_LOST_PREFIX + r for r in regions]
        )
        owner_value = canonical_option(owner_options, owner)
        if owner_value is None:
            await tell_user(
                f"No character named '{owner}' was found. Owner can be a character, "
                f"'{ARTIFACT_OWNER_UNKNOWN}', or 'Lost in' followed by a region."
            )
            return
        new_data["owner"] = owner_value
    if creator:
        creator_value = canonical_option(characters, creator)
        if creator_value is None:
            await tell_user(f"No character named '{creator}' was found.")
            return
        new_data["creator"] = creator_value

    # The effect description is required and often long, so it's typed in a
    # pop-up; submitting the pop-up files the request.
    await interaction.response.send_modal(NewArtifactModal(new_data, reason))


# ---------------------------------------------------------------------------
# /trade: market offers (simple) and trade routes (complex, accept, reject)
# ---------------------------------------------------------------------------

def trade_resource_options(resources: list) -> list:
    return [r["name"] for r in resources]


async def get_trade_resources(timeout_seconds: float = 2.5):
    """([{"key", "name"}], supported) of what trade routes can carry."""
    status, data = await site_get(TRADE_RESOURCES_PATH, TRADE_LIST_CACHE_SECONDS * 10, timeout_seconds)
    return _site_list(status, data, "resources")


async def get_market_offers(timeout_seconds: float = 2.5):
    """([offer], supported) of open market offers."""
    status, data = await site_get(MARKET_OFFERS_PATH, TRADE_LIST_CACHE_SECONDS, timeout_seconds)
    return _site_list(status, data, "offers")


async def get_trade_user(user_id: int, timeout_seconds: float = 2.5):
    """({"nations": [...], "pending": [...]} or None, supported) for a
    Discord user: the nations they rule and routes awaiting their answer.
    None when the site has no player for them."""
    status, data = await site_get(f"{TRADE_USER_PATH}/{user_id}", TRADE_LIST_CACHE_SECONDS, timeout_seconds)
    if status == 200:
        return data, True
    if status == 404 and data.get("error"):
        return None, True  # the site has no account for this user
    return None, (False if status == 404 else None)


def forget_trade_user(user_id: int):
    _site_cache.pop(f"{TRADE_USER_PATH}/{user_id}", None)
    _site_cache.pop(MARKET_OFFERS_PATH, None)


def _site_list(status, data, key):
    if status == 200:
        return [x for x in data.get(key, []) if isinstance(x, dict)], True
    return [], (False if status == 404 else None)


async def site_get(path: str, cache_seconds: float, timeout_seconds: float = 2.5):
    """(status, data) of GET POA_BASE_URL + path with the API key, cached
    for cache_seconds. status is None when the site couldn't be reached
    (the last good answer is used instead, if any). A 404 without a JSON
    error means the site doesn't have the endpoint yet."""
    now = time.monotonic()
    cached = _site_cache.get(path)
    if cached and now - cached["fetched_at"] < cache_seconds:
        return cached["status"], cached["data"]
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{POA_BASE_URL}{path}", headers=poa_headers()) as resp:
                status = resp.status
                try:
                    data = await resp.json()
                except (aiohttp.ContentTypeError, ValueError):
                    data = {}
    except (aiohttp.ClientError, asyncio.TimeoutError):
        if cached:
            return cached["status"], cached["data"]
        return None, {}
    if not isinstance(data, dict):
        data = {}
    if status in (200, 404):
        _site_cache[path] = {"status": status, "data": data, "fetched_at": now}
    return status, data


def site_not_updated(status, data) -> bool:
    """True for a 404 from Flask itself (no JSON error), i.e. the site
    doesn't have the endpoint yet."""
    return status == 404 and not data.get("error")


TRADE_NEEDS_SITE_UPDATE = (
    "Trading from Discord needs an update to the Path of Ages site that isn't live yet, "
    "so nothing was sent."
)
SITE_UNREACHABLE = "Couldn't reach the Path of Ages site. Try again."
NO_SITE_ACCOUNT = (
    "You don't have a Path of Ages account yet. Log in to the site with Discord first."
)


def resource_list_text(entries: list, names: dict) -> str:
    if not entries:
        return "nothing"
    return ", ".join(
        f"{names.get(e.get('resource'), e.get('resource'))} {e.get('quantity')}" for e in entries
    )


def resource_key(name: str, resources: list):
    """The key of the tradeable resource named `name` (by display name or
    key, ignoring case), or None."""
    wanted = " ".join(name.split()).lower()
    for r in resources:
        if wanted in (r["name"].lower(), r["key"].lower(), r["key"].lower().replace("_", " ")):
            return r["key"]
    return None


def resource_side(resource: Optional[str], amount: Optional[int], label: str, resources: list):
    """One side of a trade route from its resource and amount options:
    ([{"resource": key, "quantity": amount}] or [], error)."""
    resource = (resource or "").strip()
    if not resource and amount is None:
        return [], None
    if not resource:
        return None, f"Pick the resource for {label}_amount in {label}."
    if amount is None:
        return None, f"Say how much {resource} in {label}_amount."
    key = resource_key(resource, resources)
    if key is None:
        return None, f"'{resource}' isn't a resource that can be traded."
    return [{"resource": key, "quantity": amount}], None


async def trade_resource_autocomplete(interaction: discord.Interaction, current: str):
    resources, _ = await get_trade_resources()
    return [
        app_commands.Choice(name=n[:100], value=n[:100])
        for n in match_choices(trade_resource_options(resources), current)
    ]


TRADE_TYPE_VERBS = {"Sell": "sells", "Buy": "buys", "Need to Buy": "needs to buy"}


def offer_label(offer: dict) -> str:
    verb = TRADE_TYPE_VERBS.get(offer.get("trade_type"), str(offer.get("trade_type", "")).lower())
    return (
        f"{offer.get('nation')} {verb} {offer.get('resource_name')} at "
        f"{offer.get('price')} each ({offer.get('quantity')} left)"
    )


def offer_value(offer: dict) -> str:
    return json.dumps(
        [offer.get("nation"), offer.get("resource"), offer.get("trade_type"), offer.get("price")],
        separators=(",", ":"),
    )


async def market_offer_autocomplete(interaction: discord.Interaction, current: str):
    offers, _ = await get_market_offers()
    labels = {offer_label(o): o for o in offers}
    choices = []
    for label in match_choices(list(labels), current):
        value = offer_value(labels[label])
        if len(value) <= 100:
            choices.append(app_commands.Choice(name=label[:100], value=value))
    return choices


def route_label(route: dict, names: dict) -> str:
    turns = f"{route['duration_ticks']} turns" if route.get("duration_ticks") else "until cancelled"
    merchant = MERCHANT_LABEL if route.get("proposer_type") == "merchant" else ""
    return (
        f"From {route.get('proposer')}{merchant}: they send {resource_list_text(route.get('proposer_sends'), names)}; "
        f"{route.get('partner')} sends {resource_list_text(route.get('partner_sends'), names)} ({turns})"
    )


def resolve_party(text: str, nations: list, merchants: list):
    """(name, "nation" | "merchant") for a trade party typed or picked as
    "Name" or "Name (merchant company)", or None. A bare name that is both
    a nation and a company means the nation, as on the site."""
    text = text.strip()
    if text.lower().endswith(MERCHANT_LABEL.strip().lower()):
        bare = text[: -len(MERCHANT_LABEL.strip())].strip()
        merchant = canonical_option(merchants, bare)
        if merchant is not None:
            return merchant, "merchant"
        text = bare
    nation = canonical_option(nations, text)
    if nation is not None:
        return nation, "nation"
    merchant = canonical_option(merchants, text)
    if merchant is not None:
        return merchant, "merchant"
    return None


def party_options(nations: list, merchants: list) -> list:
    """Autocomplete options for trade parties. A company's keeps its label,
    so resolve_party can tell it apart from a nation with the same name."""
    return nations + [m + MERCHANT_LABEL for m in merchants]


def party_text(name: str, party_type: str) -> str:
    text = discord.utils.escape_markdown(name)
    return f"**{text}**{MERCHANT_LABEL}" if party_type == "merchant" else f"**{text}**"


async def ruled_nation_autocomplete(interaction: discord.Interaction, current: str):
    """The nations the user rules and the merchant companies they run."""
    user, _ = await get_trade_user(interaction.user.id)
    options = party_options((user or {}).get("nations", []), (user or {}).get("merchants", []))
    return [
        app_commands.Choice(name=o[:100], value=o[:100])
        for o in match_choices(options, current)
        if len(o) <= 100
    ]


MERCHANT_LABEL = " (merchant company)"


async def partner_nation_autocomplete(interaction: discord.Interaction, current: str):
    """Nations and merchant companies, which can both be trade partners."""
    nations, (merchants, _) = await asyncio.gather(get_nation_names(), get_names("merchants"))
    options = party_options(nations, merchants)
    return [
        app_commands.Choice(name=o[:100], value=o[:100])
        for o in match_choices(options, current)
        if len(o) <= 100
    ]


async def pending_route_autocomplete(interaction: discord.Interaction, current: str):
    (user, _), (resources, _) = await asyncio.gather(
        get_trade_user(interaction.user.id), get_trade_resources()
    )
    names = {r["key"]: r["name"] for r in resources}
    routes = {route_label(r, names): r for r in (user or {}).get("pending", [])}
    return [
        app_commands.Choice(name=label[:100], value=routes[label]["id"])
        for label in match_choices(list(routes), current)
    ]


# /trade simple's slot tracking: trade-log holds each nation's slot history
# for the session, as "Export Slots: X -> Y" / "Import Slots: A -> B" lines.
TRADE_LOG_CHANNEL = "trade-log"
# Messages read back through trade-log looking for the session start.
TRADE_LOG_SCAN_LIMIT = 2000
SLOT_LINE_PATTERNS = {
    kind: re.compile(rf"{kind}\s+slots\s*:\s*\**\s*(-?\d+)\s*(?:->|→|=>)\s*(-?\d+)", re.IGNORECASE)
    for kind in ("export", "import")
}
# In the bot's own trade-log posts, the nation whose slots the lines are for.
SLOTS_NATION_LINE = "Slots used by:"
SLOTS_NATION_PATTERN = re.compile(r"^Slots used by:\s*\**(.+?)\**\s*$", re.IGNORECASE | re.MULTILINE)


def trade_log_channel(guild):
    if guild is None:
        return None
    return next(
        (c for c in guild.text_channels if c.name.lower() == TRADE_LOG_CHANNEL), None
    )


def unescape_markdown(text: str) -> str:
    return re.sub(r"\\([\\*_~`|>])", r"\1", text)


def message_slot_nations(message, bot_user) -> Optional[str]:
    """For the bot's own posts, the nation named on their "Slots used by:"
    line (they also name the other side of the trade); None otherwise."""
    if bot_user is None or message.author.id != bot_user.id:
        return None
    match = SLOTS_NATION_PATTERN.search(message.content)
    return unescape_markdown(match.group(1)).strip() if match else ""


def mentions_nation(text: str, nation: str) -> bool:
    return re.search(
        rf"(?<![\w]){re.escape(nation)}(?![\w])", unescape_markdown(text), re.IGNORECASE
    ) is not None


async def slots_from_trade_log(channel, nation: str, kinds, bot_user) -> dict:
    """{kind: remaining} from the newest trade-log messages since the last
    START OF SESSION that give `nation`'s remaining export/import slots
    ("Export Slots: X -> Y" means Y remain). A kind not found is left out."""
    found = {}
    async for message in channel.history(limit=TRADE_LOG_SCAN_LIMIT):
        content = message.content or ""
        if SESSION_START_PATTERN.search(content) and not any(
            p.search(content) for p in SLOT_LINE_PATTERNS.values()
        ):
            break
        own = message_slot_nations(message, bot_user)
        if own is not None:
            about_nation = own.lower() == nation.lower()
        else:
            about_nation = mentions_nation(content, nation)
        if not about_nation:
            continue
        for kind in kinds:
            if kind in found:
                continue
            match = SLOT_LINE_PATTERNS[kind].search(content)
            if match:
                found[kind] = int(match.group(2))
        if all(kind in found for kind in kinds):
            break
    return found


async def ruled_nation_only_autocomplete(interaction: discord.Interaction, current: str):
    """The nations the user rules."""
    user, _ = await get_trade_user(interaction.user.id)
    nations = (user or {}).get("nations", [])
    return [
        app_commands.Choice(name=n[:100], value=n[:100])
        for n in match_choices(nations, current)
        if len(n) <= 100
    ]


trade_group = app_commands.Group(name="trade", description="Trade with other nations")


@trade_group.command(
    name="simple",
    description="Fill a nation's market offer (a moderator must approve it)",
)
@app_commands.describe(
    offer="The market offer to fill",
    quantity="How many to buy or sell",
    reason="Why you're making this trade",
    nation="Your nation making the trade (for slots; not needed if you rule just one)",
    export_slots_used="Export slots this trade uses (adds your remaining slots to the reason)",
    import_slots_used="Import slots this trade uses (adds your remaining slots to the reason)",
)
@app_commands.autocomplete(offer=market_offer_autocomplete, nation=ruled_nation_only_autocomplete)
async def trade_simple(
    interaction: discord.Interaction,
    offer: str,
    quantity: app_commands.Range[int, 1, 100000],
    reason: app_commands.Range[str, 1, 500],
    nation: Optional[str] = None,
    export_slots_used: Optional[app_commands.Range[int, 1, 100]] = None,
    import_slots_used: Optional[app_commands.Range[int, 1, 100]] = None,
):
    async def tell_user(text: str):
        await interaction.response.send_message(text, ephemeral=True)

    if not poa_headers():
        await tell_user(
            "The bot isn't set up with the site's API key (POA_API_KEY), "
            "so it can't submit change requests."
        )
        return
    my_nation_input = nation
    try:
        nation, resource, trade_type, price = json.loads(offer)
        assert isinstance(nation, str) and isinstance(resource, str)
        assert isinstance(trade_type, str) and isinstance(price, int)
    except (ValueError, TypeError, AssertionError):
        await tell_user("Pick an offer from the list.")
        return

    offers, supported = await get_market_offers(2.0)
    if supported is False:
        await tell_user(TRADE_NEEDS_SITE_UPDATE)
        return
    listed = next(
        (o for o in offers if offer_value(o) == offer), None
    )
    resource_name = (listed or {}).get("resource_name", resource)

    # Slots: the user's own nation's remaining export/import slots, from
    # trade-log since the session started, else from the site.
    used = {k: v for k, v in (("export", export_slots_used), ("import", import_slots_used)) if v}
    my_nation = None
    slot_lines = []
    if used:
        user, user_supported = await get_trade_user(interaction.user.id, 2.0)
        if user_supported is None:
            await tell_user(SITE_UNREACHABLE)
            return
        if user is None:
            await tell_user(NO_SITE_ACCOUNT)
            return
        ruled = user.get("nations", [])
        if my_nation_input:
            my_nation = canonical_option(ruled, my_nation_input)
            if my_nation is None:
                await tell_user(
                    f"You don't rule a nation named '{my_nation_input.strip()}'"
                    + (f". Your nations: {', '.join(ruled)}." if ruled else ".")
                )
                return
        elif len(ruled) == 1:
            my_nation = ruled[0]
        elif ruled:
            await tell_user(f"Pick which of your nations is trading, in nation: {', '.join(ruled)}.")
            return
        else:
            await tell_user("You don't rule a nation, so there are no slots to count.")
            return

        await interaction.response.defer()
        log_channel = trade_log_channel(interaction.guild)
        remaining = {}
        if log_channel is not None:
            try:
                remaining = await slots_from_trade_log(log_channel, my_nation, list(used), client.user)
            except discord.Forbidden:
                remaining = {}
        site_slots = (user.get("slots") or {}).get(my_nation) or {}
        for kind in used:
            if kind not in remaining and isinstance(site_slots.get(kind), int):
                remaining[kind] = site_slots[kind]
        missing = [kind for kind in used if kind not in remaining]
        if missing:
            why = (
                "the Path of Ages site doesn't share remaining slots with the bot yet"
                if "slots" not in user else "the site has no value for them yet"
            )
            await interaction.followup.send(
                f"Couldn't find **{discord.utils.escape_markdown(my_nation)}**'s remaining "
                f"{' and '.join(missing)} slots: there's no earlier message for it in "
                f"#{TRADE_LOG_CHANNEL} this session, and {why}. Nothing was submitted.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        short = [k for k in used if used[k] > remaining[k]]
        if short:
            await interaction.followup.send(
                f"**{discord.utils.escape_markdown(my_nation)}** doesn't have enough slots left: "
                + ", ".join(f"{remaining[k]} {k} left, {used[k]} needed" for k in short)
                + ". Nothing was submitted.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        slot_lines = [
            f"{kind.title()} Slots: {remaining[kind]} -> {remaining[kind] - used[kind]}"
            for kind in ("export", "import") if kind in used
        ]

    full_reason = "\n".join([reason] + slot_lines)
    payload = {
        "user": str(interaction.user.id),
        "nation": nation,
        "resource": resource,
        "trade_type": trade_type,
        "price": price,
        "quantity": quantity,
        "reason": full_reason,
    }
    result = await post_request(interaction, MARKET_TRADE_ENDPOINT, payload)
    if result is None:
        return
    status, data = result
    forget_trade_user(interaction.user.id)

    nation_text = discord.utils.escape_markdown(nation)
    if status == 201 and data.get("change_id"):
        filled = data.get("quantity", quantity)
        # The offer is the nation's: a nation that sells is who the player buys from.
        if "Sell" in trade_type:
            action = f"buy **{filled} {resource_name}** from **{nation_text}**"
        else:
            action = f"sell **{filled} {resource_name}** to **{nation_text}**"
        lines = [
            f"{interaction.user.mention} requested to {action} at {price} each "
            f"({filled * price} in total)"
        ]
        if filled < quantity:
            lines.append(f"(The offer only had {filled} left.)")
        lines.append(f"Reason: {discord.utils.escape_markdown(reason)}")
        if slot_lines:
            lines.append(f"{SLOTS_NATION_LINE} **{discord.utils.escape_markdown(my_nation)}**")
            lines += slot_lines
        lines.append(f"Pending moderator approval: <{POA_BASE_URL}/changes/item/{data['change_id']}>")
        message = "\n".join(lines)
        await interaction.followup.send(message, allowed_mentions=discord.AllowedMentions.none())
        # Keep trade-log's slot history complete.
        log_channel = trade_log_channel(interaction.guild) if slot_lines else None
        if log_channel is not None and log_channel.id != interaction.channel_id:
            try:
                await log_channel.send(message, allowed_mentions=discord.AllowedMentions.none())
            except discord.Forbidden:
                await interaction.followup.send(
                    f"(Couldn't post this in #{TRADE_LOG_CHANNEL}: the bot has no permission there.)",
                    ephemeral=True,
                )
        return
    elif site_not_updated(status, data):
        message = TRADE_NEEDS_SITE_UPDATE
    else:
        message = request_failed_message(status, data, f"Trade with **{nation_text}**")
    await interaction.followup.send(message, allowed_mentions=discord.AllowedMentions.none())


@trade_group.command(
    name="complex",
    description="Propose a trade route from your nation or merchant company",
)
@app_commands.describe(
    proposer="Your nation or merchant company",
    partner="The nation or merchant company to trade with",
    give="The resource you send each turn",
    give_amount="How much of it you send each turn",
    get="The resource the partner sends each turn",
    get_amount="How much of it the partner sends each turn",
    turns="How many turns the route lasts (leave empty for until cancelled)",
    note="A note for the partner",
)
@app_commands.autocomplete(
    proposer=ruled_nation_autocomplete,
    partner=partner_nation_autocomplete,
    give=trade_resource_autocomplete,
    get=trade_resource_autocomplete,
)
async def trade_complex(
    interaction: discord.Interaction,
    proposer: str,
    partner: str,
    give: Optional[str] = None,
    give_amount: Optional[app_commands.Range[int, 1, 1000000]] = None,
    get: Optional[str] = None,
    get_amount: Optional[app_commands.Range[int, 1, 1000000]] = None,
    turns: Optional[app_commands.Range[int, 1, 1000]] = None,
    note: Optional[app_commands.Range[str, 1, 300]] = None,
):
    async def tell_user(text: str):
        await interaction.response.send_message(text, ephemeral=True)

    if not poa_headers():
        await tell_user(
            "The bot isn't set up with the site's API key (POA_API_KEY), "
            "so it can't submit change requests."
        )
        return

    (user, user_supported), (resources, resources_supported) = await asyncio.gather(
        get_trade_user(interaction.user.id, 2.0), get_trade_resources(2.0)
    )
    if user_supported is False or resources_supported is False:
        await tell_user(TRADE_NEEDS_SITE_UPDATE)
        return
    if user_supported is None or resources_supported is None:
        await tell_user(SITE_UNREACHABLE)
        return
    if user is None:
        await tell_user(NO_SITE_ACCOUNT)
        return
    ruled = user.get("nations", [])
    run = user.get("merchants", [])
    resolved = resolve_party(proposer, ruled, run)
    if resolved is None and "merchants" not in user:
        await tell_user(
            f"You don't rule a nation named '{proposer.strip()}'. Proposing as a merchant company "
            "needs an update to the Path of Ages site that isn't live yet."
        )
        return
    if resolved is None:
        yours = ruled + [m + MERCHANT_LABEL for m in run]
        if yours:
            await tell_user(
                "You can only propose trade routes for a nation you rule or a merchant company "
                f"you run: {', '.join(yours)}."
            )
        else:
            await tell_user(
                "You can only propose trade routes for a nation you rule or a merchant company "
                "you run, and you don't have any."
            )
        return
    proposer_name, proposer_type = resolved
    # The partner can be a nation or a merchant company.
    nations, (merchants, merchants_supported) = await asyncio.gather(
        get_nation_names(), get_names("merchants", 2.0)
    )
    resolved = resolve_party(partner, nations, merchants)
    if resolved is None and merchants_supported is False:
        await tell_user(
            f"No nation named '{partner.strip()}' was found. Trading with merchant companies "
            "needs an update to the Path of Ages site that isn't live yet."
        )
        return
    # Unknown names go to the site as nations, so it can say they don't exist.
    partner_name, partner_type = resolved or (partner.strip(), "nation")

    sends, error = resource_side(give, give_amount, "give", resources)
    if error is None:
        receives, error = resource_side(get, get_amount, "get", resources)
    if error:
        await tell_user(error)
        return
    if not sends and not receives:
        await tell_user("Say what each side sends: give and give_amount, get and get_amount, or both.")
        return

    payload = {
        "user": str(interaction.user.id),
        "proposer": proposer_name,
        "proposer_type": proposer_type,
        "partner": partner_name,
        "partner_type": partner_type,
        "proposer_sends": sends,
        "partner_sends": receives,
        "duration_ticks": turns or 0,
        "note": note or "",
    }
    result = await post_request(interaction, TRADE_PROPOSE_ENDPOINT, payload)
    if result is None:
        return
    status, data = result
    forget_trade_user(interaction.user.id)

    names = {r["key"]: r["name"] for r in resources}
    a = discord.utils.escape_markdown(proposer_name)
    b = discord.utils.escape_markdown(partner_name)
    if status == 201 and (data.get("route_id") or data.get("change_id")):
        lines = [
            f"{interaction.user.mention} proposed a trade route between "
            f"{party_text(proposer_name, proposer_type)} and {party_text(partner_name, partner_type)}"
            f" ({f'{turns} turns' if turns else 'until cancelled'}):",
            f"{a} sends: {discord.utils.escape_markdown(resource_list_text(sends, names))}",
            f"{b} sends: {discord.utils.escape_markdown(resource_list_text(receives, names))}",
        ]
        if note:
            lines.append(f"Note: {discord.utils.escape_markdown(note)}")
        if data.get("change_id"):
            lines.append(
                f"An AI nation is involved, so it needs moderator approval: "
                f"<{POA_BASE_URL}/changes/item/{data['change_id']}>"
            )
        else:
            lines.append(f"Waiting for {b} to accept, on the site or with /trade accept.")
        message = "\n".join(lines)
    elif site_not_updated(status, data):
        message = TRADE_NEEDS_SITE_UPDATE
    else:
        message = request_failed_message(status, data, "Trade route proposal")
    await interaction.followup.send(message, allowed_mentions=discord.AllowedMentions.none())


async def answer_trade_route(interaction: discord.Interaction, route: str, action: str):
    """Accept or reject (action) a pending route as the user, and reply."""
    if not poa_headers():
        await interaction.response.send_message(
            "The bot isn't set up with the site's API key (POA_API_KEY), "
            "so it can't submit change requests.",
            ephemeral=True,
        )
        return
    route_id = route.strip()
    if not re.fullmatch(r"[0-9a-fA-F]{24}", route_id):
        await interaction.response.send_message("Pick a trade route from the list.", ephemeral=True)
        return

    user, _ = await get_trade_user(interaction.user.id, 1.5)
    details = next((r for r in (user or {}).get("pending", []) if r.get("id") == route_id), None)

    result = await post_request(
        interaction, f"{POA_BASE_URL}{TRADE_ROUTES_PATH}/{route_id}/{action}",
        {"user": str(interaction.user.id)},
    )
    if result is None:
        return
    status, data = result
    forget_trade_user(interaction.user.id)

    if 200 <= status < 300 and data.get("ok"):
        verb = "accepted" if action == "accept" else "rejected"
        if details:
            resources, _ = await get_trade_resources(1.5)
            names = {r["key"]: r["name"] for r in resources}
            a = discord.utils.escape_markdown(details.get("proposer", ""))
            b = discord.utils.escape_markdown(details.get("partner", ""))
            message = "\n".join([
                f"{interaction.user.mention} {verb} the trade route from **{a}** to **{b}**:",
                f"{a} sends: {discord.utils.escape_markdown(resource_list_text(details.get('proposer_sends'), names))}",
                f"{b} sends: {discord.utils.escape_markdown(resource_list_text(details.get('partner_sends'), names))}",
            ])
        else:
            message = f"{interaction.user.mention}: {discord.utils.escape_markdown(data.get('message', verb))}"
    elif site_not_updated(status, data):
        message = TRADE_NEEDS_SITE_UPDATE
    else:
        message = request_failed_message(status, data, f"Trade route {action}")
    await interaction.followup.send(message, allowed_mentions=discord.AllowedMentions.none())


@trade_group.command(name="accept", description="Accept a trade route proposed to your nation")
@app_commands.describe(route="The trade route to accept")
@app_commands.autocomplete(route=pending_route_autocomplete)
async def trade_accept(interaction: discord.Interaction, route: str):
    await answer_trade_route(interaction, route, "accept")


@trade_group.command(name="reject", description="Reject a trade route proposed to your nation")
@app_commands.describe(route="The trade route to reject")
@app_commands.autocomplete(route=pending_route_autocomplete)
async def trade_reject(interaction: discord.Interaction, route: str):
    await answer_trade_route(interaction, route, "reject")


tree.add_command(trade_group)


# /research: assign research points to a tech, like the "Investing" boxes in
# the tech tree on a nation's own page.
RESEARCH_USER_PATH = "/api/research/for-user"
RESEARCH_ENDPOINT = f"{POA_BASE_URL}/api/research"
RESEARCH_CACHE_SECONDS = 30
RESEARCH_NEEDS_SITE_UPDATE = (
    "Assigning research from Discord needs an update to the Path of Ages site "
    "that isn't live yet, so nothing was sent."
)


async def get_research_user(user_id: int, timeout_seconds: float = 2.5):
    """({"<nation>": {"research": {...}, "techs": [...]}} or None, supported)
    for the nations a Discord user rules. None when the site has no player
    for them; supported is False when the site lacks the endpoint, None
    when it couldn't be reached."""
    status, data = await site_get(f"{RESEARCH_USER_PATH}/{user_id}", RESEARCH_CACHE_SECONDS, timeout_seconds)
    if status == 200:
        nations = data.get("nations")
        return (nations if isinstance(nations, dict) else {}), True
    if status == 404 and data.get("error"):
        return None, True
    return None, (False if status == 404 else None)


def forget_research_user(user_id: int):
    _site_cache.pop(f"{RESEARCH_USER_PATH}/{user_id}", None)


def research_free(research: dict) -> int:
    """Research points not yet assigned this session."""
    budget = (research.get("production") or 0) - (research.get("other_consumption") or 0)
    return budget - (research.get("assigned") or 0)


def tech_label(tech: dict) -> str:
    text = f"{tech.get('name', tech.get('key'))} ({tech.get('type') or 'tech'}): {tech.get('invested', 0)}/{tech.get('cost', 0)}"
    if tech.get("investing"):
        text += f", +{tech['investing']} this session"
    return text


def pick_research_nation(nations: dict, typed: Optional[str]):
    """(nation name or None, error message or None)."""
    names = sorted(nations)
    if typed:
        match = canonical_option(names, typed)
        if match:
            return match, None
        if not names:
            return None, "You don't rule a nation, so there's no research to assign."
        return None, f"You don't rule a nation named '{typed.strip()}'. Your nations: {', '.join(names)}."
    if len(names) == 1:
        return names[0], None
    if not names:
        return None, "You don't rule a nation, so there's no research to assign."
    return None, f"Pick which of your nations is researching, in nation: {', '.join(names)}."


async def research_nation_autocomplete(interaction: discord.Interaction, current: str):
    nations, _ = await get_research_user(interaction.user.id)
    return [
        app_commands.Choice(name=n[:100], value=n[:100])
        for n in match_choices(sorted(nations or {}), current)
        if len(n) <= 100
    ]


async def research_tech_autocomplete(interaction: discord.Interaction, current: str):
    nations, _ = await get_research_user(interaction.user.id)
    nation, _ = pick_research_nation(nations or {}, getattr(interaction.namespace, "nation", None))
    if not nation:
        return []
    techs = {tech_label(t)[:100]: t["key"] for t in nations[nation].get("techs", []) if t.get("key")}
    return [
        app_commands.Choice(name=label, value=techs[label][:100])
        for label in match_choices(list(techs), current)
    ]


@tree.command(
    name="research",
    description="Assign research points to a tech for your nation (a moderator must approve it)",
)
@app_commands.describe(
    tech="The tech to research (prerequisites met, not researched yet)",
    points="Research points to invest in it this session (replaces the current amount; 0 clears it)",
    reason="Why you're researching this",
    nation="Your nation (not needed if you rule just one)",
)
@app_commands.autocomplete(tech=research_tech_autocomplete, nation=research_nation_autocomplete)
async def research(
    interaction: discord.Interaction,
    tech: str,
    points: app_commands.Range[int, 0, 1000],
    reason: app_commands.Range[str, 1, 500],
    nation: Optional[str] = None,
):
    async def tell_user(text: str):
        await interaction.response.send_message(text, ephemeral=True)

    if not poa_headers():
        await tell_user(
            "The bot isn't set up with the site's API key (POA_API_KEY), "
            "so it can't submit change requests."
        )
        return

    nations, supported = await get_research_user(interaction.user.id, 2.0)
    if supported is False:
        await tell_user(RESEARCH_NEEDS_SITE_UPDATE)
        return
    if supported is None:
        await tell_user(SITE_UNREACHABLE)
        return
    if nations is None:
        await tell_user(NO_SITE_ACCOUNT)
        return
    nation_name, error = pick_research_nation(nations, nation)
    if error:
        await tell_user(error)
        return

    techs = nations[nation_name].get("techs", [])
    wanted = tech.strip().lower()
    chosen = next(
        (t for t in techs if wanted in (str(t.get("key", "")).lower(), str(t.get("name", "")).lower())),
        None,
    )
    if chosen is None:
        await tell_user(
            f"**{discord.utils.escape_markdown(nation_name)}** can't research '{tech.strip()}' now: "
            "pick a tech from the list (its prerequisites must be met and it can't be researched already)."
        )
        return

    payload = {
        "user": str(interaction.user.id),
        "nation": nation_name,
        "tech": chosen["key"],
        "points": points,
        "reason": reason,
    }
    result = await post_request(interaction, RESEARCH_ENDPOINT, payload)
    if result is None:
        return
    status, data = result
    forget_research_user(interaction.user.id)

    nation_text = discord.utils.escape_markdown(nation_name)
    if status == 201 and data.get("change_id"):
        done = data.get("tech") or {}
        research_now = data.get("research") or {}
        name = discord.utils.escape_markdown(str(done.get("name", chosen.get("name"))))
        if points:
            action = f"invest **{points}** research in **{name}** for **{nation_text}**"
        else:
            action = f"stop investing research in **{name}** for **{nation_text}**"
        lines = [f"{interaction.user.mention} requested to {action}"]
        lines.append(
            f"{name}: {done.get('invested', 0)}/{done.get('cost', 0)} invested, "
            f"+{done.get('investing', points)} this session"
        )
        if research_now:
            budget = (research_now.get("production") or 0) - (research_now.get("other_consumption") or 0)
            lines.append(
                f"Research this session: {research_now.get('assigned', 0)} of {budget} assigned "
                f"({research_free(research_now)} free)"
            )
        lines += [
            f"Reason: {discord.utils.escape_markdown(reason)}",
            f"Pending moderator approval: <{POA_BASE_URL}/changes/item/{data['change_id']}>",
        ]
        message = "\n".join(lines)
    elif site_not_updated(status, data):
        message = RESEARCH_NEEDS_SITE_UPDATE
    else:
        message = request_failed_message(status, data, f"Research for **{nation_text}**")
    await interaction.followup.send(message, allowed_mentions=discord.AllowedMentions.none())

@tree.command(name="title", description="Roll a random character title of a given tier")
@app_commands.choices(
    tier=[
        app_commands.Choice(name="Tier 1", value="1"),
        app_commands.Choice(name="Tier 2", value="2"),
        app_commands.Choice(name="Tier 3", value="3"),
        app_commands.Choice(name="Tier -1", value="-1"),
        app_commands.Choice(name="Tier -2", value="-2"),
        app_commands.Choice(name="Tier -3", value="-3"),
    ]
)
async def title(interaction: discord.Interaction, tier: app_commands.Choice[str]):
    entries = TITLES.get(tier.value, [])
    if not entries:
        await interaction.response.send_message(f"No titles found for {tier.name}.")
        return
    chosen = random.choice(entries)
    effect = chosen["effect"] or "—"
    await interaction.response.send_message(f"**{chosen['name']}** — {effect}")


# The results /djinn-check rolls from, all equally likely.
DJINN_RESULTS = [
    "Gather Resources",
    "Expand Territory",
    "Train an Heir",
    "Improve Diplomatic Relations",
    "Explore",
    "Establish Trade",
    "Reduce Military Cost",
    "Raise Attack / Defense",
    "Buff Units",
    "Improve Strategy",
    "Improve Rulership",
    "Improve Charisma",
    "Improve Cunning",
    "Improve Magic",
    "Improve Prowess",
    "Reduce Tech Cost",
    "Create Artifact",
    "Improve Artifact Quest",
    "Find Artifact",
    "Reduce Spell Cost",
    "Convert Domestic Religion",
    "Convert Domestic Culture",
    "Increase Stability",
    "Increase Population",
    "Reduce City Cost",
    "Reduce District Cost",
    "Reduce Wonder Cost",
    "Build Traps",
    "Heal Character",
    "Convince Road Construction",
    "Terraform Water",
    "Terraform Land",
    "Hunt Animal",
    "Tame Animal",
    "Seek Mythical Animal",
    "Dig Hole",
    "Map Area",
    "Create Node",
    "Gather Luxury Resources",
    "Negotiate Alliance",
    "Negotiate Non-Aggression Pact",
    "Send Diplomatic Mission",
    "Host Tournament",
    "Espionage",
    "Counter Espionage",
    "Search for Mythical Artifact",
    "Resist Disease",
    "Increase Job Production",
    "Reduce Job Consumption",
    "Convert Foreign Religion",
    "Convert Foreign Culture",
    "Create Custom Building",
    "Create Custom Government",
    "Increase Progress Per Session",
    "Increase Passive Expansion",
    "Hold Festival",
    "Reduce Stability Loss Chance",
    "Increase Stability Gain Chance",
    "Transfer a Pop",
    "Increase Karma",
    "Buff Mercenaries",
    "Create a Spell",
    "Increase Administration",
    "Increase Diplomatic Relations",
    "Change Law",
    "Change Government",
    "Start New Culture",
    "Start New Religion",
    "Make New Vassal",
    "Change Temperament",
    "Increase Vassal Compliance",
    "Change Culture Trait",
    "Change Religious Tenet",
    "Gain Title",
    "Upgrade Title",
    "Bestow Title",
    "Increase Import / Export slots",
    "Invest in Nation",
    "Increase Elderly Start Time",
    "Assassinate Character",
    "Duel Character",
    "Gain Destiny",
    "Increase Foreign Infamy",
    "Decrease Infamy",
    "Attempt Assimilation",
    "Prepare for Future Roll",
    "Find Spell Component",
    "Invite to Market",
    "Create Bandit Camp",
    "Purchase Land",
    "Steal Artifact",
    "Prepare Defenses",
    "Start Natural Disaster",
    "Stop Natural Disaster",
    "Write a Song",
    "Change Character Trait",
    "Gain Temporary Storage",
    "Obliterate Ecosystem",
    "Scout Nation",
]


@tree.command(
    name="djinn-check",
    description="Roll whether the djinn steals, a random djinn result and a d20 preview",
)
@app_commands.describe(steal_chance="Chance of stealing, as a percentage (20 = 20%)")
@app_commands.rename(steal_chance="steal-chance")
async def djinn_check(
    interaction: discord.Interaction,
    steal_chance: app_commands.Range[float, 0, 100],
):
    # random.random() is below 1, so 0% never steals and 100% always does.
    stolen = random.random() * 100 < steal_chance
    outcome = "Stolen" if stolen else "Not Stolen"
    await interaction.response.send_message(
        f"**{outcome}** ({steal_chance:g}% steal chance)\n"
        f"Result: **{random.choice(DJINN_RESULTS)}**\n"
        f"Djinn's Roll Preview: **{random.randint(1, 20)}**"
    )


# The site's public unit list (the war calculator's /api/units): every unit
# with its era, type, class and base stats. Cached, keeping the last good
# copy if the site can't be reached.
UNITS_CACHE_SECONDS = 600
_units_cache = {"units": None, "fetched_at": 0.0}


async def get_units(timeout_seconds: float = 2.5):
    """The site's unit list, or None if it couldn't be fetched (and no
    earlier copy is cached)."""
    now = time.monotonic()
    cached = _units_cache["units"]
    if cached is not None and now - _units_cache["fetched_at"] < UNITS_CACHE_SECONDS:
        return cached
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{POA_BASE_URL}/api/units") as resp:
                data = await resp.json() if resp.status == 200 else None
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        data = None
    if not isinstance(data, list):
        return cached
    _units_cache.update(units=data, fetched_at=now)
    return data


# Units whose prerequisites on the public /units page include a link (an
# allied nation, artifact, spell or mercenary company) are never rolled.
# The unit list has no prerequisites, so read them from the page's unit
# cards, matched by unit id.
_UNIT_CARD_TITLE = re.compile(r'<h2 class="uc-title">\s*<a href="/units/item/([0-9a-fA-F]{24})"')
_UNIT_PREREQS = re.compile(r'<div class="uc-prereq">(.*?)</div>', re.S)
_linked_prereq_cache = {"ids": None, "fetched_at": 0.0}


def units_with_linked_prereqs(page: str):
    """Ids of the units whose prerequisites contain a link, from the /units
    page's HTML, or None if no unit cards were found in it."""
    titles = list(_UNIT_CARD_TITLE.finditer(page))
    if not titles:
        return None
    ids = set()
    for i, title in enumerate(titles):
        end = titles[i + 1].start() if i + 1 < len(titles) else len(page)
        prereqs = _UNIT_PREREQS.search(page, title.end(), end)
        if prereqs and "<a " in prereqs.group(1):
            ids.add(title.group(1).lower())
    return ids


async def get_linked_prereq_unit_ids(timeout_seconds: float = 2.5):
    """Cached units_with_linked_prereqs of the live /units page, or None if
    it couldn't be read (and no earlier copy is cached)."""
    now = time.monotonic()
    cached = _linked_prereq_cache["ids"]
    if cached is not None and now - _linked_prereq_cache["fetched_at"] < UNITS_CACHE_SECONDS:
        return cached
    try:
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(f"{POA_BASE_URL}/units") as resp:
                page = await resp.text() if resp.status == 200 else ""
    except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeDecodeError):
        page = ""
    ids = units_with_linked_prereqs(page) if page else None
    if ids is None:
        return cached
    _linked_prereq_cache.update(ids=ids, fetched_at=now)
    return ids


def unit_strength(unit: dict):
    """A unit's strength from its base stats (no nation buffs): the site's
    calculate_unit_strength (calculations/field_calculations.py), which uses
    the unit creator's per-stat point weights."""
    melee, cavalry = unit.get("isMelee"), unit.get("isCavalry")
    ranged, support = unit.get("isRanged"), unit.get("isSupport")
    is_infantry = melee and not cavalry and not support

    def stat(key):
        value = unit.get(key)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    strength = 0
    if (hp := stat("hp")) is not None:
        strength += max(0, hp - 1 - (2 if is_infantry else 0))
    if (morale := stat("morale")) is not None:
        strength += (morale - 1) * 2
    if (damage := stat("damage")) is not None:
        strength += damage * 3
    if (retaliation := stat("retaliationDamage")) is not None:
        strength += retaliation * 2
    if (speed := stat("speed")) is not None:
        strength += max(0, (speed - (1 if cavalry else 0)) * 2)
    if (armor := stat("armor")) is not None:
        strength += armor * 4
    low, high = stat("minRange"), stat("maxRange")
    if low is not None or high is not None:
        low = high if low is None else low
        high = low if high is None else high
        strength += (high - low) * 2 + max(0, high - 1 - (1 if ranged else 0)) * 4
    return int(strength) if float(strength).is_integer() else strength


def unit_modality(unit: dict) -> str:
    if unit.get("unitType") == "Naval":
        return "naval"
    return "support" if unit.get("isSupport") else "land"


def unit_is_imperial(unit: dict) -> bool:
    return "imperial" in (unit.get("unitClass") or "").lower()


MAX_UNIT_ROLLS = 10


@tree.command(name="random-unit", description="Roll random units and show their unit strength")
@app_commands.describe(
    quantity=f"How many units to roll (1-{MAX_UNIT_ROLLS}, default 1)",
    era="Which era's units (default: both)",
    imperial="Include or exclude imperial units (default: include)",
    modality="Land, naval or support units (default: all)",
)
@app_commands.choices(
    era=[
        app_commands.Choice(name="Classical", value="Classical"),
        app_commands.Choice(name="Medieval", value="Medieval"),
        app_commands.Choice(name="Both", value="both"),
    ],
    imperial=[
        app_commands.Choice(name="Include", value="include"),
        app_commands.Choice(name="Exclude", value="exclude"),
    ],
    modality=[
        app_commands.Choice(name="Land", value="land"),
        app_commands.Choice(name="Naval", value="naval"),
        app_commands.Choice(name="Support", value="support"),
        app_commands.Choice(name="All", value="all"),
    ],
)
async def random_unit(
    interaction: discord.Interaction,
    quantity: app_commands.Range[int, 1, MAX_UNIT_ROLLS] = 1,
    era: Optional[app_commands.Choice[str]] = None,
    imperial: Optional[app_commands.Choice[str]] = None,
    modality: Optional[app_commands.Choice[str]] = None,
):
    amount = quantity
    if amount > MAX_UNIT_ROLLS:
        await interaction.response.send_message(
            f"Roll up to {MAX_UNIT_ROLLS} units at a time.", ephemeral=True
        )
        return
    era_value = era.value if era else "both"
    imperial_value = imperial.value if imperial else "include"
    modality_value = modality.value if modality else "all"

    units, linked = await asyncio.gather(get_units(), get_linked_prereq_unit_ids())
    if units is None or linked is None:
        await interaction.response.send_message(SITE_UNREACHABLE, ephemeral=True)
        return
    eras = ("Classical", "Medieval") if era_value == "both" else (era_value,)
    pool = [
        u for u in units
        if isinstance(u, dict) and u.get("name")
        and u.get("unitClass") != "Ruler Unit"
        and str(u.get("id", "")).lower() not in linked
        and u.get("era") in eras
        and (imperial_value == "include" or not unit_is_imperial(u))
        and (modality_value == "all" or unit_modality(u) == modality_value)
    ]
    if not pool:
        await interaction.response.send_message("No units match those options.", ephemeral=True)
        return

    def line(unit):
        kind = f"{unit['era']} {'imperial ' if unit_is_imperial(unit) else ''}{unit_modality(unit)} unit"
        return (
            f"**{discord.utils.escape_markdown(unit['name'])}** ({kind}): "
            f"unit strength **{unit_strength(unit)}**"
        )

    await interaction.response.send_message(
        "\n".join(line(u) for u in random.choices(pool, k=amount)),
        allowed_mentions=discord.AllowedMentions.none(),
    )

# /religion-finder: religions related to a named one by how many of the seven
# tenets they share (site endpoint /api/religions, needs the API key).
RELIGIONS_PATH = "/api/religions"
RELIGIONS_CACHE_SECONDS = 60
RELIGION_TENETS = ["faith", "integrity", "empathy", "death", "pleasure", "aspiration", "funeral"]
KINDRED_MIN_SHARED = 5  # 5 or more shared tenets: kindred
ALIEN_MAX_SHARED = 2    # 2 or fewer: alien; anything between: neutral
RELIGIONS_NEED_SITE_UPDATE = (
    "/religion-finder needs an update to the Path of Ages site that isn't live yet."
)


async def get_religions():
    """(religions, supported): the site's religions as dicts with "name" and
    "tenets", or None if the site couldn't be reached. supported is False
    when the site doesn't have /api/religions yet."""
    status, data = await site_get(RELIGIONS_PATH, RELIGIONS_CACHE_SECONDS)
    if status is None:
        return None, True
    if site_not_updated(status, data):
        return [], False
    if status != 200:
        return None, True
    religions = [
        r for r in data.get("religions", [])
        if isinstance(r, dict) and r.get("name") and isinstance(r.get("tenets"), dict)
    ]
    return religions, True


def shared_tenets(a: dict, b: dict) -> list:
    """The tenets two religions hold the same stance on."""
    return [t for t in RELIGION_TENETS if (a["tenets"].get(t) or "None") == (b["tenets"].get(t) or "None")]


def religion_relationship(shared: int) -> str:
    if shared >= KINDRED_MIN_SHARED:
        return "kindred"
    if shared <= ALIEN_MAX_SHARED:
        return "alien"
    return "neutral"


async def religion_name_autocomplete(interaction: discord.Interaction, current: str):
    religions, _ = await get_religions()
    names = [r["name"] for r in religions or []]
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in match_choices(names, current)]


@tree.command(name="religion-finder", description="List religions that are kindred, neutral or alien to a religion")
@app_commands.describe(
    name="The religion to compare others with",
    relationship=(
        f"Kindred: {KINDRED_MIN_SHARED}+ tenets the same; alien: {ALIEN_MAX_SHARED} or fewer; "
        "neutral: in between"
    ),
)
@app_commands.choices(
    relationship=[
        app_commands.Choice(name="Kindred", value="kindred"),
        app_commands.Choice(name="Neutral", value="neutral"),
        app_commands.Choice(name="Alien", value="alien"),
    ],
)
@app_commands.autocomplete(name=religion_name_autocomplete)
async def religion_finder(
    interaction: discord.Interaction,
    name: str,
    relationship: app_commands.Choice[str],
):
    await interaction.response.defer()
    religions, supported = await get_religions()
    if not supported:
        await interaction.followup.send(RELIGIONS_NEED_SITE_UPDATE)
        return
    if religions is None:
        await interaction.followup.send(SITE_UNREACHABLE)
        return

    wanted = name.strip().lower()
    religion = next((r for r in religions if r["name"].lower() == wanted), None)
    if religion is None:
        await interaction.followup.send(
            f"No religion is named **{discord.utils.escape_markdown(name.strip())}**.",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    matches = []
    for other in religions:
        if other is religion:
            continue
        shared = len(shared_tenets(religion, other))
        if religion_relationship(shared) == relationship.value:
            matches.append((shared, other["name"]))
    matches.sort(key=lambda m: (-m[0], m[1].lower()))

    title = discord.utils.escape_markdown(religion["name"])
    if not matches:
        await interaction.followup.send(
            f"No religions are {relationship.value} to **{title}**.",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    lines = [f"**{len(matches)}** {'religion is' if len(matches) == 1 else 'religions are'} "
             f"{relationship.value} to **{title}** (tenets the same, of {len(RELIGION_TENETS)}):"]
    lines += [f"- {discord.utils.escape_markdown(n)}: {shared}" for shared, n in matches]
    await send_lines(interaction, lines)


# /election: two random candidates to rule a nation. The site rolls them
# (endpoint /api/election, needs the API key) and saves nothing.
ELECTION_PATH = "/api/election"
ELECTION_NEEDS_SITE_UPDATE = (
    "/election needs an update to the Path of Ages site that isn't live yet."
)


async def get_election(nation: str):
    """(status, data) of a new election roll from the site. Never cached, so
    every election is a new roll."""
    path = f"{ELECTION_PATH}?{urllib.parse.urlencode({'nation': nation})}"
    result = await site_get(path, 0, timeout_seconds=15)
    _site_cache.pop(path, None)
    return result


def candidate_lines(number: int, candidate: dict) -> list:
    titles = [f"{t['name']} (tier {t['tier']})" for t in candidate.get("titles", [])]
    details = {
        "Strengths": ", ".join(candidate.get("strengths", [])),
        "Weaknesses": ", ".join(candidate.get("weaknesses", [])),
        "Titles": ", ".join(titles),
        "Race": candidate.get("race"),
        "Culture": candidate.get("culture"),
        "Religion": candidate.get("religion"),
    }
    return ["", f"**Candidate {number}: {candidate.get('ruler_type')}**"] + [
        f"- {label}: {short_display(value or 'None')}" for label, value in details.items()
    ]


@tree.command(name="election", description="Roll two random candidates to rule a nation")
@app_commands.describe(nation="The nation holding the election")
@app_commands.autocomplete(nation=nation_autocomplete)
async def election(interaction: discord.Interaction, nation: str):
    await interaction.response.defer()
    wanted = nation.strip()
    # The site matches names exactly, so correct the capitalization if needed.
    names = await get_nation_names()
    if wanted not in names:
        wanted = next((n for n in names if n.lower() == wanted.lower()), wanted)

    status, data = await get_election(wanted)
    candidates = data.get("candidates") or []
    if site_not_updated(status, data):
        reply = [ELECTION_NEEDS_SITE_UPDATE]
    elif status == 404:
        reply = [f"No nation is named **{short_display(wanted)}**."]
    elif status != 200:
        reply = [SITE_UNREACHABLE]
    elif not candidates:
        reply = [f"**{short_display(wanted)}** has no pops to pick candidates from."]
    else:
        reply = [f"**Election in {short_display(data.get('nation') or wanted)}**"]
        for number, candidate in enumerate(candidates, start=1):
            reply += candidate_lines(number, candidate)
    await send_lines(interaction, reply)


# /building: request adding a district or city to a nation, or removing one.
# The site works out the resources to spend or refunded.
BUILDINGS_PATH = "/api/buildings"
BUILDING_NEEDS_SITE_UPDATE = (
    "/building needs an update to the Path of Ages site that isn't live yet, so nothing was sent."
)


async def building_autocomplete(interaction: discord.Interaction, current: str):
    _, data = await site_get(BUILDINGS_PATH, NATION_CACHE_SECONDS)
    names = [n for n in data.get("buildings", []) if isinstance(n, str)]
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in match_choices(names, current)]


@tree.command(
    name="building",
    description="Request constructing or deconstructing a nation's building (a moderator must approve it)",
)
@app_commands.describe(
    nation="The nation to change",
    action="Construct a new building, or deconstruct one for a 25% refund",
    building="The district or city (type to search)",
)
@app_commands.choices(
    action=[
        app_commands.Choice(name="Construct", value="construct"),
        app_commands.Choice(name="Deconstruct", value="deconstruct"),
    ]
)
@app_commands.autocomplete(nation=nation_autocomplete, building=building_autocomplete)
async def building_command(
    interaction: discord.Interaction,
    nation: str,
    action: app_commands.Choice[str],
    building: str,
):
    payload = {
        "user": str(interaction.user.id),
        "nation": nation.strip(),
        "action": action.value,
        "building": building.strip(),
    }
    result = await post_request(interaction, f"{POA_BASE_URL}{BUILDINGS_PATH}", payload)
    if result is None:
        return
    status, data = result

    nation_text = discord.utils.escape_markdown(payload["nation"])
    if status == 201 and data.get("change_id"):
        name = discord.utils.escape_markdown(str(data.get("building") or payload["building"]))
        lines = [
            f"{interaction.user.mention} requested to {action.value} **{name}** in **{nation_text}**",
            str(data.get("resources_line", "")),
        ]
        if data.get("note"):
            lines.append(f"Note: {discord.utils.escape_markdown(data['note'])}")
        lines.append(f"Pending moderator approval: <{POA_BASE_URL}/changes/item/{data['change_id']}>")
        message = "\n".join(lines)
    elif status == 405 or site_not_updated(status, data):
        message = BUILDING_NEEDS_SITE_UPDATE
    else:
        message = request_failed_message(status, data, f"Building request for **{nation_text}**")
    await interaction.followup.send(message, allowed_mentions=discord.AllowedMentions.none())


if __name__ == "__main__":
    token = os.environ["DISCORD_BOT_TOKEN"]
    client.run(token)
